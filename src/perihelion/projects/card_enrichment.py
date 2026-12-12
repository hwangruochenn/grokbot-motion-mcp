"""Build a source-grounded, reviewable M2 motion-card dataset."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field, TypeAdapter

from perihelion.schemas import ChoreographyCard

from .alignment import StrictModel
from .intent import RelationType


@dataclass(frozen=True)
class SourceCard:
    card: ChoreographyCard
    content_hash: str
    author: str
    video_hash: str


class ActionDescription(StrictModel):
    action_numbers: list[int] = Field(min_length=1)
    text: str = Field(min_length=1)


class ObjectRelation(ActionDescription):
    type: RelationType


class ReuseDescription(ActionDescription):
    entry_state: str = Field(min_length=1)
    exit_state: str = Field(min_length=1)


class CardAnnotation(StrictModel):
    action_sequence: list[ActionDescription]
    object_relations: list[ObjectRelation]
    exit_state: ActionDescription | None
    reusable_intervals: list[ReuseDescription]
    pending_verification: list[str]


class ReviewedCard(StrictModel):
    card_uid: str
    content_hash: str
    annotation: CardAnnotation


# Conservative cues in the original visual action, independent of the voiceover topic.
_OPERATIONS = [
    ("逐项加入对象", r"依次(?:进入|出现|浮现|排开|补入|加入|点亮|亮起)|逐项(?:加入|出现|点亮)"),
    ("形成同屏排列", r"并排|并列|并置|排成|同屏|等距|网格"),
    ("从原对象中摘出局部", r"摘出|抽出|提取出来|提取到"),
    ("局部增强或突出", r"高亮|提亮|点亮|变亮|加粗|突出(?:显示|呈现)"),
    ("弱化或压暗对象", r"弱化|压暗|变暗|降亮|变淡|变灰|虚化|模糊"),
    ("放大对象", r"放大|变大|推近|拉近"),
    ("缩小对象", r"缩小|变小|缩回|缩至|缩成|拉远"),
    ("移动对象", r"移向|上移|下移|左移|右移|移到|移至|滑出|滑入|移动|让位"),
    ("围绕目标汇聚", r"汇聚|聚拢|聚合|合拢|汇入|向.{0,8}聚集"),
    ("显示新对象或状态", r"出现|浮现|入场|就位|新增|加入|弹出|翻入|补入|显现"),
    ("移除或隐藏对象", r"退场|退出|隐去|淡去|淡出|消失|收起|飞离|清空|退去"),
    ("切换或替换画面", r"切到|切至|切换|换成|擦换|替换|换为|转场"),
    ("增添标记或文字", r"标注|加上.{0,8}(?:标|字)|加.{0,4}(?:标签|节点)|印章|描边"),
    ("递增读数或填充", r"累加|递增|填充|填满|读数上涨|进度条增长"),
    ("减少数量或读数", r"逐渐减少|递减|计数下降|回落至|降到|跌至"),
    ("保留对象或既有状态", r"仍(?:然)?(?:原位|保留|留在|可见)|保持|留停|位置不动|原位不动"),
]
_PATTERNS = [(label, re.compile(pattern)) for label, pattern in _OPERATIONS]
_RELATION_RULES: tuple[tuple[RelationType, re.Pattern[str], str], ...] = (
    (
        "many_to_one",
        re.compile(r"(?:各|多个|几[个组]|所有|一起).{0,18}(?:汇聚|合拢|聚拢|汇入)"),
        "多个可见对象汇向共同目标",
    ),
    (
        "one_to_many",
        re.compile(r"(?:从|由).{0,12}(?:分出|分成).{0,8}(?:[两二三四多]|多个)"),
        "单个对象分出多个可见部分",
    ),
    ("parallel", re.compile(r"(?:并排|并列|等距|等大|并置)"), "多个对象同级保留或并置"),
    ("sequence", re.compile(r"(?:依次|逐项|逐个|逐一|第[二三四五六]个)"), "多个对象按顺序呈现"),
)
_REUSABLE = {
    "从原对象中摘出局部": ("画面已有可摘出的原对象", "局部成为可独立处理的对象"),
    "围绕目标汇聚": ("可单独定位的输入对象及目标已就位", "对象在目标附近汇聚"),
    "形成同屏排列": ("已有可同屏呈现的对象", "对象处于同屏排列状态"),
    "切换或替换画面": ("当前和下一画面均可用", "下一画面接替当前画面"),
    "局部增强或突出": ("目标局部可辨识", "目标局部的视觉显著性增强"),
    "增添标记或文字": ("画面主体已有可指向的位置", "相关位置带有标记或文字"),
}


def _operations(text: str) -> list[str]:
    matches = sorted(
        (match.start(), -len(match[0]), rank, match.end(), label)
        for rank, (label, pattern) in enumerate(_PATTERNS)
        for match in pattern.finditer(text)
    )
    labels = []
    end = 0
    for start, _, _, stop, label in matches:
        if start < end:
            continue
        end = stop
        prefix = text[max(0, start - 5) : start]
        if prefix.endswith(("不", "未", "没有", "不再", "未再", "不会", "不做", "没有将")):
            continue
        if label not in labels:
            labels.append(label)
    return labels


def read_cards(path: Path) -> list[SourceCard]:
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT card_uid, author, content_hash, card_json FROM cards ORDER BY card_uid"
        ).fetchall()

    cards = []
    for uid, author, fingerprint, raw in rows:
        card = ChoreographyCard.model_validate_json(raw)
        if card.card_uid != uid:
            raise ValueError(f"card UID conflicts with original card JSON: {uid}")
        _, video_hash, _ = uid.rsplit(":", 2)
        cards.append(SourceCard(card, fingerprint, author, video_hash))
    return cards


def sample_cards(cards: list[SourceCard], count: int) -> list[SourceCard]:
    if not 1 <= count <= len(cards):
        raise ValueError(f"sample size must be within 1..{len(cards)}")
    by_video = defaultdict(list)
    profiles = {}
    for item in cards:
        card = item.card
        operations = frozenset(
            label for action in card.actions for label in _operations(action.action)
        )
        duration_band = sum(card.duration >= cutoff for cutoff in (6, 12, 18))
        profiles[card.card_uid] = (operations, duration_band)
        by_video[item.author, item.video_hash].append(item)

    used_operations = Counter()
    used_durations = Counter()
    selected = []

    def priority(item: SourceCard) -> tuple[float, int, bytes]:
        uid = item.card.card_uid
        operations, band = profiles[uid]
        frequency = (
            sum(used_operations[operation] for operation in operations) / len(operations)
            if operations
            else float("inf")
        )
        return frequency, used_durations[band], hashlib.sha256(uid.encode()).digest()

    while len(selected) < count:
        for _, pool in sorted(by_video.items()):
            if not pool:
                continue
            item = min(pool, key=priority)
            selected.append(item)
            pool.remove(item)
            operations, band = profiles[item.card.card_uid]
            used_operations.update(operations)
            used_durations[band] += 1
            if len(selected) == count:
                break
    return selected


def _interval(card: ChoreographyCard, description: ReuseDescription) -> dict:
    numbers = description.action_numbers
    start = card.actions[numbers[0] - 1].clip_sec
    last = card.actions[numbers[-1] - 1].clip_sec
    end = card.actions[numbers[-1]].clip_sec if numbers[-1] < len(card.actions) else card.duration
    if (
        end <= last
        or (numbers[0] > 1 and card.actions[numbers[0] - 2].clip_sec == start)
        or end > card.duration
    ):
        raise ValueError("reuse interval must include all actions sharing a boundary timestamp")
    return {
        **description.model_dump(),
        "clip_start_sec": start,
        "clip_end_sec": end,
        "source_start_sec": round(card.start + start, 3),
        "source_end_sec": round(card.start + end, 3),
        "timing_basis": "action_onsets",
    }


def _draft(card: ChoreographyCard) -> CardAnnotation:
    sequence = []
    relations = []
    reuse = []
    unmatched = []
    exit_state = None
    for index, action in enumerate(card.actions, start=1):
        operations = _operations(action.action)
        if not operations:
            unmatched.append(index)
            continue
        sequence.append(ActionDescription(action_numbers=[index], text="；".join(operations)))
        if index == len(card.actions):
            exit_state = sequence[-1]
        for relation_type, pattern, text in _RELATION_RULES:
            if pattern.search(action.action):
                relations.append(
                    ObjectRelation(type=relation_type, action_numbers=[index], text=text)
                )
        operation = next((label for label in operations if label in _REUSABLE), None)
        if operation and len(card.actions) > 1:
            entry, exit_ = _REUSABLE[operation]
            candidate = ReuseDescription(
                action_numbers=[index], text=operation, entry_state=entry, exit_state=exit_
            )
            try:
                _interval(card, candidate)
            except ValueError:
                continue
            reuse.append(candidate)
    pending = ["动作及对象关系由规则初提，需核对实际对象、动作连续性与可独立复用性"]
    if unmatched:
        pending.append("需人工抽象的原动作序号：" + "、".join(map(str, unmatched)))
    if exit_state is None:
        pending.append("原末拍未识别出可确认的画面变化")
    if not reuse:
        pending.append("局部复用区间待确认")
    return CardAnnotation(
        action_sequence=sequence,
        object_relations=relations,
        exit_state=exit_state,
        reusable_intervals=reuse,
        pending_verification=pending,
    )


def _row(item: SourceCard, review: ReviewedCard | None) -> dict:
    card = item.card
    if review and review.content_hash != item.content_hash:
        raise ValueError(f"reviewed card source has changed: {card.card_uid}")
    annotation = review.annotation if review else _draft(card)
    evidence_claims = [
        *annotation.action_sequence,
        *annotation.object_relations,
        *annotation.reusable_intervals,
    ]
    if annotation.exit_state:
        evidence_claims.append(annotation.exit_state)
    for claim in evidence_claims:
        numbers = claim.action_numbers
        if sorted(set(numbers)) != numbers or numbers[0] < 1 or numbers[-1] > len(card.actions):
            raise ValueError(f"invalid action evidence for {card.card_uid}: {numbers}")
    if review:
        covered = [number for beat in annotation.action_sequence for number in beat.action_numbers]
        if covered != list(range(1, len(card.actions) + 1)):
            raise ValueError(f"review must cover all actions in source order: {card.card_uid}")
        if annotation.exit_state and len(card.actions) not in annotation.exit_state.action_numbers:
            raise ValueError(f"reviewed exit state must cite the final action: {card.card_uid}")
    for reuse in annotation.reusable_intervals:
        numbers = reuse.action_numbers
        if numbers != list(range(numbers[0], numbers[-1] + 1)):
            raise ValueError(f"reuse must reference contiguous actions: {card.card_uid}")
        if len(numbers) == len(card.actions):
            raise ValueError(f"reuse interval must be a proper subclip: {card.card_uid}")
    return {
        "card_uid": card.card_uid,
        "original_id": card.id,
        "content_hash": item.content_hash,
        "author": item.author,
        "source_video_hash": item.video_hash,
        "original_title": card.title,
        "original_clip_path": card.video,
        "source_start_sec": card.start,
        "source_end_sec": card.end,
        "duration_sec": card.duration,
        "original_actions": [
            {"number": number, **action.model_dump()}
            for number, action in enumerate(card.actions, 1)
        ],
        "status": "card_text_annotated" if review else "needs_review",
        **annotation.model_dump(exclude={"reusable_intervals"}),
        "reusable_intervals": [_interval(card, reuse) for reuse in annotation.reusable_intervals],
    }


def build_dataset(cards: list[SourceCard], count: int, reviews: list[ReviewedCard]) -> dict:
    sample = sample_cards(cards, count)
    review_by_uid = {review.card_uid: review for review in reviews}
    if len(review_by_uid) != len(reviews):
        raise ValueError("duplicate card UID in reviews")
    outside = review_by_uid.keys() - {item.card.card_uid for item in sample}
    if outside:
        raise ValueError(f"reviewed cards are outside the selected sample: {sorted(outside)}")
    rows = [_row(item, review_by_uid.get(item.card.card_uid)) for item in sample]
    return {
        "schema_version": 1,
        "sampling": "round_robin_by_source_with_operation_and_duration_diversity",
        "source_card_count": len(cards),
        "sample_count": len(rows),
        "source_video_count": len({(item.author, item.video_hash) for item in sample}),
        "count_by_author": dict(Counter(item.author for item in sample)),
        "count_by_status": dict(Counter(row["status"] for row in rows)),
        "cards_with_reuse_intervals": sum(bool(row["reusable_intervals"]) for row in rows),
        "cards": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Export M2 motion card annotations as JSON")
    parser.add_argument("--db", type=Path, default=Path("data/perihelion.db"))
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--reviews", type=Path, help="Optional card-text annotations with hashes")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.output.resolve() in {
            args.db.resolve(),
            args.reviews.resolve() if args.reviews else None,
        }:
            raise ValueError("output must be separate from its inputs")
        reviews = (
            TypeAdapter(list[ReviewedCard]).validate_json(args.reviews.read_bytes())
            if args.reviews
            else []
        )
        dataset = build_dataset(read_cards(args.db), args.count, reviews)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=args.output.parent, delete=False
        ) as output:
            temporary = Path(output.name)
            try:
                json.dump(dataset, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.close()
                temporary.replace(args.output)
            finally:
                temporary.unlink(missing_ok=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
