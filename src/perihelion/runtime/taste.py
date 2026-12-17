"""Owner-scoped, reversible design selections over read-only source footage."""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..config import get_settings
from ..observability import Ledger
from ..preferences import Preferences
from ..studio_media import _read_index, _media_url, POSTER_EXTENSIONS
from . import curated_library as library
from .creator import guard


class Clip(BaseModel):
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    facets: list[Literal["视觉", "运动", "布局", "创意", "组件"]] = Field(min_length=1, max_length=5)
    note: str = Field(max_length=1000, default="")


class Edit(BaseModel):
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
        return {k: json.loads(v) for k, v in db.execute("SELECT id,body FROM selections")}


def sources(owner, media=True):
    cfg = get_settings()
    root = cfg.studio_media_root
    idx = root / "整理" / "选型索引.json"
    index = _read_index(idx, idx.stat().st_mtime_ns) if media and idx.is_file() else {}
    if cfg.db_path.is_file():
        with closing(sqlite3.connect(cfg.db_path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            for k, raw, title, duration, intent in db.execute(
                "SELECT card_uid,raw_id,title,duration,intent FROM cards ORDER BY card_uid"
            ):
                author = k.rsplit(":", 2)[0]
                video, poster = index.get((author, raw, title), (None, None))
                yield dict(id=k, title=title, author=author, kind="原片", intent=intent,
                           start=0, end=round(duration*1000),
                           preview=_media_url(root, video, {".mp4"}),
                           poster=_media_url(root, poster, POSTER_EXTENSIONS))
    for item in library.list_cards(owner):
        c = library.public(item)
        yield dict(id="own/"+c["id"], title=c["title"], author=c["group_id"],
                   kind=c["source_kind"], intent=c["note"], preview=c["preview"],
                   poster=c["poster"], start=c["clip_start_ms"], end=c["clip_end_ms"],
                   workflow=c["workflow_id"])


def update(owner, edit):
    keys = edit.versions
    limits = {x["id"]: x for x in sources(owner, False) if x["id"] in keys}
    patch = edit.model_dump(exclude_none=True, exclude={"versions"})
    if len(limits) != len(keys) or not patch or (len(keys)>1 and set(patch)!={"state"}):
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
            result[k] = old | patch | dict(version=expected+1, updated=time.time())
            db.execute("INSERT OR REPLACE INTO selections VALUES (?,?)", (k, json.dumps(result[k])))
        return result


def order(rows, selections, prefix=""):
    def state(row):
        return selections.get(prefix+row["card_uid"], {}).get("state")
    return sorted((r for r in rows if state(r)!="trash"),
                  key=lambda r: {"low":1, "favorite":-1}.get(state(r), 0))


def guidance(item):
    return {k:item[k] for k in ("note","clips") if item.get(k)}


def history(owner):
    path = owner / "observability.db"
    events, counts = [], {}
    if not path.is_file():
        return events, counts, []
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for kind, body, eid in db.execute(
            "SELECT kind,body,event_id FROM events WHERE kind IN ('edit_recorded','retrieval') ORDER BY rowid DESC"
        ):
            e = json.loads(body)
            p = e["payload"]
            if kind == "retrieval":
                for key in {x.get("card_uid") for x in p.get("candidates",[]) if isinstance(x,dict)}:
                    if key:
                        counts[key] = counts.get(key,0)+1
                continue
            if e.get("actor") != "user":
                continue
            text = p.get("instruction","")
            label = next((name for name, words in [
                ("素材", ("素材","换图")), ("风格", ("风格","配色","字体")),
                ("运动", ("回弹","轨迹","节奏")), ("构图与可读性", ("背景","太暗","遮挡"))
            ] if any(word in text for word in words)), "待判断")
            events.append(dict(id=eid, workflow=e["workflow_id"], group=p.get("group_id"),
                               text=text, category=label, at=e.get("at")))
        prefs = [json.loads(row[0]) for row in db.execute("SELECT body FROM preferences")]
    return events, counts, prefs


def install(app, host):
    @app.get("/v4-taste")
    def page():
        return FileResponse(Path(__file__).with_name("taste.html"), media_type="text/html")

    @app.get("/v4-taste/data")
    def data(request: Request):
        guard(request)
        owner = host.owner(request)
        events, counts, prefs = history(owner)
        return dict(assets=list(sources(owner)), entries=records(owner), events=events,
                    counts=counts, prefs=prefs)

    @app.post("/v4-taste/edit")
    def edit(request: Request, body: Edit):
        guard(request)
        return update(host.owner(request), body)

    @app.post("/v4-taste/memory")
    def memory(request: Request, body: dict):
        guard(request)
        owner = host.owner(request)
        prefs = Preferences(Ledger(owner / "observability.db"))
        try:
            op = body["op"]
            if op == "propose":
                scope = body["scope"]
                if scope not in ("project","global","pattern"):
                    raise ValueError()
                rule = body["rule"].strip()
                if not 1 <= len(rule) <= 500:
                    raise ValueError()
                selector = None
                if scope == "pattern":
                    if body["pattern"] not in ("entry","layout","focus","timing","transition"):
                        raise ValueError()
                    selector = {"pattern_id":body["pattern"]}
                return prefs.propose(body["workflow"], [body["event"]], {"instruction":rule}, scope, selector)
            if op not in ("confirm","pause","reject"):
                raise ValueError()
            return prefs.change(body["id"], op, body["version"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(422, "请检查证据、规则或版本，刷新后重试") from exc
