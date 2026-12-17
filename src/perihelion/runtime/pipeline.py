"""Bridge text-first Studio jobs to the project intent, retrieval and planning APIs."""

import json
import re
import sqlite3
import wave
from contextlib import closing
from pathlib import Path

import httpx

from perihelion.card_retrieval import open_retriever
from perihelion.card_retrieval.schemas import CardHit, RetrievalResults
from perihelion.config import get_settings
from perihelion.m4.pool import Query, Snapshot, prepare
from perihelion.m4.rank import rank
from perihelion.motion.inputs import ranked
from perihelion.projects.alignment import Subtitle, TimeRange, read_script
from perihelion.projects.assets import Asset
from perihelion.projects.intent import RetrievalHints
from perihelion.projects.intent_analysis import IntentModel, analyze_project
from perihelion.projects.workflow import Project, Visual
from perihelion.schemas import ChoreographyCard

from .store import digest


def timeline(root, brief):
    """Silent timing reference for typed scripts only, never an asserted ASR result."""
    lines = []
    ms = 0
    for clause in re.findall(
        r"[^，。！？；：,;!?\n]+[，。！？；：,;!?]*|[，。！？；：,;!?]+", brief.text
    ):
        for pos in range(0, len(clause), 24):
            text = clause[pos : pos + 24]
            if not text.strip():
                continue
            end = ms + max(250, round(len(text) * 1000 / brief.speed))
            lines.append(Subtitle(id=f"S{len(lines) + 1:03}", text=text, start_ms=ms, end_ms=end))
            ms = end
    if not lines:
        raise ValueError("口播为空")
    path = root / "estimated-clock.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        f.writeframes(bytes(ms * 16))
    asset = Asset(
        sha256=digest(path.read_bytes()),
        path=path.name,
        original_name=path.name,
        kind="audio",
        duration_ms=ms,
        has_audio=True,
    )
    return Project(
        id=root.name,
        revision=1,
        script=read_script(brief.text),
        recording=asset,
        audio=asset,
        confirmed=True,
        subtitles=lines,
        visuals=[
            Visual(
                timeline=TimeRange(start_ms=0, end_ms=ms),
                kind="background",
                color="#122539",
                asset=None,
                source=None,
                locked=True,
            )
        ],
    )


def analyze_text(d, b, root):
    project = timeline(root, b)
    with httpx.Client() as client:
        model = IntentModel(get_settings(), client)
        run = analyze_project(
            project, model_name=model.name, complete=model, rewrite=True, max_workers=3
        )
    (root / "intent.json").write_text(run.model_dump_json(), encoding="utf8")
    d["m2"] = run.model_dump(mode="json", exclude={"segments", "attempts"})
    d["usage"] = [a.model_dump(exclude={"raw"}) for a in run.attempts]
    if run.segmentation_degraded or any(
        s.degraded or not s.frame or not s.retrieval_hints for s in run.segments
    ):
        raise ValueError("M2 未通过校验，已停止。请查看运行记录中的分段、抽取与改写错误。")
    parts = []
    for s in run.segments:
        q = Query.from_segment(s)
        text = "".join(line.text for line in s.subtitles)
        ents = s.frame.entities[:5]
        labels = [e.name.strip()[:5] for e in ents] or [text.strip()[:5]]
        focus = 0
        for beat in s.frame.progression:
            if beat.type in ("focus", "switch_focus"):
                focus = next((j for j, e in enumerate(ents, 1) if e.id in beat.targets), 0)
        if s.frame.outcome and s.frame.outcome.type == "overview":
            focus = 0
        parts.append(
            {
                "text": text,
                "labels": labels,
                "focus": focus,
                "intent": s.frame.discourse_tag,
                "segment": s.model_dump(mode="json"),
                "query": q.model_dump(mode="json"),
                "ms": max(3000, s.subtitles[-1].end_ms - s.subtitles[0].start_ms),
            }
        )
    d["parts"] = parts


def index_path():
    target = get_settings().db_path.with_name("card_retrieval.db")
    return (
        target
        if target.is_file()
        else Path(__file__).resolve().parents[3] / "demo_outputs/astra-blind-01/raw-v1.db"
    )


def tokens(s):
    return set(re.findall(r"(?=(\w\w))", s.lower()))


class Lexical:
    profile_version = "local-bigrams"

    def __init__(self):
        with closing(
            sqlite3.connect(get_settings().db_path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            self.rows = {
                k: (h, raw)
                for k, h, raw in db.execute("SELECT card_uid,content_hash,card_json FROM cards")
            }
        self.docs = []
        for key, (h, raw) in self.rows.items():
            card = json.loads(raw)
            for channel, text in [
                ("semantic", card["intent"] + " " + card["title"]),
                ("structure", " ".join(card["tags"] + [a["action"] for a in card["actions"]])),
            ]:
                self.docs.append((channel, key, h, text, tokens(text)))

    def get_card(self, key, content_hash):
        h, raw = self.rows[key]
        if h != content_hash:
            raise ValueError("卡片版本已变化")
        return ChoreographyCard.model_validate_json(raw)

    def search_hints(self, hints, *, top_k, beat_top_k):
        def hits(channel, query):
            q = tokens(query)
            items = [
                CardHit(
                    card_uid=k,
                    content_hash=h,
                    score=len(q & ts) / max(1, len(ts)) ** 0.5,
                    matched_text=text,
                    channel=ch,
                )
                for ch, k, h, text, ts in self.docs
                if ch == channel
            ]
            return sorted(items, key=lambda c: -c.score)[:top_k]

        return RetrievalResults(
            semantic=hits("semantic", hints.semantic_hint),
            structure=hits("structure", hints.structure_hint),
            beats=[],
        )


def retrieve(d):
    path = index_path()
    if d["brief"]["online"]:
        retriever = open_retriever(index_path=path)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            d["library"] = db.execute("select count(*) from card_retrieval_profiles").fetchone()[0]
    else:
        retriever = Lexical()
        d["library"] = len(retriever.rows)
    d["index"] = retriever.profile_version
    for p in d["parts"]:
        if p.get("snapshot"):
            continue
        if "query" in p:
            q = Query.model_validate(p["query"])
        else:
            q = Query(
                utterance=p["text"],
                duration_sec=p["ms"] / 1000,
                retrieval_hints=RetrievalHints(
                    semantic_hint=p["intent"] + " " + p["text"],
                    structure_hint=p["intent"] + " 并排 依次展开 " + d["brief"]["note"],
                    beat_hints=[],
                ),
            )
        if d["brief"]["note"]:
            q.constraints.append(d["brief"]["note"])
        p["snapshot"] = prepare(q, retriever).model_dump(mode="json")


def rerank(d):
    for p in d["parts"]:
        if p.get("ranking") and p.get("cards"):
            continue
        snap = Snapshot.model_validate(p["snapshot"])
        method = d["brief"].get("method", "baseline") if d["brief"]["online"] else "baseline"
        result = rank(snap, method, final_k=5)
        p["ranking"] = result.model_dump(mode="json")
        if result.status != "ok":
            raise ValueError("M4 " + method + " " + str(result.error or result.status))
        cards = []
        for key in result.top:
            cand = next(c for c in snap.candidates if c.id == key)
            refs = ranked(get_settings(), snap, result.model_copy(update={"top": [key]}))
            if not refs:
                continue
            ref = refs["R1"]
            hit = ref.hits[0]
            cards.append(
                {
                    "uid": ref.uid,
                    "title": ref.title,
                    "content_hash": ref.content_hash,
                    "hit": hit,
                    "rank": round(result.scores.get(key, cand.rrf or 0), 5)
                    if key in result.scores or cand.rrf
                    else "局部",
                    "hits": [f"{k} #{v}" for k, v in cand.ranks.items()],
                    "intent": hit["reason"]
                    or cand.document.get("semantic_text", cand.document.get("beat_text", "")),
                    "motion": " ".join(ref.actions[j]["action"] for j in hit["indices"]),
                    "sec": round(cand.source_end_sec - cand.source_start_sec, 2),
                }
            )
        if not cards:
            raise ValueError("没有可用的参考卡，请调整文案或重排方式")
        p.update(cards=cards, choice=0)
