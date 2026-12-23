"""Explicit, redacted Studio benchmark export to Langfuse."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from dotenv import dotenv_values

from . import analytics
from .experiments import hash_of


def config():
    env = {
        **dotenv_values(Path(__file__).resolve().parents[3] / ".env", interpolate=False),
        **os.environ,
    }
    base = (env.get("LANGFUSE_BASE_URL") or "").rstrip("/")
    keys = (env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY"))
    if env.get("PERIHELION_LANGFUSE_ENABLED") != "1" or not all(keys):
        return None
    try:
        url = urlsplit(base)
        if not url.hostname or url.username or url.password or url.query or url.fragment:
            return None
        if url.scheme == "https" or (
            url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
        ):
            return base, keys
    except ValueError:
        pass
    return None


def events(root):
    with analytics.snapshot(root) as (db, scope):
        return [
            json.loads(raw)
            for (raw,) in db.execute("SELECT body FROM v4_log WHERE scope=? ORDER BY seq", (scope,))
        ]


def batch_for(job, log, data):
    metrics = data["metrics"]
    session = hash_of(["studio", job])[:32]
    trace = hash_of(
        [
            session,
            log[-1]["seq"],
            data["dataset"],
            metrics,
            [r.get("vote", {}).get("version") for r in data["rows"]],
        ]
    )[:32]
    batch = []

    def add(kind, key, at, **body):
        uid = str(uuid5(NAMESPACE_URL, trace + kind + str(key)))
        batch.append({"id": uid, "timestamp": at, "type": kind, "body": body})

    add(
        "trace-create",
        0,
        log[0]["at"],
        id=trace,
        timestamp=log[0]["at"],
        name="studio.benchmark",
        sessionId=session,
        metadata={"dataset": data["dataset"]},
    )
    starts = {}
    for e in log:
        kind, p, at = e["type"], e["payload"], e["at"]
        aid = p.get("attempt_id")
        if kind == "dispatched":
            starts[aid] = e
            continue
        if kind not in {
            "retrieval",
            "submit_plan",
            "production_result",
            "edit",
            "submit_segments",
            "diagnosis",
        }:
            continue
        meta = {"sequence": e["seq"]}
        start = at
        failed = False
        if kind == "retrieval":
            meta["candidates"] = len(p.get("candidates", []))
        if kind == "production_result":
            sent = starts.get(aid)
            if sent:
                start = sent["at"]
                meta["group"] = hash_of([session, sent["payload"]["group_id"]])[:12]
            failed = p.get("status") != "completed"
        add(
            "span-create",
            e["seq"],
            at,
            traceId=trace,
            id=hash_of([trace, e["seq"]])[:16],
            name=kind,
            startTime=start,
            endTime=at,
            metadata=meta,
            level="ERROR" if failed else "DEFAULT",
        )

    def score(name, value):
        if value is not None:
            add(
                "score-create",
                name,
                log[-1]["at"],
                traceId=trace,
                name=name,
                value=value,
                id=str(uuid5(NAMESPACE_URL, trace + name)),
                dataType="NUMERIC",
            )

    ranking = metrics["ranking"]
    for name in ("mrr", "ndcg", "judged"):
        score("retrieval." + name, ranking[name])
    if ranking["judged"]:
        score("retrieval.hit_at_3", ranking["hit"] / ranking["judged"])
    for name, rate in metrics["rates"].items():
        score(name + ".eligible", rate["eligible"])
        score(name, rate["rate"])
    routing = metrics.get("routing")
    if routing and (routing["total"] or routing["calls"]):
        for name in ("total", "judged", "paired", "semantic_cases", "fallback_cases", "calls",
                     "mean_latency_ms", "usage_reported_calls", "total_tokens"):
            score("memory_routing." + name, routing.get(name))
        for arm in ("legacy", "semantic"):
            for name in ("accuracy", "precision", "recall", "f1", "false_positive_rate"):
                score("memory_routing." + arm + "." + name, routing[arm].get(name))
    return trace, batch


def otlp_payload(batch):
    """Convert the local, deterministic event snapshot to OTLP/HTTP JSON."""
    root = next(e["body"] for e in batch if e["type"] == "trace-create")
    trace = root["id"]
    root_id = hash_of([trace, "root"])[:16]
    common = {"langfuse.trace.name": root["name"]}
    if root.get("sessionId"):
        common["langfuse.session.id"] = root["sessionId"]
    for key, value in root.get("metadata", {}).items():
        common["langfuse.trace.metadata." + key] = str(value)

    def ns(at):
        delta = datetime.fromisoformat(at) - datetime(1970, 1, 1, tzinfo=UTC)
        return str((delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000)

    def span(body, parent=None):
        attrs = dict(common)
        attrs["langfuse.observation.type"] = "span"
        for key, value in body.get("metadata", {}).items():
            attrs["langfuse.observation.metadata." + key] = str(value)
        if body.get("level") == "ERROR":
            attrs["langfuse.observation.level"] = "ERROR"
        result = {
            "traceId": trace,
            "spanId": body["id"],
            "name": body["name"],
            "kind": 1,
            "startTimeUnixNano": ns(body["startTime"]),
            "endTimeUnixNano": ns(body["endTime"]),
            "attributes": [
                {"key": key, "value": {"stringValue": value}} for key, value in attrs.items()
            ],
            "status": {"code": 2 if body.get("level") == "ERROR" else 0},
        }
        if parent:
            result["parentSpanId"] = parent
        return result

    children = [e["body"] for e in batch if e["type"] == "span-create"]
    earliest = min([root["timestamp"]] + [b["startTime"] for b in children])
    latest = max([e["timestamp"] for e in batch] + [b["endTime"] for b in children])
    spans = [span({"id": root_id, "name": root["name"], "startTime": earliest, "endTime": latest})]
    spans.extend(span(body, root_id) for body in children)
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "perihelion"}}]
                },
                "scopeSpans": [{"scope": {"name": "perihelion.studio"}, "spans": spans}],
            }
        ]
    }


def send(settings, batch):
    base, keys = settings
    with httpx.Client(auth=keys, timeout=8, follow_redirects=False) as client:
        response = client.post(
            base + "/api/public/otel/v1/traces",
            json=otlp_payload(batch),
            headers={"x-langfuse-ingestion-version": "4"},
        )
        response.raise_for_status()
        partial = response.json().get("partialSuccess", {})
        if int(partial.get("rejectedSpans", 0)):
            raise ValueError("incomplete trace ingestion")
        # Langfuse still supports score-create batches on the ingestion API.
        scores = [e for e in batch if e["type"] == "score-create"]
        for offset in range(0, len(scores), 50):
            chunk = scores[offset : offset + 50]
            response = client.post(base + "/api/public/ingestion", json={"batch": chunk})
            response.raise_for_status()
            result = response.json()
            if result.get("errors") or {x["id"] for x in result["successes"]} != {
                x["id"] for x in chunk
            }:
                raise ValueError("incomplete ingestion")
