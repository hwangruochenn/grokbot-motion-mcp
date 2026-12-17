"""Read only the current owner-authorized workflow."""

import json
import sqlite3
from contextlib import closing


def progress(root, events, state):
    queries = {e["payload"]["segment_id"]: e["payload"] for e in events if e["type"] == "retrieval"}
    data = {
        "segments": [],
        "events": [
            {"at": e["at"], "type": e["type"], "group_id": e["payload"].get("group_id")}
            for e in events
        ],
    }
    file = root / "director.sqlite3"
    if file.exists():
        with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("select 1 from sqlite_master where name='records'").fetchone():
                return data
            row = db.execute(
                "select body from records where kind='intents' order by rowid desc limit 1"
            ).fetchone()
            if row:
                data["segments"] = json.loads(row[0])["segments"]
    for seg in data["segments"]:
        q = queries.get(seg["segment_id"], {})
        seg["candidates"] = q.get("candidates", [])
        seg["retrieved"] = bool(q)
        seg["decision"] = next(
            (
                x
                for x in state.get("plan", {}).get("decisions", [])
                if x["query_id"] == q.get("query_id")
            ),
            None,
        )
    return data
