"""Select only confirmed project evidence needed by each intent request."""

from .alignment import Subtitle
from .intent import GlobalContext
from .workflow import Project


def cues(lines: list[Subtitle]) -> list[dict]:
    return [line.model_dump() for line in lines]


class ContextBuilder:
    def __init__(self, project: Project):
        if not project.confirmed or not project.subtitles or project.visuals is None:
            raise ValueError("complete the M1 handoff before running intent analysis")
        self.lines = project.subtitles
        self.locks = [
            {"kind": visual.kind, **visual.timeline.model_dump()}
            for visual in project.visuals
            if visual.locked
        ]

    def segmentation(self) -> dict:
        return {"subtitles": cues(self.lines), "locked_visuals": self.locks}

    def extraction(
        self,
        info: GlobalContext | None,
        before: list[Subtitle],
        current: list[Subtitle],
        after: list[Subtitle],
        reason: str,
    ) -> dict:
        return {
            "global_context": info.model_dump() if info else None,
            "current": cues(current),
            "before": cues(before),
            "after": cues(after),
            "segment_purpose": reason,
            "locked_visuals": [
                lock.copy()
                for lock in self.locks
                if lock["start_ms"] < current[-1].end_ms and current[0].start_ms < lock["end_ms"]
            ],
        }


def input_refs(payload: dict) -> dict[str, list[str]]:
    refs = {
        key: [line["id"] for line in payload[key]]
        for key in ("subtitles", "before", "current", "after")
        if key in payload
    }
    if info := payload.get("global_context"):
        for key in ("entities", "groups"):
            refs[key] = [item["id"] for item in info[key]]
    refs["locked_visuals"] = [
        f"{lock['kind']}@{lock['start_ms']}-{lock['end_ms']}" for lock in payload["locked_visuals"]
    ]
    return refs
