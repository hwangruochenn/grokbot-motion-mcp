"""Local service. Bind change() exclusively to authenticated user actions."""

import json

from .observability import digest, encode
from .observability.v4 import audit, clean

ORDER = ("project", "card", "pattern", "global")
TRANSITIONS = {
    "confirm": (("candidate", "paused"), "active"),
    "reject": (("candidate",), "rejected"),
    "pause": (("active",), "paused"),
    "delete": (("candidate", "active", "paused", "rejected"), "deleted"),
}


class Preferences:
    def __init__(self, ledger):
        self.ledger = ledger
        with ledger.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS preferences(id TEXT PRIMARY KEY, body TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS v4_missing(source TEXT PRIMARY KEY, through_seq INTEGER)"
            )

    @staticmethod
    def _check(db, p):
        for eid in p["source_event_ids"]:
            row = db.execute(
                """SELECT body FROM events JOIN sources USING(source)
              JOIN workflows USING(workflow) WHERE event_id=? AND workflow=?
              AND NOT EXISTS(SELECT 1 FROM gaps WHERE gaps.job=workflows.job)
              AND NOT EXISTS(SELECT 1 FROM v4_missing WHERE v4_missing.source=events.source)
              AND kind IN ('edit_recorded','feedback','segment_revised','feedback_recorded')""",
                (eid, p["workflow_id"]),
            ).fetchone()
            if not row:
                raise ValueError("missing or incomplete evidence")
            event = json.loads(row[0])
            data = event["payload"]
            if event["actor"] != "user" or data.get("status") in (
                "cancelled",
                "rejected",
                "undone",
            ):
                raise ValueError("invalid evidence")
            if p["scope"] == "card" and data.get("card_uid") != p["selector"]["card_uid"]:
                raise ValueError("card mismatch")

    def propose(self, workflow, source_event_ids, rule, scope="once", selector=None):
        """Rules are property -> desired value. A proposal never activates a rule."""
        if scope == "once":
            return None
        if scope not in ORDER or not isinstance(source_event_ids, list) or not source_event_ids:
            raise ValueError("invalid scope or evidence")
        if (
            not isinstance(rule, dict)
            or not rule
            or any(
                not isinstance(v, str) or not v.strip() or clean(v) != v or clean(k) != k
                for k, v in rule.items()
            )
        ):
            raise ValueError("invalid rule")
        selector = dict(selector or {})
        required = {"card": {"card_uid"}, "pattern": {"pattern_id"}, "global": set()}
        if (
            (scope == "project" and not selector.keys() <= {"pattern_id", "card_uid"})
            or (scope != "project" and selector.keys() != required[scope])
            or any(not isinstance(v, str) or not v.strip() for v in selector.values())
        ):
            raise ValueError("invalid selector")
        with self.ledger.transaction() as db:
            owner = db.execute(
                "SELECT project FROM workflows WHERE workflow=?", (workflow,)
            ).fetchone()
            if not owner:
                raise ValueError("unknown workflow")
            if scope == "project":
                selector["project_id"] = owner[0]
            p = {
                "workflow_id": workflow,
                "scope": scope,
                "selector": selector,
                "rule": rule,
                "source_event_ids": sorted(set(source_event_ids)),
                "status": "candidate",
                "version": 1,
            }
            self._check(db, p)
            pid = digest(p)
            p["preference_id"] = pid
            if db.execute(
                "INSERT OR IGNORE INTO preferences VALUES(?,?)", (pid, encode(p))
            ).rowcount:
                audit(db, self.ledger, workflow, p)
            return json.loads(
                db.execute("SELECT body FROM preferences WHERE id=?", (pid,)).fetchone()[0]
            )

    def change(self, pid, action, expected_version):
        allowed, status = TRANSITIONS[action]
        with self.ledger.transaction() as db:
            row = db.execute("SELECT body FROM preferences WHERE id=?", (pid,)).fetchone()
            if not row:
                raise KeyError(pid)
            p = json.loads(row[0])
            if p["version"] != expected_version or p["status"] not in allowed:
                raise ValueError("version or transition conflict")
            if status == "active":
                self._check(db, p)
            if status == "deleted":
                del p["rule"]
            p.update(status=status, version=expected_version + 1)
            db.execute("UPDATE preferences SET body=? WHERE id=?", (encode(p), pid))
            audit(db, self.ledger, p["workflow_id"], p)
            return p

    def list(self, status=None):
        items = [
            json.loads(r["body"])
            for r in self.ledger.rows("SELECT body FROM preferences ORDER BY id")
        ]
        return [p for p in items if status is None or p["status"] == status]

    def recall(self, project_id, *, card_uid=None, pattern_id=None, current=None):
        context = {"project_id": project_id, "card_uid": card_uid, "pattern_id": pattern_id}
        effective = dict(current or {})
        conflicts = {}
        sources = {}
        active = [
            p for p in self.list("active") if all(context[k] == v for k, v in p["selector"].items())
        ]
        for scope in ORDER:
            groups = {}
            for p in active:
                if p["scope"] == scope:
                    for key in p["rule"]:
                        if key not in effective and key not in conflicts:
                            groups.setdefault(key, []).append(p)
            for key, items in groups.items():
                values = {p["rule"][key] for p in items}
                if len(values) > 1:
                    conflicts[key] = items
                else:
                    effective[key] = values.pop()
                    sources[key] = [p["preference_id"] for p in items]
        return {"effective": effective, "conflicts": conflicts, "sources": sources}
