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
            blocked_reason=s.get("blocked_reason"),
            summary=s.get("plan", {}).get("narrative_goal", ""),
        )
        for key, g in s["groups"].items():
            cards = [
                r
                for shot in s["board"]["shots"]
                if shot["shot_id"] in g["shot_ids"]
                for r in shot["card_refs"]
            ]
            view["groups"].append(
                {
                    "group_id": key,
                    "title": key,
                    "state": g["status"],
                    "cards": cards,
                    "locked": bool(set(g["shot_ids"]).intersection(s["locked"])),
                    "description": g.get("instruction", ""),
                    "blocked_reason": g.get("blocked_reason"),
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
