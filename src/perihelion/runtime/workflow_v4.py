"""Atomic V4 control plane. Only trusted host adapters may supply actor and evidence."""

import json
from datetime import UTC, datetime

from pydantic import ValidationError

from .contracts import Command, Cut, Event, ProductionResult, ProductionTask, Storyboard, VisualPlan
from .store import digest, dump, uid


class Rejected(ValueError):
    def __init__(self, status, message, s):
        self.status = status
        self.detail = {
            "code": str(status),
            "message": message,
            "retryable": status == 409,
            "current_version": s["version"],
        }
        super().__init__(message)


class Workflow:
    def __init__(
        self, store, project_id, workflow_id, job_id, *, capacity=2, max_attempts=3, verify=None
    ):
        if min(capacity, max_attempts) < 1:
            raise ValueError("invalid limits")
        self.store, self.capacity, self.limit, self.verify = store, capacity, max_attempts, verify
        self.scope = "v4:" + dump([project_id, workflow_id])
        with store.tx() as c:
            s = {
                "project_id": project_id,
                "workflow_id": workflow_id,
                "job_id": job_id,
                "run_id": uid(),
                "state": "draft",
                "version": 0,
                "revision_id": "draft",
                "locked": [],
                "groups": {},
                "history": [],
                "used": ["draft"],
                "threads": {},
            }
            c.execute("INSERT OR IGNORE INTO v4_state VALUES(?,?)", (self.scope, dump(s)))
            if self._load(c)["job_id"] != job_id:
                raise Rejected(403, "job mismatch", s)

    def _load(self, c):
        return json.loads(
            c.execute("SELECT data FROM v4_state WHERE scope=?", (self.scope,)).fetchone()[0]
        )

    def snapshot(self):
        with self.store.tx(False) as c:
            return self._load(c)

    def events(self, after=0):
        with self.store.tx(False) as c:
            return [
                json.loads(r[0])
                for r in c.execute(
                    "SELECT body FROM v4_log WHERE scope=? AND seq>? ORDER BY seq",
                    (self.scope, after),
                )
            ]

    def _save(self, c, s, kind, actor, payload, parent=None):
        s["version"] += 1
        e = Event(
            schema="event.v1",
            event_id=uid(),
            seq=s["version"],
            at=datetime.now(UTC).isoformat(),
            type=kind,
            actor=actor,
            parent_revision_id=parent,
            payload=payload,
            **{k: s[k] for k in ("project_id", "workflow_id", "job_id", "run_id", "revision_id")},
        )
        raw = dump(s)
        c.execute("UPDATE v4_state SET data=? WHERE scope=?", (raw, self.scope))
        c.execute("INSERT INTO v4_log VALUES(?,?,?,?)", (self.scope, e.seq, dump(e.wire()), raw))
        return e.event_id

    def command(self, data, *, actor):
        with self.store.tx() as c:
            s = self._load(c)
            try:
                cmd = Command.model_validate(data)
                op = cmd.op
                role = {
                    "submit_plan": "director",
                    "submit_cut": "composer",
                    "export": "exporter",
                }.get(op, "user")
                if (
                    actor != role
                    or cmd.project_id != s["project_id"]
                    or cmd.workflow_id != s["workflow_id"]
                ):
                    raise Rejected(403, "forbidden", s)
                fp = digest(dump([actor, cmd.wire()]).encode())
                old = c.execute(
                    "SELECT fingerprint,response FROM commands WHERE scope=? AND id=?",
                    (self.scope, cmd.command_id),
                ).fetchone()
                if old:
                    if fp != old[0]:
                        raise Rejected(409, "command reused", s)
                    return json.loads(old[1])
                if (cmd.expected_version, cmd.target_revision_id) != (
                    s["version"],
                    s["revision_id"],
                ):
                    raise Rejected(409, "stale command", s)
                if op.startswith("approve_") and cmd.payload:
                    raise Rejected(422, "unexpected approval payload", s)
                self._apply(s, op, cmd.payload)
                event = self._save(
                    c,
                    s,
                    op,
                    actor,
                    dict(
                        command_id=cmd.command_id,
                        **{
                            k: v
                            for k, v in cmd.payload.items()
                            if k in ("group_id", "scope", "instruction", "card_uid", "pattern_id")
                        },
                    ),
                    cmd.target_revision_id,
                )
            except (ValidationError, KeyError, TypeError, IndexError) as exc:
                raise Rejected(422, "invalid payload", s) from exc
            result = {
                "command_id": cmd.command_id,
                "event_id": event,
                "version": s["version"],
                "state": s["state"],
                "revision_id": s["revision_id"],
            }
            c.execute(
                "INSERT INTO commands VALUES(?,?,?,?)",
                (self.scope, cmd.command_id, fp, dump(result)),
            )
            return result

    def _apply(self, s, op, p):
        state = s["state"]
        groups = s["groups"]

        def require(ok, message="invalid transition", status=409):
            if not ok:
                raise Rejected(status, message, s)

        def revision(r):
            require(r not in s["used"], "revision reused")
            s["used"].append(r)
            s["revision_id"] = r

        if op == "start":
            require(state == "draft")
            s["state"] = "planning"
        elif op == "submit_plan":
            require(state == "planning")
            plan = VisualPlan.model_validate(p["plan"])
            board = Storyboard.model_validate(p["storyboard"])
            require(plan.revision_id == board.plan_revision_id, "plan mismatch", 422)
            revision(plan.revision_id)
            s.update(
                plan=plan.wire(),
                board=board.wire(),
                state="awaiting_plan",
                groups={
                    g.group_id: dict(**g.wire(), status="pending", tries=0) for g in board.groups
                },
            )
        elif op == "approve_plan":
            require(state == "awaiting_plan")
            s.update(approved_plan=s["revision_id"], state="producing")
        elif op == "submit_cut":
            require(state == "composing")
            cut = Cut.model_validate(p)
            require(
                cut.group_versions
                == [groups[g["group_id"]]["result"]["attempt_id"] for g in s["board"]["groups"]]
            )
            require(cut.checks and all(cut.checks.values()), "failed checks", 422)
            require(self.verify and self.verify(cut.wire()), "unverified cut")
            revision(cut.revision_id)
            s.update(cut=cut.wire(), state="awaiting_cut")
        elif op == "approve_cut":
            require(state == "awaiting_cut")
            s.update(approved_cut=s["revision_id"], state="accepted")
        elif op == "export":
            require(state == "accepted" and s["approved_cut"] == s["revision_id"])
            require(
                self.verify and self.verify(s["cut"]) and p["digest"] == s["cut"]["export_digest"],
                "unverified export",
            )
            style = s["plan"]["style"]
            require(not style.get("simulated") and not style.get("estimated"), "preview only")
            s["state"] = "exported"
        elif op == "pause":
            require(state in ("producing", "composing", "planning"))
            s.update(previous=state, state="paused")
        elif op == "resume":
            require(state == "paused")
            for g in groups.values():
                if g["status"] == "completed":
                    require(self.verify and self.verify(g["result"]), "artifact mismatch")
            s["state"] = s.pop("previous")
        elif op == "cancel":
            require(state not in ("exported", "cancelled"))
            s["state"] = "cancelled"
        elif op == "retry":
            require(state == "producing")
            g = groups[p["group_id"]]
            require(g["status"] == "blocked" and g["tries"] < self.limit)
            if (g.get("blocked_reason") or "").startswith("render.") and g.get("task"):
                g["retry_render_attempt"] = g["task"]["attempt_id"]
            g.update(status="pending", blocked_reason=None)
        elif op in ("lock", "unlock"):
            require(state in ("paused", "producing", "composing", "awaiting_cut", "accepted"))
            shots = groups[p["group_id"]]["shot_ids"] if "group_id" in p else [p["shot_id"]]
            require(
                all(any(shot in g["shot_ids"] for g in groups.values()) for shot in shots),
                "unknown shot",
                404,
            )
            locks = set(s["locked"])
            (locks.update if op == "lock" else locks.difference_update)(shots)
            s["locked"] = sorted(locks)
        elif op in ("edit", "undo"):
            require(state in ("paused", "producing", "composing", "awaiting_cut", "accepted", "exported"))
            if op == "undo":
                require(s["history"], "nothing to undo")
                p = s["history"].pop()
            root = p["group_id"]
            g = groups[root]
            solo = op == "edit" and p.get("solo") is True
            if solo:
                require(state == "paused" and g["status"] == "completed")
                require(all(groups[d]["status"] == "completed" for d in g["depends_on"]))
                require(not any(v["status"] == "running" for v in groups.values()))
                require(p.get("boundary_changed") is False)
            affected = {root}
            if p.get("boundary_changed", True) is not False:
                for _ in groups:
                    affected.update(
                        k for k, v in groups.items() if affected.intersection(v["depends_on"])
                    )
            conflicts = sorted(
                set(s["locked"]).intersection(i for k in affected for i in groups[k]["shot_ids"])
            )
            require(not conflicts, "locked: " + ",".join(conflicts))
            if op == "edit":
                require(
                    isinstance(p["instruction"], str) and p["instruction"].strip(),
                    "invalid instruction",
                    422,
                )
                if p.get("scope") == "card":
                    require(
                        any(
                            ref.get("card_uid") == p["card_uid"]
                            for shot in s["board"]["shots"]
                            if shot["shot_id"] in g["shot_ids"]
                            for ref in shot["card_refs"]
                        ),
                        "unknown card",
                        422,
                    )
                s["history"].append(
                    {
                        "revision_id": s["revision_id"],
                        "group_id": root,
                        "instruction": g.get("instruction", ""),
                        "boundary_changed": p.get("boundary_changed", True),
                    }
                )
            if state == "paused":
                require(all(groups[k]["status"] != "running" for k in affected), "group running")
            g["instruction"] = p["instruction"]
            for k in affected:
                if groups[k].get("result"):
                    groups[k]["prior_result"] = groups[k]["result"]
                for key in ("task", "result", "blocked_reason", "retry_render_attempt"):
                    groups[k].pop(key, None)
                groups[k].update(status="pending", tries=0)
            revision(uid())
            s.update(state="producing", cut=None, approved_cut=None)
            s.pop("solo_group", None)
            if solo:
                s["solo_group"] = root
                s.pop("previous", None)
            elif state == "paused":
                s.update(state="paused", previous="producing")

    def dispatch(self, *, preferences=None, assets=None, render_params=None):
        tasks = []
        with self.store.tx() as c:
            s = self._load(c)
            if s["state"] != "producing":
                return tasks
            groups = s["groups"]
            free = self.capacity - sum(g["status"] == "running" for g in groups.values())
            for k, g in groups.items():
                if s.get("solo_group") and k != s["solo_group"]:
                    continue
                if free <= 0:
                    break
                if (
                    set(g["shot_ids"]).intersection(s["locked"])
                    or g["status"] != "pending"
                    or any(groups[d]["status"] != "completed" for d in g["depends_on"])
                ):
                    continue
                shots = [x for x in s["board"]["shots"] if x["shot_id"] in g["shot_ids"]]
                args = {
                    "group_id": k,
                    "plan_revision_id": s["approved_plan"],
                    "preferences": preferences or [],
                    "asset_ids": (assets or {}).get(k, []),
                    "render_params": render_params or {},
                    "adjacent_state": {
                        d: groups[d]["result"]["attempt_id"] for d in g["depends_on"]
                    },
                    "inputs": {
                        "plan": s["plan"],
                        "shots": shots,
                        "instruction": g.get("instruction", ""),
                    },
                }
                if g.get("retry_render_attempt"):
                    args["inputs"]["retry_render_attempt"] = g.pop("retry_render_attempt")
                attempt = uid()
                t = ProductionTask(
                    schema="production_task.v1",
                    attempt_id=attempt,
                    output_dir=attempt,
                    input_digest=digest(dump(args).encode()),
                    **args,
                )
                g.update(status="running", task=t.wire(), tries=g["tries"] + 1)
                self._save(
                    c,
                    s,
                    "dispatched",
                    "scheduler",
                    {"group_id": k, "attempt_id": attempt, "input_digest": t.input_digest},
                )
                tasks.append(t)
                free -= 1
        return tasks

    def finish(self, result):
        r = ProductionResult.model_validate(result)
        with self.store.tx() as c:
            s = self._load(c)
            for g in s["groups"].values():
                t = g.get("task", {})
                if (
                    s["state"] in ("producing", "paused")
                    and g["status"] == "running"
                    and t.get("attempt_id") == r.attempt_id
                    and t["input_digest"] == r.input_digest
                ):
                    if s.pop("solo_group", None):
                        s.update(state="paused", previous="producing")
                    if set(g["shot_ids"]).intersection(s["locked"]):
                        g.update(status="blocked", blocked_reason="locked")
                        self._save(c, s, "late_result", "producer", r.wire())
                        return False
                    if r.status == "completed":
                        if not self.verify or not self.verify(r.wire()):
                            raise Rejected(422, "unverified result", s)
                        g.update(status="completed", result=r.wire())
                        if all(v["status"] == "completed" for v in s["groups"].values()):
                            s["previous" if s["state"] == "paused" else "state"] = "composing"
                    else:
                        g.update(status="blocked", blocked_reason=r.reason)
                    self._save(c, s, "production_result", "producer", r.wire())
                    return True
            self._save(c, s, "late_result", "producer", r.wire())
            return False

    def run_turn(self, session, prompt, task=None):
        """Start or resume a director/group thread, never retry an ambiguous write."""
        s = self.snapshot()
        key = "director" if task is None else "group." + task.group_id
        if task is not None:
            group = s["groups"].get(task.group_id, {})
            if (
                s["state"] not in ("producing", "paused")
                or group.get("status") != "running"
                or group.get("task") != task.wire()
            ):
                raise Rejected(409, "inactive attempt", s)
        elif s["state"] not in ("planning", "producing", "composing"):
            raise Rejected(409, "inactive director", s)
        try:
            receipt = session.start(key, prompt, s["threads"].get(key, {}).get("thread_id"))
        except (ConnectionError, TimeoutError) as exc:
            reason = "disconnected"
            if isinstance(exc, QuotaExceeded):
                reason = "quota_exhausted"
            if task:
                self.finish(
                    {
                        "schema": "production_result.v1",
                        "attempt_id": task.attempt_id,
                        "input_digest": task.input_digest,
                        "status": "blocked",
                        "reason": reason,
                    }
                )
            else:
                with self.store.tx() as c:
                    current = self._load(c)
                    if current["version"] == s["version"]:
                        current["blocked_reason"] = reason
                        self._save(c, current, "session_blocked", key, {"reason": reason})
            raise
        with self.store.tx() as c:
            current = self._load(c)
            if task is not None:
                # An edit to a different group can advance the project revision
                # while this group's app-server is starting. The attempt itself
                # remains valid unless its own input/task was replaced.
                group = current["groups"].get(task.group_id, {})
                obsolete = (
                    current["state"] not in ("producing", "paused")
                    or group.get("status") != "running"
                    or group.get("task") != task.wire()
                )
            else:
                obsolete = current["state"] == "cancelled" or current["revision_id"] != s["revision_id"]
            if obsolete:
                raise Rejected(409, "obsolete turn", current)
            current["threads"][key] = {k: receipt[k] for k in ("thread_id", "turn_id")}
            if not task:
                current.pop("blocked_reason", None)
            self._save(c, current, "turn_started", "scheduler", current["threads"][key])
        return receipt

    def recover(self, lookup):
        """lookup returns validated result, None for live/unknown, False for confirmed loss."""
        for g in self.snapshot()["groups"].values():
            if g["status"] == "running":
                task = g["task"]
                result = lookup(task)
                if result is False:
                    result = {
                        "schema": "production_result.v1",
                        "attempt_id": task["attempt_id"],
                        "input_digest": task["input_digest"],
                        "status": "blocked",
                        "reason": "disconnected",
                    }
                if result is not None:
                    self.finish(result)
        return self.snapshot()


class QuotaExceeded(ConnectionError):
    pass
