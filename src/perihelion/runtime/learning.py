"""Read-only project traces and owner-local, reversible contextual feedback."""

import json
import sqlite3
import time
from contextlib import closing
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ..config import get_settings


def readonly(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def context(segment):
    frame = segment.get("frame") or {}
    tag = frame.get("discourse_tag", "")
    if not tag:
        return ""
    if tag == "general":
        return tag + "/" + ",".join(sorted(map(str, frame.get("purpose", []))))
    return tag


def project(root):
    """Join using the query's own bundle. A later replan may reuse segment IDs."""
    segments, refs = {}, {}
    director = root / "director.sqlite3"
    if director.is_file():
        with readonly(director) as db:
            bundles = {
                k: {s["segment_id"]: s for s in json.loads(b)["segments"]}
                for k, b in db.execute("SELECT id,body FROM records WHERE kind='intents'")
            }
            for k, b in db.execute("SELECT id,body FROM records WHERE kind='query'"):
                q = json.loads(b)
                segments[k] = bundles.get(q["bundle_id"], {}).get(q["segment_id"], {})
    runtime = root / "runtime.sqlite3"
    if runtime.is_file():
        with readonly(runtime) as db:
            for (raw,) in db.execute("SELECT data FROM v4_state"):
                state = json.loads(raw)
                if state.get("workflow_id") != root.name:
                    continue
                for shot in (state.get("board") or {}).get("shots", []):
                    for ref in shot.get("card_refs", []):
                        key = (ref["query_id"], ref["candidate_id"], ref["card_uid"])
                        refs.setdefault(key, []).append(shot["shot_id"])
    return segments, refs


def traces(owner):
    path = owner / "observability.db"
    if not path.is_file():
        return []
    items, cache = [], {}
    with readonly(path) as db:
        for eid, body in db.execute(
            "SELECT event_id,body FROM events WHERE kind='retrieval' ORDER BY rowid DESC"
        ):
            e = json.loads(body)
            w, p = e["workflow_id"], e["payload"]
            if not p.get("query_id") or not p.get("candidates"):
                continue
            if w not in cache:
                root = owner / w
                try:
                    cache[w] = (
                        project(root)
                        if root.resolve().parent == owner.resolve() and root.name == w
                        else ({}, {})
                    )
                except (sqlite3.Error, ValueError, KeyError, TypeError):
                    cache[w] = {}, {}
            segments, refs = cache[w]
            q = p["query_id"]
            seg = segments.get(q, {})
            rows = []
            for i, c in enumerate(p["candidates"]):
                if not isinstance(c, dict) or not c.get("card_uid"):
                    continue
                uid = c["card_uid"]
                rows.append(
                    {
                        "uid": uid,
                        "rank": c.get("rank") or i + 1,
                        "position": i + 1,
                        "shots": refs.get((q, c.get("candidate_id"), uid), []),
                        "reason": c.get("selection_reason", ""),
                        "score": c.get("rrf"),
                    }
                )
            items.append(
                {
                    "event": eid,
                    "workflow": w,
                    "query": q,
                    "segment": p.get("segment_id"),
                    "text": seg.get("text", ""),
                    "context": context(seg),
                    "at": e.get("at"),
                    "rows": rows,
                    "clip_search": p.get("clip_search", {}),
                    "card_method": p.get("card_method"),
                    "card_status": p.get("card_status"),
                }
            )
    return items


class Vote(BaseModel):
    event: str
    uid: str
    value: Literal[-1, 0, 1]
    version: int = Field(ge=0)


def votes(owner):
    path = owner / "learning.db"
    if not path.is_file():
        return {}
    with readonly(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='votes'").fetchone():
            return {}
        return {(e, u): json.loads(b) for e, u, b in db.execute("SELECT event,uid,body FROM votes")}


def record(owner, vote):
    trace = next((t for t in traces(owner) if t["event"] == vote.event), None)
    if not trace or not trace["context"] or not any(r["uid"] == vote.uid for r in trace["rows"]):
        raise HTTPException(422, "无法核对口播、候选或场景")
    with closing(sqlite3.connect(owner / "learning.db")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS votes(event TEXT,uid TEXT,body TEXT,PRIMARY KEY(event,uid))"
        )
        db.execute("CREATE TABLE IF NOT EXISTS revisions(body TEXT NOT NULL)")
        row = db.execute(
            "SELECT body FROM votes WHERE event=? AND uid=?", (vote.event, vote.uid)
        ).fetchone()
        if (json.loads(row[0])["version"] if row else 0) != vote.version:
            raise HTTPException(409, "反馈已变化，请刷新后重试")
        value = vote.model_dump() | {
            "version": vote.version + 1,
            "at": time.time(),
            "workflow": trace["workflow"],
            "query": trace["query"],
            "context": trace["context"],
            "segment": trace["segment"],
            "text": trace["text"],
            "candidate": next(r for r in trace["rows"] if r["uid"] == vote.uid),
        }
        raw = json.dumps(value, ensure_ascii=False)
        db.execute("INSERT OR REPLACE INTO votes VALUES(?,?,?)", (vote.event, vote.uid, raw))
        db.execute("INSERT INTO revisions VALUES(?)", (raw,))
        return value


def signals(feedback, tag, exclude=None):
    # At most one vote per workflow and card. Retries cannot amplify a preference.
    latest = {}
    for v in feedback.values():
        if tag and v["context"] == tag and v["workflow"] != exclude and v["value"]:
            k = (v["workflow"], v["uid"])
            if k not in latest or latest[k]["at"] < v["at"]:
                latest[k] = v
    scores = {}
    for (_, uid), v in latest.items():
        scores[uid] = scores.get(uid, 0) + v["value"]
    return scores


def rerank(rows, selections, scores):
    """Manual states dominate. Move at most two score units per learned signal."""
    ranked = []
    for pos, row in enumerate(rows):
        uid = row["card_uid"]
        state = selections.get(uid, {}).get("state")
        if state == "trash":
            continue
        tier = {"favorite": -1, "low": 1}.get(state, 0)
        delta = max(-2, min(2, scores.get(uid, 0)))
        why = {"favorite": "整体精选", "low": "手动降权"}.get(state, "原排序")
        if delta:
            why += f" · 同类反馈 {delta:+d}"
        ranked.append(((tier, pos - delta * 1.1, pos), dict(row, selection_reason=why)))
    return [row for _, row in sorted(ranked, key=lambda x: x[0])]


def report(owner, selections):
    items = traces(owner)
    feedback = votes(owner)
    samples = before = after = 0
    for t in items:
        baseline = sorted(t["rows"], key=lambda r: r["rank"])
        rows = [{"card_uid": r["uid"], "row": r} for r in baseline]
        scores = signals(feedback, t["context"])
        preview = rerank(rows, selections, scores)
        for i, r in enumerate(preview, 1):
            r["row"].update(next=i, why=r["selection_reason"])
        for r in baseline:
            r["feedback"] = feedback.get((t["event"], r["uid"]), {})
        # Hold out the whole workflow. Compare identical candidate pools without curation.
        held = signals(feedback, t["context"], t["workflow"])
        targets = {r["uid"] for r in baseline if r["feedback"].get("value") == 1}
        if targets and any(held.get(r["uid"]) for r in baseline):
            samples += 1
            before += any(r["uid"] in targets for r in baseline[:3])
            after += any(r["card_uid"] in targets for r in rerank(rows, {}, held)[:3])
    return {
        "traces": items,
        "feedback": sum(bool(v["value"]) for v in feedback.values()),
        "replay": {"samples": samples, "before": before, "after": after},
    }


def beats(uid):
    path = get_settings().db_path
    if not path.is_file() or uid.startswith("own/"):
        return []
    with readonly(path) as db:
        row = db.execute("SELECT card_json FROM cards WHERE card_uid=?", (uid,)).fetchone()
    if not row:
        return []
    card = json.loads(row[0])
    actions = card["actions"]
    starts = [round(a["clip_sec"] * 1000) for a in actions] + [round(card["duration"] * 1000)]
    return [
        {"start": starts[i], "end": starts[i + 1], "action": a["action"], "cue": a.get("cue", "")}
        for i, a in enumerate(actions)
        if starts[i] < starts[i + 1]
    ]


def enrich(uid, selection):
    """Only extract the intersecting action intervals of user-selected clips."""
    if not selection.get("clips") or uid.startswith("own/"):
        return selection
    timeline = beats(uid)
    clips = []
    for c in selection["clips"]:
        steps = [
            {
                "start": max(b["start"], c["start"]) - c["start"],
                "end": min(b["end"], c["end"]) - c["start"],
                "action": b["action"],
            }
            for b in timeline
            if b["start"] < c["end"] and b["end"] > c["start"]
        ]
        clips.append(dict(c, relative_steps=steps))
    return dict(selection, clips=clips)


def recipes(selections, segments, limit=3):
    """Explicitly named motion patterns are inspiration, never fabricated references."""
    scenes = {s["frame"]["discourse_tag"] for s in segments if s.get("frame")}
    ranked = []
    for uid, entry in selections.items():
        if entry.get("state") in ("low", "trash"):
            continue
        for clip in entry.get("clips", []):
            recipe = clip.get("recipe")
            if recipe and recipe["scene"] in scenes:
                ranked.append(
                    (entry.get("state") == "favorite", entry.get("updated", 0), uid, clip)
                )
    result = {}
    for _, _, uid, clip in sorted(ranked, key=lambda item: item[:3], reverse=True):
        scene = clip["recipe"]["scene"]
        pool = result.setdefault(scene, [])
        if len(pool) >= limit:
            continue
        data = enrich(uid, {"clips": [clip]})["clips"][0]
        pool.append(dict(source=uid, **data))
    return result


def _terms(text):
    import re

    text = text.lower()
    words = set(re.findall(r"[a-z]{2,}", text))
    for run in re.findall(r"[一-鿿]+", text):
        words.update(run[i:i+2] for i in range(len(run)-1))
    for group in (
        ("条形图", "柱状图", "横条", "进度条", "数据可视化", "条形对比"),
        ("对比", "比较", "相比", "差距", "差异", "前后", "基准", "参照组"),
        ("高亮", "强调", "突出", "标亮"),
        ("鼠标", "光标", "指针"),
        ("翻牌", "翻面", "翻板"),
        ("弹出", "弹窗", "弹起"),
        ("虚化", "模糊", "淡化"),
    ):
        if any(w in text for w in group):
            words.add("@" + group[0])
    generic = {"那一", "一张", "这个", "这一", "一种", "保留", "使用", "内容", "操作", "文字", "视频", "显示", "数据", "画面",
               "出现", "时候", "一个", "原来", "可以", "不同", "起来", "这里", "然后"}
    return {w for w in words if w not in generic and "的" not in w}


def retrieve_clips(selections, segments, limit=3):
    from .clip_search import search
    return search(selections, segments, limit=limit)[0]
