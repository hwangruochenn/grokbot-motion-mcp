"""Studio execution evidence. No prompts, media paths or provider credentials."""
import json
import logging
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from statistics import median
from time import monotonic
from uuid import uuid4

LOG = logging.getLogger(__name__)


@contextmanager
def stage(workflow, name, task=None, mode=None):
    """Write short, independent transactions. Never hold a lock during production."""
    operation = uuid4().hex
    start = monotonic()

    def emit(phase, error=None, *, metrics=None):
        if getattr(workflow, 'store', None) is None:
            return
        body = {
            'operation_id': operation, 'stage': name, 'phase': phase, 'source_mode': mode,
            'at': datetime.now(UTC).isoformat(), 'attempt_id': getattr(task, "attempt_id", None),
            'group_id': getattr(task, "group_id", None), 'error_code': error,
            'elapsed_ms': round((monotonic() - start) * 1000),
        }
        if metrics:
            from ..observability.v4 import clean
            body.update(clean(metrics))
        try:
            with workflow.store.tx() as c:
                c.execute(
                    "INSERT INTO v41_observation_outbox(scope, event_id, body) VALUES (?,?,?)",
                    (workflow.scope, uuid4().hex, json.dumps(body)),
                )
        except sqlite3.Error:
            LOG.warning("Studio observation unavailable: %s %s", name, phase, exc_info=True)

    emit("started")
    try:
        yield emit
    except Exception as exc:
        emit("failed", type(exc).__name__)
        raise
    else:
        emit("ended")


def replay(c, scope):
    """Project old and new events without writing to a project or invoking any agent."""
    rows, first, counts, turns = {}, {}, Counter(), 0
    for seq, raw in c.execute(
        "SELECT seq,body FROM v4_log WHERE scope=? AND "
        "(json_extract(body,'$.type') IN ('dispatched','production_result','late_result',"
        "'turn_started','edit','retry','approve_cut','submit_cut','diagnosis','abandon_attempt')) ORDER BY seq", (scope,)
    ):
        e = json.loads(raw)
        kind, p = e["type"], e["payload"]
        counts[kind] += 1
        aid = p.get("attempt_id")
        if kind == "dispatched":
            group = p["group_id"]
            first.setdefault(group, aid)
            rows[aid] = {'attempt_id': aid, 'group_id': group, 'revision_id': e.get("revision_id"),
                             'seq': seq, 'at': e["at"], 'status': "unresolved", 'reason': None,
                             'elapsed_ms': None, 'mode': "unknown", 'stages': []}
            if p.get("repair"):
                rows[aid]["repair"] = p["repair"]
        elif kind == "diagnosis" and aid in rows:
            rows[aid]["diagnosis"] = p
        elif kind == "abandon_attempt" and aid in rows:
            rows[aid].update(status="blocked", reason="recovery.abandoned")
        elif kind in ("production_result", "late_result") and aid in rows:
            row = rows[aid]
            if row["status"] != "unresolved":
                continue
            row.update(status=p["status"] if kind == "production_result" else "late",
                       reason=p.get("reason"))
            delta = datetime.fromisoformat(e["at"]) - datetime.fromisoformat(row["at"])
            if delta.total_seconds() >= 0:
                row["elapsed_ms"] = round(delta.total_seconds() * 1000)
        elif kind == "turn_started":
            turns += 1

    ops, watermark = {}, 0
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v41_observation_outbox'").fetchone():
        for watermark, raw in c.execute(
            "SELECT obs_seq,body FROM v41_observation_outbox WHERE scope=? ORDER BY obs_seq", (scope,)
        ):
            data = json.loads(raw)
            op = ops.setdefault(data["operation_id"], data.copy())
            op.update(data)
            if data["phase"] == "receipt":
                op["receipt"] = True

    other = []
    for op in ops.values():
        row = rows.get(op["attempt_id"])
        if row is None:
            other.append(op)
        else:
            row["stages"].append(op)
            if op["source_mode"]:
                row["mode"] = op["source_mode"]

    state = json.loads(c.execute("SELECT data FROM v4_state WHERE scope=?", (scope,)).fetchone()[0])
    from .reviews import summary
    version = state["version"]
    for group in state["groups"].values():
        aid = group.get("task", {}).get("attempt_id")
        if aid in rows and group["status"] == "running" and rows[aid]["status"] == "unresolved":
            rows[aid]["status"] = "running"
    terminal = {"completed","blocked","failed"}
    initial = Counter(rows[a]["status"] for a in first.values())
    status = Counter(row["status"] for row in rows.values())
    durations = [row["elapsed_ms"] for row in rows.values()
                 if row["status"] == "completed" and row["elapsed_ms"] is not None]
    return {
        'version': version, 'obs_seq': watermark, 'state': state["state"], 'attempts': list(rows.values()),
        'other': other, 'summary': {
            'reviews': summary(c, scope, state),
            'dispatched': len(rows), 'completed': status["completed"], 'blocked': status["blocked"],
            'failed': status["failed"], 'first_completed': initial["completed"],
            'first_total': sum(initial[k] for k in terminal), 'first_unknown': sum(
                n for k,n in initial.items() if k not in terminal),
            'median_ms': median(durations) if durations else None,
            'edits': counts["edit"], 'retries': counts["retry"], 'approvals': counts["approve_cut"],
            'cuts': counts["submit_cut"], 'workflow_turns': turns,
            'repairs': sum(bool(row.get("repair")) for row in rows.values()),
            'repaired': sum(bool(row.get("repair")) and row["status"] == "completed" for row in rows.values()),
            'producer_receipts': sum(bool(op.get("receipt")) for op in ops.values()
                                  if op["stage"] in ("producer", "repair")),
            'memory_router_receipts': sum(bool(op.get("receipt")) for op in ops.values()
                                        if op["stage"] == "memory_router"),
            'reused': sum(r["mode"] in ("restore_render","cache") for r in rows.values()),
            'unknown': sum(r["mode"] == "unknown" for r in rows.values()),
        },
    }
