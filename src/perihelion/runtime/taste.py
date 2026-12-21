"""Owner-scoped, reversible design selections over read-only source footage."""

import json
import sqlite3
import time
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import unquote

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import get_settings
from ..observability import Ledger
from ..preferences import Preferences
from ..schemas import DiscourseTag
from ..studio_media import POSTER_EXTENSIONS, _media_url, _read_index
from . import choice_memory, learning, visual_review
from . import curated_library as library
from .clip_versions import identified, version_clips
from .creator import guard


class Recipe(BaseModel):
    name: str = Field(min_length=1, max_length=65, pattern=r"\S")
    scene: DiscourseTag


class Clip(BaseModel):
    clip_uid: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    clip_version: int | None = Field(default=None, ge=1)
    insight: visual_review.Insight | None = None
    recipe: Recipe | None = None
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    facets: list[Literal["视觉", "运动", "布局", "创意", "组件"]] = Field(
        min_length=1, max_length=5
    )
    note: str = Field(max_length=1000, default="")


class Edit(BaseModel):
    undo: bool = False
    versions: dict[str, int] = Field(min_length=1, max_length=2000)
    state: Literal["normal", "favorite", "low", "trash"] | None = None
    note: str | None = Field(default=None, max_length=2000)
    folder: str | None = Field(default=None, max_length=80)
    clips: list[Clip] | None = Field(default=None, max_length=50)


def records(owner):
    path = owner / "taste.db"
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path)) as db:
        return {
            k: identified(k, {a: b for a, b in json.loads(v).items() if a != "previous"})
            for k, v in db.execute("SELECT id,body FROM selections")
        }


def sources(owner, media=True):
    cfg = get_settings()
    root = cfg.studio_media_root
    idx = root / "整理" / "选型索引.json"
    index = _read_index(idx, idx.stat().st_mtime_ns) if media and idx.is_file() else {}
    if cfg.db_path.is_file():
        with closing(sqlite3.connect(cfg.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for k, raw, title, duration, intent in db.execute(
                "SELECT card_uid,raw_id,title,duration,intent FROM cards ORDER BY card_uid"
            ):
                author = k.rsplit(":", 2)[0]
                video, poster = index.get((author, raw, title), (None, None))
                yield {
                    "id": k,
                    "title": title,
                    "author": author,
                    "kind": "原片",
                    "intent": intent,
                    "start": 0,
                    "end": round(duration * 1000),
                    "preview": _media_url(root, video, {".mp4"}),
                    "poster": _media_url(root, poster, POSTER_EXTENSIONS),
                }
    for item in library.list_cards(owner):
        c = library.public(item)
        yield {
            "id": "own/" + c["id"],
            "title": c["title"],
            "author": c["group_id"],
            "kind": c["source_kind"],
            "intent": c["note"],
            "preview": c["preview"],
            "poster": c["poster"],
            "start": c["clip_start_ms"],
            "end": c["clip_end_ms"],
            "workflow": c["workflow_id"],
        }


def update(owner, edit):
    keys = edit.versions
    limits = {x["id"]: x for x in sources(owner, False) if x["id"] in keys}
    patch = edit.model_dump(exclude_none=True, exclude={"versions", "undo"})
    if len(limits) != len(keys) or (
        not edit.undo and (not patch or (len(keys) > 1 and set(patch) != {"state"}))
    ):
        raise HTTPException(422, "请核对资产和操作范围")
    owner.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(owner / "taste.db")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS selections(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        result = {}
        for k, expected in keys.items():
            row = db.execute("SELECT body FROM selections WHERE id=?", (k,)).fetchone()
            old = json.loads(row[0]) if row else {}
            if old.get("version", 0) != expected:
                raise HTTPException(409, "另一个页面已更新，请刷新后再试")
            for c in edit.clips or []:
                if not limits[k]["start"] <= c.start < c.end <= limits[k]["end"]:
                    raise HTTPException(422, "片段超出原片范围")
            identified(k, old)
            previous = old.pop("previous", None)
            if edit.undo and previous is None:
                raise HTTPException(409, "无可撤销的操作")
            result[k] = (previous if edit.undo else old | patch | {"updated": time.time()}) | {
                "version": expected + 1
            }
            version_clips(db, k, old, result[k], edit.undo)
            choice_memory.journal(db, k, old, result[k], edit.undo)
            stored = result[k] if edit.undo else dict(result[k], previous=old)
            db.execute("INSERT OR REPLACE INTO selections VALUES (?,?)", (k, json.dumps(stored)))
        return result


def order(rows, selections, prefix=""):
    def state(row):
        return selections.get(prefix + row["card_uid"], {}).get("state")

    return sorted(
        (r for r in rows if state(r) != "trash"),
        key=lambda r: {"low": 1, "favorite": -1}.get(state(r), 0),
    )


def guidance(item):
    return {k: item[k] for k in ("note", "clips") if item.get(k)}


def suggest(text):
    """Conservative, editable drafts. Never infer a global preference from approval."""
    if "背景" in text and "暗" in text and ("看清" in text or "先展示" in text):
        return "背景承担信息时，先让观众看清内容，随后再压暗背景，突出前景。展示时长按信息量调整。"
    if "字幕转述" in text and ("删" in text or "去掉" in text):
        return "发布画面隐藏制作过程标注，如字幕转述、用户提供素材。保留面向观众的必要出处。"
    if "放大" in text and ("看" in text or "清" in text):
        return "讲解截图细节时，先确保起始尺寸可读，再随口播放大重点区域。"
    if "以后" in text and "不要有" in text:
        return "按口播信息首次出现的时点引入对应容器，避免空框提前占位。"
    if "素材" in text or "换图" in text:
        return ""
    if "回弹" in text and any(w in text for w in ("太大", "太夸张", "轻一点")):
        return "相似入场动效减少回弹幅度，保持自然停顿。"
    if "风格" in text and "保留" in text and "轨迹" in text:
        return "仅调整视觉风格时，保留已确认的构图、运动轨迹与时长。"
    return ""


def history(owner):
    path = owner / "observability.db"
    events, counts = [], {}
    if not path.is_file():
        return events, counts, []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for kind, body, eid in db.execute(
            "SELECT kind,body,event_id FROM events WHERE kind IN ('edit_recorded','retrieval') ORDER BY rowid DESC"
        ):
            e = json.loads(body)
            p = e["payload"]
            if kind == "retrieval":
                for key in {
                    x.get("card_uid") for x in p.get("candidates", []) if isinstance(x, dict)
                }:
                    if key:
                        counts[key] = counts.get(key, 0) + 1
                continue
            if e.get("actor") != "user":
                continue
            text = p.get("instruction", "")
            label = next(
                (
                    name
                    for name, words in [
                        ("素材", ("素材", "换图")),
                        ("风格", ("风格", "配色", "字体")),
                        ("运动", ("回弹", "轨迹", "节奏")),
                        ("构图与可读性", ("背景", "太暗", "遮挡")),
                    ]
                    if any(word in text for word in words)
                ),
                "待判断",
            )
            events.append(
                {
                    "id": eid,
                    "workflow": e["workflow_id"],
                    "group": p.get("group_id"),
                    "text": text,
                    "category": label,
                    "suggestion": suggest(text),
                    "at": e.get("at"),
                }
            )
        prefs = (
            [json.loads(row[0]) for row in db.execute("SELECT body FROM preferences")]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='preferences'").fetchone()
            else []
        )
    return events, counts, prefs


@lru_cache(maxsize=4096)
def thumbnail(path, stamp):
    from PIL import Image

    with Image.open(path) as image:
        image.draft("RGB", (64, 36))
        return image.convert("RGB").resize((16, 9), Image.Resampling.BOX).tobytes()


def nearest(owner, key):
    import numpy as np

    root = get_settings().studio_media_root.resolve()
    vectors = {}
    for asset in sources(owner):
        poster = asset["poster"]
        if not poster:
            continue
        if poster.startswith("/media/videos/"):
            path = (root / unquote(poster.removeprefix("/media/"))).resolve()
            if not path.is_relative_to(root / "videos"):
                continue
        else:
            c = library.get(owner, asset["id"].removeprefix("own/"))
            path = (
                library.base(owner) / "artifacts" / c["attempt_id"] / f"shot{c['poster_index']}.jpg"
            )
        try:
            vectors[asset["id"]] = np.frombuffer(
                thumbnail(path, path.stat().st_mtime_ns), dtype=np.uint8
            ).astype(float)
        except (OSError, ValueError):
            continue
    if key not in vectors:
        raise HTTPException(404, "这张卡没有可分析的封面")
    target = vectors[key]
    return sorted(vectors, key=lambda k: (k != key, np.mean(np.abs(vectors[k] - target))))[:49]


def install(app, host):
    @app.post("/v4-taste/analyze")
    def analyze(request: Request, body: visual_review.Selection):
        guard(request)
        owner = host.owner(request)
        return visual_review.analyze(owner, body, sources(owner))


    @app.get("/v4-taste/learning")
    def report(request: Request):
        guard(request)
        owner = host.owner(request)
        return learning.report(owner, records(owner))

    @app.post("/v4-taste/vote")
    def vote(request: Request, body: learning.Vote):
        guard(request)
        return learning.record(host.owner(request), body)

    @app.get("/v4-taste/beats")
    def timeline(request: Request, key: str):
        guard(request)
        return learning.beats(key)

    @app.get("/v4-taste/near")
    def near(request: Request, key: str):
        guard(request)
        return nearest(host.owner(request), key)

    @app.get("/v4-taste")
    def page():
        return FileResponse(Path(__file__).with_name("taste.html"), media_type="text/html")

    @app.get("/v4-taste/data")
    def data(request: Request):
        guard(request)
        owner = host.owner(request)
        events, counts, prefs = history(owner)
        return {
            "assets": list(sources(owner)),
            "entries": records(owner),
            "events": events,
            "counts": counts,
            "prefs": prefs,
        }

    @app.post("/v4-taste/edit")
    def edit(request: Request, body: Edit):
        guard(request)
        return update(host.owner(request), body)

    @app.get("/v4-taste/choices")
    def choices(request: Request):
        guard(request)
        owner = host.owner(request)
        return choice_memory.panel(owner, records(owner))

    @app.post("/v4-taste/choices")
    def decide(request: Request, body: choice_memory.Decision):
        guard(request)
        owner = host.owner(request)
        choice_memory.decide(owner, body, records)
        return choice_memory.panel(owner, records(owner))

    @app.post("/v4-taste/memory")
    def memory(request: Request, body: dict):
        guard(request)
        owner = host.owner(request)
        prefs = Preferences(Ledger(owner / "observability.db"))
        try:
            op = body["op"]
            if op == "propose":
                scope = body["scope"]
                if scope not in ("project", "global", "pattern"):
                    raise ValueError()
                rule = body["rule"].strip()
                if not 1 <= len(rule) <= 500:
                    raise ValueError()
                selector = None
                if scope == "pattern":
                    if body["pattern"] not in ("entry", "layout", "focus", "timing", "transition"):
                        raise ValueError()
                    selector = {"pattern_id": body["pattern"]}
                return prefs.propose(
                    body["workflow"],
                    [body["event"]]
                    + [
                        e["id"]
                        for e in history(owner)[0]
                        if e["workflow"] == body["workflow"] and e["suggestion"] == rule
                    ],
                    {"design_" + body["event"][:20]: rule},
                    scope,
                    selector,
                )
            if op not in ("confirm", "pause", "reject", "delete"):
                raise ValueError()
            return prefs.change(body["id"], op, body["version"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(422, "请检查证据、规则或版本，刷新后重试") from exc
