"""Trusted backend only. Legacy Studio and runtime keep Ledger.ingest/pull."""

import json
import re
from datetime import UTC, datetime
from uuid import uuid4

from . import digest

FIELDS = {
    "prefix_digest","prompt_digest","prefix_bytes","context_bytes","tier_bytes","estimated_tokens","trimmed_rules","trimmed_candidates",
    "card_method", "card_status", "clip_search", "clip_mode", "clip_error",
    "clip_hits", "clip_label", "clip_local", "意图", "视觉", "运动",
    "query_id",
    "index_version",
    "candidates",
    "candidate_id",
    "card_uid",
    "scores",
    "score",
    "semantic_score",
    "structure_score",
    "beat_score",
    "rrf_score",
    "rerank_score",
    "selection_reason",
    "source_ref",
    "preview_ref",
    "retry_reason",
    "model_source",
    "rank",
    "beat_id",
    "action_indices",
    "source_start_ms",
    "source_end_ms",
    "evidence_ref",
    "selected_card_uid",
    "reason",
    "model",
    "model_version",
    "prompt_version",
    "prompt_hash",
    "source_artifact_id",
    "preview_artifact_id",
    "artifact_id",
    "sha256",
    "feedback",
    "scope",
    "instruction",
    "before",
    "after",
    "status",
    "cost",
    "cost_available",
    "currency",
    "elapsed_ms",
    "error_code",
    "attempt_id",
    "retry_count",
    "manifest_revision",
    "group_id",
    "shot_id",
    "segment_id",
    "pattern_id",
    "source_event_ids",
    "preference_id",
    "version",
}


def clean(value):
    if isinstance(value, dict):
        return {
            k: clean(v)
            for k, v in value.items()
            if k in FIELDS or k in ("semantic", "structure", "beat", "rrf", "rerank")
        }
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str) and re.search(
        r"(?i)bearer\s|sk-[\w-]+|api[_-]?key|authorization|password|secret|https?://|[a-z]:[\\/]",
        value,
    ):
        return "[redacted]"
    return value


def receive(ledger, producer, event, refill=None):
    """refill(after, through) returns an ordered page, exclusive/inclusive."""
    if event.get("schema") != "event.v1" or type(event.get("seq")) is not int or event["seq"] < 1:
        raise ValueError("invalid envelope")
    workflow, project, job = (event[k] for k in ("workflow_id", "project_id", "job_id"))
    if not all(
        isinstance(x, str) and x.strip()
        for x in (
            producer,
            workflow,
            project,
            job,
            event["event_id"],
            event["type"],
            event["actor"],
        )
    ):
        raise ValueError("missing identity")
    source = "v4:" + digest([workflow, producer])
    seq = event["seq"]
    body = {
        k: event[k]
        for k in (
            "schema",
            "seq",
            "at",
            "project_id",
            "workflow_id",
            "job_id",
            "run_id",
            "type",
            "actor",
            "revision_id",
            "parent_revision_id",
            "segment_id",
            "group_id",
            "attempt_id",
            "shot_id",
        )
        if k in event
    }
    body.update(
        event_id=digest([source, event["event_id"]]),
        original_id=event["event_id"],
        producer=producer,
        payload=clean(event.get("payload", {})),
    )
    payload = body["payload"]
    if not isinstance(payload, dict):
        raise TypeError("invalid payload")
    payload["cost_available"] = type(payload.get("cost")) in (int, float) and payload["cost"] >= 0
    with ledger.transaction() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS v4_missing(source TEXT PRIMARY KEY, through_seq INTEGER)"
        )
        ledger._link(db, workflow, project, job)
        ledger._page(db, source, workflow, None, None, [])
        cursor = db.execute("SELECT cursor FROM sources WHERE source=?", (source,)).fetchone()[0]
        if seq <= cursor + 1:
            added = ledger._page(db, source, workflow, None, None, [body], seq - 1)
            db.execute(
                "DELETE FROM v4_missing WHERE source=? AND through_seq<=?",
                (source, max(seq, cursor)),
            )
            return {"event_id": body["event_id"], "added": added}
        db.execute(
            """INSERT INTO v4_missing VALUES(?,?) ON CONFLICT(source)
                   DO UPDATE SET through_seq=max(through_seq,excluded.through_seq)""",
            (source, seq),
        )
    if refill:
        for old in refill(cursor, seq - 1):
            if old["workflow_id"] != workflow or not cursor < old["seq"] < seq:
                raise ValueError("invalid replay")
            receive(ledger, producer, old)
        return receive(ledger, producer, event)
    return {"gap": [cursor + 1, seq - 1], "replay_through": seq}


def audit(db, ledger, workflow, pref):
    source = "memory:" + workflow
    ledger._page(db, source, workflow, None, None, [])
    cursor = db.execute("SELECT cursor FROM sources WHERE source=?", (source,)).fetchone()[0]
    ledger._page(
        db,
        source,
        workflow,
        None,
        None,
        [
            {
                "event_id": uuid4().hex,
                "at": datetime.now(UTC).isoformat(),
                "type": "memory_changed",
                "actor": "system",
                "workflow_id": workflow,
                "payload": {
                    k: pref[k]
                    for k in ("preference_id", "version", "status", "scope", "source_event_ids")
                },
            }
        ],
        cursor,
    )


def detail(ledger, event_id):
    return json.loads(ledger.rows("SELECT body FROM events WHERE event_id=?", event_id)[0]["body"])
