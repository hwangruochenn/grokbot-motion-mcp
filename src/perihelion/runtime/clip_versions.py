"""Stable identities for selected intervals, including legacy cards and undo."""
import hashlib
import json
from uuid import uuid4

from fastapi import HTTPException


def identified(asset, entry):
    for i, clip in enumerate(entry.get("clips", [])):
        if not clip.get("clip_uid"):
            key = [asset, entry.get("version", 0), i, clip["start"], clip["end"]]
            clip["clip_uid"] = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]
            clip["clip_version"] = 1
    return entry


def content(clip):
    return {k: v for k, v in clip.items() if k not in ("clip_uid", "clip_version")}


def version_clips(db, asset, old, new, undo):
    db.execute("""CREATE TABLE IF NOT EXISTS v41_clip_versions(
        asset TEXT, clip_uid TEXT, version INTEGER, body TEXT NOT NULL,
        PRIMARY KEY(asset,clip_uid,version))""")
    current = {c["clip_uid"]: c for c in old.get("clips", [])}
    for uid, clip in current.items():
        db.execute("INSERT OR IGNORE INTO v41_clip_versions VALUES (?,?,?,?)",
                   (asset, uid, clip["clip_version"], json.dumps(clip)))
    seen = set()
    for clip in new.get("clips", []):
        uid = clip.get("clip_uid")
        if not uid:
            matches = [k for k, v in current.items() if content(v) == content(clip) and k not in seen]
            if len(matches) > 1:
                raise HTTPException(409, "相同选段需要刷新后再编辑")
            uid = matches[0] if matches else uuid4().hex
        elif not undo and (uid not in current or
                           current[uid]["clip_version"] != clip.get("clip_version")):
            raise HTTPException(409, "选段已变化，请刷新后再编辑")
        if uid in seen:
            raise HTTPException(409, "不能重复提交同一选段")
        seen.add(uid)
        if uid in current and content(current[uid]) == content(clip):
            clip.update(clip_uid=uid, clip_version=current[uid]["clip_version"])
            continue
        last = db.execute(
            "SELECT MAX(version) FROM v41_clip_versions WHERE asset=? AND clip_uid=?",
            (asset, uid),
        ).fetchone()[0]
        clip.update(clip_uid=uid, clip_version=(last or 0) + 1)
        db.execute("INSERT INTO v41_clip_versions VALUES (?,?,?,?)",
                   (asset, uid, clip["clip_version"], json.dumps(clip)))
