"""Owner-local choice evidence, derived experiences and explicit creative rules."""
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

from . import learning


def journal(db, uid, old, new, undo):
    db.execute("""CREATE TABLE IF NOT EXISTS choice_log(
        uid TEXT, version INTEGER, at REAL, operation TEXT, body TEXT,
        PRIMARY KEY(uid,version))""")
    if old:
        db.execute("INSERT OR IGNORE INTO choice_log VALUES(?,?,?,?,?)",
                   (uid, old["version"], old.get("updated"), "snapshot", json.dumps(old)))
    db.execute("INSERT INTO choice_log VALUES(?,?,?,?,?)",
               (uid, new["version"], time.time(), "undo" if undo else "edit", json.dumps(new)))


def experiences(entries, votes):
    groups = {}

    def add(scene, key, source, detail):
        groups.setdefault((scene, key), {})[source] = detail

    for uid, entry in entries.items():
        if entry.get("state") in ("low", "trash"):
            continue
        for clip in entry.get("clips", []):
            scene = (clip.get("recipe") or {}).get("scene", "*")
            for facet in clip["facets"]:
                add(scene, ("facet", facet), uid, {"uid": uid, "version": entry["version"], "clip": clip})
    latest = {}
    for vote in sorted(votes.values(), key=lambda v: v["at"]):
        if vote["value"]:
            latest[vote["context"], vote["uid"], vote["workflow"]] = vote
    for (scene, uid, workflow), vote in latest.items():
        add(scene, ("card", uid), workflow, vote)

    result = []
    for (scene, key), group in sorted(groups.items()):
        if len(group) < 2:
            continue
        kind, label = key
        evidence = list(group.values())
        if kind == "facet":
            draft = f"借鉴参考片段时，优先关注{label}。"
        else:
            signs = {v["value"] for v in evidence}
            draft = ("优先考虑" if signs == {1} else "尽量避开") + label
            if len(signs) > 1:
                draft = ""
        token = hashlib.sha256(json.dumps([scene, key, group], sort_keys=True).encode()).hexdigest()
        result.append({"id": token, "scene": scene, "kind": kind, "label": label,
                           "evidence": evidence, "draft": draft})
    return result


class Decision(BaseModel):
    id: str
    op: Literal["confirm", "pause", "resume", "delete"]
    version: int = Field(ge=0)
    rule: str = Field(default="", max_length=500)


def principles(owner):
    path = owner / "learning.db"
    if not path.exists():
        return []
    with learning.readonly(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='principles'").fetchone():
            return []
        return [json.loads(row[0]) for row in db.execute("SELECT body FROM principles ORDER BY rowid DESC")]


def recall(owner, segments):
    scenes = {"*"}
    for segment in segments:
        scenes.update([learning.context(segment), (segment.get("frame") or {}).get("discourse_tag")])
    return [{"scene": p["scene"], "rule": p["rule"]} for p in principles(owner)
            if p["status"] == "active" and p["scene"] in scenes]


def panel(owner, entries):
    recent = []
    for name, table, query in [
        ("taste.db", "choice_log", "SELECT uid,at,operation,body FROM choice_log ORDER BY rowid DESC LIMIT 30"),
        ("learning.db", "revisions", "SELECT NULL,NULL,'vote',body FROM revisions ORDER BY rowid DESC LIMIT 30")
    ]:
        if not (owner / name).exists():
            continue
        with learning.readonly(owner / name) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                for uid, at, op, raw in db.execute(query):
                    body = json.loads(raw)
                    recent.append({"uid": uid or body["uid"], "at": at or body.get("at", 0),
                                       "operation": op, "body": body})
    logged = {r["uid"] for r in recent if r["operation"] != "vote"}
    for uid, entry in entries.items():
        if uid not in logged and entry.get("updated"):
            recent.append({"uid": uid, "at": entry["updated"], "operation": "snapshot", "body": entry})
    recent.sort(key=lambda x: x["at"], reverse=True)
    return {"recent": recent[:30], "experiences": experiences(entries, learning.votes(owner)),
                "principles": principles(owner)}


def decide(owner, decision, records):
    if not owner.is_dir():
        raise HTTPException(404, "没有可用的选择记录")
    with closing(sqlite3.connect(owner / "learning.db")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS principles(id TEXT PRIMARY KEY,body TEXT NOT NULL)")
        row = db.execute("SELECT body FROM principles WHERE id=?", (decision.id,)).fetchone()
        current = json.loads(row[0]) if row else {}
        if decision.version != current.get("version", 0):
            raise HTTPException(409, "规则已有变化，请刷新")
        op = decision.op
        if op == "confirm" and not current:
            candidates = experiences(records(owner), learning.votes(owner))
            item = next((x for x in candidates if x["id"] == decision.id), None)
            if not item or not item["draft"] or not decision.rule.strip():
                raise HTTPException(409, "证据不足、存在分歧或规则为空，请刷新")
            if any(all(p[k] == item[k] for k in ("kind", "scene", "label"))
                   for p in principles(owner)):
                raise HTTPException(409, "已有对应原则，请先复核旧规则")
            current = dict(item, rule=decision.rule.strip(), status="active")
        elif op == "delete" and current:
            db.execute("DELETE FROM principles WHERE id=?", (decision.id,))
            return
        elif (op, current.get("status")) in {("pause", "active"), ("resume", "paused")}:
            current["status"] = "paused" if op == "pause" else "active"
        else:
            raise HTTPException(409, "规则状态已变化")
        current.update(version=decision.version + 1, updated=time.time())
        db.execute("INSERT OR REPLACE INTO principles VALUES(?,?)", (decision.id, json.dumps(current)))
