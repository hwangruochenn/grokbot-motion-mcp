"""User-approved motion references. Separate from the imported retrieval index."""
import hashlib
import itertools
import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from .creator import guard

_lock = RLock()
ID = re.compile(r"[a-f0-9]{32}")


def base(owner):
    return Path(owner) / "curated_library"


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(path)


def card_path(owner, key):
    if not isinstance(key, str) or not ID.fullmatch(key):
        raise HTTPException(404, "精选卡不存在")
    return base(owner) / "cards" / (key + ".json")


def get(owner, key):
    path = card_path(owner, key)
    if not path.is_file():
        raise HTTPException(404, "精选卡不存在")
    return read(path)


def list_cards(owner):
    cards = [read(p) for p in (base(owner) / "cards").glob("*.json")]
    return sorted((c for c in cards if not c.get("archived")), key=lambda c: c["saved_at"], reverse=True)


def summary(c):
    return {k: c[k] for k in ("id", "title", "note", "actions", "duration_ms", "source_kind")}


def planning_cards(owner, text, limit=60):
    from .taste import guidance, records
    saved = records(owner)
    cards = [c for c in list_cards(owner) if saved.get("own/"+c["id"], {}).get("state") != "trash"]
    if len(cards) > limit:
        def grams(s):
            s = re.sub(r"\W+", "", s.lower())
            return set(itertools.pairwise(s))
        query = grams(text)
        cards.sort(key=lambda c: (len(query & grams(c["title"] + c["note"] + " ".join(c["actions"]))), c["saved_at"]), reverse=True)
    cards.sort(key=lambda c: {"favorite":-1,"low":1}.get(saved.get("own/"+c["id"], {}).get("state"),0))
    return [summary(c) | {"design_selection":guidance(saved.get("own/"+c["id"], {}))} for c in cards[:limit]]


def producer_cards(owner, ids):
    from .taste import guidance, records
    saved = records(owner)
    result = []
    for key in dict.fromkeys(ids):
        try:
            c = get(owner, key)
            selection = saved.get("own/"+key, {})
            # Existing approved boards retain their pinned references after archival.
            scene = read(base(owner) / "artifacts" / c["attempt_id"] / "scene.json")
        except (HTTPException, OSError, ValueError):
            continue
        # Source is reference data, never executed or served as HTML.
        result.append(dict(summary(c), design_selection=guidance(selection), clip_start_ms=c["clip_start_ms"], clip_end_ms=c["clip_end_ms"],
                           scene={k: scene[k] for k in ("html", "css", "js")}))
    return result


def save(owner, workflow, payload):
    s = workflow.snapshot()
    group_id = payload.get("group_id")
    group = s["groups"].get(group_id) if isinstance(group_id, str) else None
    if not group or group["status"] != "completed":
        raise HTTPException(409, "请先完成本组制作并审核")
    attempt = group["result"]["attempt_id"]
    if not ID.fullmatch(attempt) or payload.get("attempt_id") != attempt:
        raise HTTPException(409, "本组版本已变化，请刷新后重新审核")
    root = workflow.store.root
    shots = [x for x in s["board"]["shots"] if x["shot_id"] in group["shot_ids"]]
    shot_id = payload.get("shot_id")
    chosen = [x for x in shots if not shot_id or x["shot_id"] == shot_id]
    if not chosen:
        raise HTTPException(404, "分镜不存在")
    # Optional explicit group-local range. Preserve every intersecting shot
    # for production context, while the saved clip points to the exact interval.
    origin = shots[0]["start_ms"]
    start, end = chosen[0]["start_ms"] - origin, chosen[-1]["end_ms"] - origin
    span = payload.get("group_ms")
    if span is not None:
        from .reviews import valid_span
        if not valid_span(span, shots[-1]["end_ms"] - origin):
            raise HTTPException(422, "请在本组视频时长内圈选片段")
        start, end = span
        if not any(x["start_ms"] - origin < end and x["end_ms"] - origin > start for x in chosen):
            raise HTTPException(422, "圈选范围须包含当前评价分镜的一部分")
        chosen = [x for x in shots if x["start_ms"] - origin < end and x["end_ms"] - origin > start]
    folder = root / attempt
    scene_path = folder / "scene.json"
    video = folder / "media" / "preview.mp4"
    if not scene_path.is_file() or not video.is_file():
        raise HTTPException(409, "当前版本缺少可复用源码或预览")
    scene = read(scene_path)
    if not all(isinstance(scene.get(k), str) for k in ("html", "css", "js")):
        raise HTTPException(409, "当前版本不是可复用的自由动效源码")
    title = str(payload.get("title") or "").strip()
    note = str(payload.get("note") or "").strip()
    if not title or len(title) > 120 or len(note) > 2000:
        raise HTTPException(422, "请填写卡名（120字以内），复用说明不超过2000字")
    identity = f"{s['workflow_id']}:{attempt}:{shot_id or 'group'}"
    if span is not None:
        # Range identities are distinct from legacy whole-shot favorites.
        identity = f"{s['workflow_id']}:{attempt}:range:{start}:{end}"
    key = hashlib.sha256(identity.encode()).hexdigest()[:32]
    path = card_path(owner, key)
    artifact = base(owner) / "artifacts" / attempt
    with _lock:
        artifact.mkdir(parents=True, exist_ok=True)
        for src, dest in [(scene_path, artifact / "scene.json"), (video, artifact / "preview.mp4")]:
            if not dest.exists():
                tmp = dest.with_suffix(".tmp")
                shutil.copyfile(src, tmp)
                tmp.replace(dest)
        poster_index = shots.index(chosen[0])
        poster_source = folder / "media" / f"shot{poster_index}.jpg"
        poster = artifact / f"shot{poster_index}.jpg"
        if poster_source.is_file() and not poster.exists():
            shutil.copyfile(poster_source, poster)
        refs = list(dict.fromkeys(r["card_uid"] for shot in chosen for r in shot["card_refs"]))
        manual = re.findall(r"精选卡[:：]\s*([a-f0-9]{32})(?![a-f0-9])", group.get("instruction", ""))
        curated = list(dict.fromkeys([*manual, *(k for shot in chosen for k in shot.get("curated_card_ids", []))]))
        clip_refs = list(dict.fromkeys(u["clip_ref"] for u in s.get("design_uses", [])
                                     if u["shot_id"] in {x["shot_id"] for x in chosen}))
        item = {
            "id": key, "title": title, "note": note,
            "saved_at": datetime.now(UTC).isoformat(), "archived": False,
            "workflow_id": s["workflow_id"], "group_id": group_id, "attempt_id": attempt,
            "shot_ids": [x["shot_id"] for x in chosen],
            "shot_id": shot_id, "source_kind": "改编" if refs or curated or clip_refs else "自主设计",
            "original_card_uids": refs, "curated_card_ids": curated, "design_clip_refs": clip_refs,
            "actions": [a["action"] for x in chosen for a in x["actions"]],
            "shots": chosen,
            "clip_start_ms": start,
            "clip_end_ms": end,
            "duration_ms": end - start,
            "poster_index": poster_index if poster.is_file() else None,
        }
        write(path, item)
        return item


def public(c):
    return dict(c, preview=f"/v4-curated/{c['id']}/preview",
                poster=f"/v4-curated/{c['id']}/poster" if c["poster_index"] is not None else None)


def install_curated(app, host):
    @app.get("/v4-curated")
    def listing(request: Request):
        guard(request)
        return [public(c) for c in list_cards(host.owner(request))]

    @app.post("/v4-curated")
    def change(request: Request, payload: dict):
        guard(request)
        owner = host.owner(request)
        op = payload.get("op")
        if op == "save":
            key = payload.get("workflow_id")
            if not isinstance(key, str):
                raise HTTPException(422, "项目 ID 无效")
            w = host._authorized(key, request)
            return public(save(owner, w, payload))
        if op not in ("update", "remove"):
            raise HTTPException(422, "未知操作")
        with _lock:
            c = get(owner, payload.get("id"))
            if op == "remove":
                c["archived"] = True
            else:
                title, note = str(payload.get("title", "")).strip(), str(payload.get("note", "")).strip()
                if not title or len(title) > 120 or len(note) > 2000:
                    raise HTTPException(422, "请检查卡名与说明")
                c.update(title=title, note=note)
            write(card_path(owner, c["id"]), c)
            return public(c)

    @app.get("/v4-curated/{key}/{kind}")
    def medium(key: str, kind: str, request: Request):
        owner = host.owner(request)
        c = get(owner, key)
        if kind == "preview":
            name, mime = "preview.mp4", "video/mp4"
        elif kind == "poster" and c["poster_index"] is not None:
            name, mime = f"shot{c['poster_index']}.jpg", "image/jpeg"
        else:
            raise HTTPException(404)
        path = base(owner) / "artifacts" / c["attempt_id"] / name
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type=mime)
