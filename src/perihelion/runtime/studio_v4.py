"""Studio adapter. Host resolves workflow identity from its authenticated request."""

from fastapi import HTTPException

from .workflow_v4 import Rejected


class StudioV4:
    def __init__(self, create, resolve, *, preference=None, decorate=None):
        self.create = create
        self.resolve = resolve
        self.preference = preference
        self.decorate = decorate

    def start(self, data, request):
        w = self.create(data, request)
        return self.snapshot(w.snapshot()["workflow_id"], request)

    def _authorized(self, key, request):
        w = self.resolve(key, request)
        if not w or w.snapshot()["workflow_id"] != key:
            raise HTTPException(404, "workflow unavailable")
        return w

    def snapshot(self, workflow, request):
        w = self._authorized(workflow, request)
        s = w.snapshot()
        view = {k: s[k] for k in ("workflow_id", "project_id", "revision_id", "version", "state")}
        view.update(
            groups=[],
            queue_capacity=w.capacity,
            curated_clip_ranges=True,
            has_group_dependencies=any(g["depends_on"] for g in s["groups"].values()),
            auto_repair=bool(s.get("auto_repair")),
            solo_group=s.get("solo_group"),
            blocked_reason=s.get("blocked_reason"),
            summary=s.get("plan", {}).get("narrative_goal", ""),
        )
        for key, g in s["groups"].items():
            shots = [shot for shot in s["board"]["shots"] if shot["shot_id"] in g["shot_ids"]]
            cards = [
                dict(r, shot_id=shot["shot_id"], shot_start_ms=shot["start_ms"], shot_end_ms=shot["end_ms"])
                for shot in shots
                for r in shot["card_refs"]
            ]
            motion_shots = [
                {
                    "shot_id": shot["shot_id"],
                    "start_ms": shot["start_ms"],
                    "end_ms": shot["end_ms"],
                    "card_uids": list(dict.fromkeys(r["card_uid"] for r in shot["card_refs"])),
                    "actions": [a.get("action", "") for a in shot["actions"]],
                    "curated_card_ids": shot.get("curated_card_ids", []),
                    "design_uses": [u for u in s.get("design_uses", [])
                                    if u["shot_id"] == shot["shot_id"]],
                }
                for shot in shots
            ]
            view["groups"].append(
                {
                    "group_id": key,
                    "title": key,
                    "state": g["status"],
                    "is_revision": bool(g.get("prior_result")),
                    "waiting_for": [d for d in g["depends_on"] if s["groups"][d]["status"] != "completed"],
                    "cards": cards,
                    "motion_shots": motion_shots,
                    "locked": bool(set(g["shot_ids"]).intersection(s["locked"])),
                    "description": g.get("instruction", ""),
                    "blocked_reason": g.get("blocked_reason"),
                    "diagnosis": g.get("diagnosis"),
                    "repair": g.get("pending_repair") or g.get("task", {}).get("inputs", {}).get("repair"),
                }
            )
        if s["history"]:
            view["previous"] = s["history"][-1]
        if self.decorate:
            self.decorate(view, s, request)
        return view

    def command(self, data, request):
        w = self._authorized(data["workflow_id"], request)
        try:
            if data["op"].endswith("_preference"):
                if not self.preference:
                    raise HTTPException(503, "preference service unavailable")
                return self.preference(w, data, request)
            return w.command(data, actor="user")
        except Rejected as exc:
            raise HTTPException(exc.status, exc.detail) from exc
