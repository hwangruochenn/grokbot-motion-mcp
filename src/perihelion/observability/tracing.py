"""Opt-in Langfuse ingestion via injected transport. No automatic network access."""

import json
import os
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from . import digest, encode


def enqueue(ledger, workflow, attempt, stage, elapsed_ms, failed=False):
    if (
        stage
        not in {
            "m2.split",
            "m2.intent",
            "m2.rewrite",
            "m3.retrieve",
            "m4.rank",
            "m5.plan",
            "m6.render",
            "m7.run",
            "m8.assembly",
        }
        or type(elapsed_ms) != int
        or elapsed_ms < 0
    ):
        raise ValueError("invalid trace summary")
    trace = digest(["workflow", workflow])[:32]
    span = digest([trace, attempt])[:16]
    summary = encode(
        {"trace": trace, "span": span, "stage": stage, "ms": elapsed_ms, "failed": bool(failed)}
    )
    with ledger.transaction() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS trace_queue(id TEXT PRIMARY KEY,summary TEXT,created TEXT,tries INTEGER DEFAULT 0,due INTEGER DEFAULT 0,state TEXT DEFAULT 'pending')"""
        )
        db.execute(
            "INSERT OR IGNORE INTO trace_queue(id,summary,created) VALUES(?,?,?)",
            (span, summary, datetime.now(UTC).isoformat()),
        )
        if (
            db.execute("SELECT summary FROM trace_queue WHERE id=?", (span,)).fetchone()[0]
            != summary
        ):
            raise ValueError("attempt conflict")
    return span


def flush(ledger, send, now):
    if os.getenv("PERIHELION_LANGFUSE_ENABLED") != "1":
        return 0
    with ledger.transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='trace_queue'").fetchone():
            return 0
        jobs = db.execute(
            "SELECT * FROM trace_queue WHERE state='pending' AND due<=? LIMIT 50", (now,)
        ).fetchall()
        db.executemany(
            "UPDATE trace_queue SET due=? WHERE id=?", [(now + 120, j["id"]) for j in jobs]
        )
    sent = 0
    for j in jobs:
        try:
            ok = send(json.loads(j["summary"]), j["created"]) is True
        except Exception:  # noqa: BLE001 - isolate transport failures
            ok = False
        tries = j["tries"] + 1
        with ledger.transaction() as db:
            db.execute(
                "UPDATE trace_queue SET tries=?,due=?,state=? WHERE id=? AND state='pending'",
                (
                    tries,
                    now + min(3600, 2**tries),
                    "sent" if ok else "dead" if tries >= 6 else "pending",
                    j["id"],
                ),
            )
        sent += ok
    return sent


def langfuse_send(summary, at):
    from datetime import timedelta

    import httpx

    base = os.environ["LANGFUSE_BASE_URL"].rstrip("/")
    if not base.startswith(("https://", "http://localhost:", "http://127.0.0.1:")):
        raise ValueError("invalid endpoint")
    trace = summary["trace"]
    start = (datetime.fromisoformat(at) - timedelta(milliseconds=summary["ms"])).isoformat()

    def event(kind, body):
        return {
            "id": str(uuid5(NAMESPACE_URL, summary["span"] + kind)),
            "timestamp": at,
            "type": kind,
            "body": body,
        }

    batch = [
        event("trace-create", {"id": trace, "name": "studio.run"}),
        event(
            "span-create",
            {
                "id": summary["span"],
                "traceId": trace,
                "name": summary["stage"],
                "startTime": start,
                "endTime": at,
                "level": "ERROR" if summary["failed"] else "DEFAULT",
            },
        ),
    ]
    response = httpx.post(
        base + "/api/public/ingestion",
        json={"batch": batch},
        auth=(os.environ["LANGFUSE_PUBLIC_KEY"], os.environ["LANGFUSE_SECRET_KEY"]),
        timeout=5,
    )
    response.raise_for_status()
    result = response.json()
    return not result.get("errors") and {s["id"] for s in result["successes"]} == {
        e["id"] for e in batch
    }
