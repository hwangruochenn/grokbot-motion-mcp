"""Project trusted M8 events into current evidence. Never writes preferences."""

import json
import re

from . import digest


def evidence(ledger, workflow, after=0):
    records = ledger.rows(
        """SELECT position,body FROM events JOIN sources USING(source)
        JOIN workflows USING(workflow) WHERE workflow=? AND source='studio:'||workflow
        AND NOT EXISTS (SELECT 1 FROM gaps WHERE gaps.job=workflows.job) ORDER BY seq""",
        workflow,
    )
    verified = set()
    heads = {}
    approved = set()
    active = {}
    viewed = set()
    for row in records:
        e = json.loads(row["body"])
        p = e["payload"]
        kind = e["type"]
        seg = e["segment_id"]
        rev = e["revision_id"]
        if seg and rev:
            if kind in (
                "revision_created",
                "segment_revised",
                "retrieval_completed",
                "plan_approved",
            ):
                heads[seg] = rev
            if kind == "plan_approved" and e["actor"] == "user":
                approved.add((seg, rev))
            if kind == "segment_unlocked":
                approved.discard((seg, rev))
            if kind == "candidate_viewed" and e["actor"] == "user":
                viewed.add((seg, p.get("retrieval_id"), p.get("candidate_id")))
        if kind in ("segment_revised", "segment_unlocked", "revision_created", "revision_undone"):
            verified.clear()
        if kind not in ("export_verified", "export_committed", "export_revoked"):
            continue
        key = digest(p)
        if kind == "export_revoked":
            active.pop(key, None)
            continue
        if kind == "export_verified":
            if (
                e["actor"] == "system"
                and p.get("status") == "export_verified"
                and p.get("errors") == []
                and p.get("segments")
                and all(
                    re.fullmatch("[0-9a-f]{64}", p.get(k) or "")
                    for k in ("sha256", "request_sha256")
                )
                and all(
                    s.get("approved") is True
                    and s.get("locked") is True
                    and (s["segment_id"], s["revision_id"]) in approved
                    and s.get("revision_id")
                    and heads.get(s["segment_id"]) == s["revision_id"]
                    for s in p["segments"]
                )
            ):
                verified.add(key)
            continue
        if key not in verified or e["actor"] != "user" or key in active:
            continue
        actions = []
        for s in p["segments"]:
            for a in s.get("source_actions", []):
                indices = a.get("action_indices")
                if not (
                    a.get("card_uid")
                    and a.get("version_hash")
                    and indices
                    and all(type(i) is int and i >= 0 for i in indices)
                ):
                    continue
                actions.append(
                    {
                        "segment_id": s["segment_id"],
                        "revision_id": s["revision_id"],
                        "card_uid": a["card_uid"],
                        "version_hash": a["version_hash"],
                        "action_indices": indices,
                        "mode": a.get("mode"),
                        "viewed": True
                        if (s["segment_id"], a.get("retrieval_id"), a.get("candidate_id")) in viewed
                        else None,
                    }
                )
        if actions:
            active[key] = {
                "position": row["position"],
                "event_id": e["event_id"],
                "request_sha256": p["request_sha256"],
                "actions": actions,
            }
    return [item for item in active.values() if item["position"] > after]
