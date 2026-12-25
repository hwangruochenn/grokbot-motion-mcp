"""Project-scoped V4 planning. The host supplies trusted subtitles and service ports."""

import base64
import json
import sqlite3
import subprocess
from contextlib import closing
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

from pydantic import Field, StringConstraints

from perihelion.card_retrieval import CardRetriever
from perihelion.m4 import Query, prepare, rank
from perihelion.projects.alignment import StrictModel, Subtitle, TimeRange
from perihelion.projects.intent import (
    Evidence,
    IntentFrame,
    IntentRun,
    RetrievalHints,
    check_evidence,
    validate_frame,
)
from perihelion.runtime.contracts import ActionTarget, Group, MemoryTopic, Storyboard, VisualPlan
from perihelion.runtime.contracts import Id as ID
from perihelion.studio_media import resolve_card_media

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Nonempty = Field(min_length=1)


class Segment(RetrievalHints):
    segment_id: ID
    subtitle_ids: list[ID] = Nonempty
    frame: IntentFrame


class Choice(StrictModel):
    query_id: ID
    mode: Literal["full", "partial", "combine", "discard"]
    candidate_ids: list[ID]
    reason: str = ""


class Scene(StrictModel):
    scene_id: ID
    segment_ids: list[ID] = Nonempty
    goal: Text


class Visual(StrictModel):
    revision_id: ID
    style: Text
    narrative_goal: Text
    continuity_rules: list[str] = Field(default_factory=list)
    scenes: list[Scene] = Nonempty
    decisions: list[Choice] = Field(default_factory=list)


class Action(StrictModel):
    at_ms: int
    anchor: Evidence
    action: Text


class Ref(StrictModel):
    query_id: ID
    candidate_id: ID
    action_indices: list[int] = Field(default_factory=list)


class Shot(TimeRange):
    shot_id: ID
    segment_ids: list[ID] = Nonempty
    actions: list[Action] = Nonempty
    memory_topics: list[MemoryTopic] = Field(default_factory=list, max_length=12)
    action_targets: list[ActionTarget] = Field(default_factory=list, max_length=7)
    references: list[Ref] = Field(default_factory=list)
    curated_card_ids: list[ID] = Field(default_factory=list)
    material_slots: list[ID] = Field(default_factory=list)
    entry_state: Text
    exit_state: Text


class Board(StrictModel):
    plan_revision_id: ID
    shots: list[Shot] = Nonempty
    groups: list[Group] = Nonempty


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(items):
    require(len(items) == len(set(items)), "duplicate ID")


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)


def digest(data):
    return sha256(encode(data).encode()).hexdigest()


class Director:
    """One trusted workspace per workflow. No file names or privileges from MCP."""

    def __init__(
        self,
        root: Path,
        project_id,
        workflow_id,
        subtitles: list[Subtitle],
        settings,
        *,
        estimated=True,
        retriever=None,
        method="baseline",
        allow_rerank_fallback=False,
        services=None,
        simulated=None,
        workflow=None,
        production_authority=None,
        preferences=None,
        timeline_duration_ms=None,
    ):
        self.lines = {s.id: s for s in subtitles}
        require(
            subtitles
            and len(self.lines) == len(subtitles)
            and all(s.text.strip() for s in subtitles),
            "invalid subtitles",
        )
        require(
            all(a.end_ms <= b.start_ms for a, b in pairwise(subtitles)),
            "subtitle overlap",
        )
        if timeline_duration_ms is not None:
            require(timeline_duration_ms >= subtitles[-1].end_ms, "timeline shorter than subtitles")
        self.timeline_duration_ms = timeline_duration_ms
        self.estimated = estimated
        self.project_id = project_id
        self.cfg = settings
        self.reader = retriever
        self.method = method
        self.allow_rerank_fallback = allow_rerank_fallback
        self.services = dict(services or {})
        if production_authority is not None:
            self.services.update(production_ports(production_authority))
        self.workflow = workflow
        self.workflow_id = workflow_id
        if workflow is not None:
            state = workflow.snapshot()
            require(
                (state["project_id"], state["workflow_id"]) == (project_id, workflow_id),
                "wrong workflow",
            )
            self.services["project_task"] = lambda _: {"groups": workflow.snapshot()["groups"]}
            self.services["project_revision"] = lambda p: self.payload(p["revision_id"])
            self.services["project_snapshot"] = lambda _: workflow.snapshot()
        if preferences is not None:
            self.services["recall_preferences"] = lambda p: preferences.recall(
                project_id,
                card_uid=p.get("card_uid"),
                pattern_id=p.get("pattern_id"),
                current=p.get("current"),
            )
        if simulated is None:
            simulated = retriever is not None and not isinstance(retriever, CardRetriever)
        self.simulated = simulated
        scope = [project_id, workflow_id, estimated, simulated, [s.model_dump() for s in subtitles]]
        if timeline_duration_ms is not None:
            scope.append(timeline_duration_ms)
        self.scope = digest(scope)
        root.mkdir(parents=True, exist_ok=True)
        self.db = root / "director.sqlite3"
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS records(scope TEXT, kind TEXT, id TEXT, body TEXT, PRIMARY KEY(scope,kind,id))"
            )

    def put(self, kind, key, obj):
        body = encode(obj)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO records VALUES(?,?,?,?)", (self.scope, kind, key, body)
            )
            saved = db.execute(
                "SELECT body FROM records WHERE scope=? AND kind=? AND id=?",
                (self.scope, kind, key),
            ).fetchone()
            require(saved[0] == body, "immutable revision conflict")
        return obj

    def get(self, kind, key):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute(
                "SELECT body FROM records WHERE scope=? AND kind=? AND id=?",
                (self.scope, kind, key),
            ).fetchone()
        if not row:
            raise KeyError(kind)
        return json.loads(row[0])

    def from_run(self, run: IntentRun, segment_ids):
        require(
            run.project_id == self.project_id
            and [s for seg in run.segments for s in seg.subtitles] == list(self.lines.values()),
            "wrong source",
        )
        return self.intents(
            [
                Segment(
                    segment_id=k,
                    subtitle_ids=[s.id for s in seg.subtitles],
                    frame=seg.frame,
                    **seg.retrieval_hints.model_dump(),
                )
                for k, seg in zip(segment_ids, run.segments, strict=True)
                if seg.frame and seg.retrieval_hints
            ],
            run.model,
            run.global_context,
        )

    def intents(self, segments: list[Segment], model="codex", context=None, *, trust_semantics=False):
        unique([s.segment_id for s in segments])
        require(
            [i for s in segments for i in s.subtitle_ids] == list(self.lines), "subtitle coverage"
        )
        lines = list(self.lines.values())
        offset = pos = 0
        bundles = []
        for s in segments:
            current = [self.lines[i] for i in s.subtitle_ids]
            if not trust_semantics:
                validate_frame(s.frame, current, lines[:pos], lines[pos + len(current) :], context)
            s.validate_for(s.frame)
            text = "".join(l.text for l in current)
            bundles.append(
                {
                    "schema": "intent_bundle.v1",
                    **s.model_dump(),
                    "model": model,
                    "text": text,
                    "start_char": offset,
                    "end_char": offset + len(text),
                    "estimated": self.estimated,
                    "start_ms": current[0].start_ms,
                    "end_ms": current[-1].end_ms,
                }
            )
            offset += len(text)
            pos += len(current)
        key = digest(bundles)
        return self.put("intents", key, {"bundle_id": key, "segments": bundles})

    def source(self):
        if self.reader is None:
            self.reader = CardRetriever(self.cfg, None, None)
        return self.reader

    def search(self, bundle_id, segment_id):
        segments = self.get("intents", bundle_id)["segments"]
        b = {s["segment_id"]: s for s in segments}[segment_id]
        reader = self.source()
        query = Query(
            utterance=b["text"],
            frame=b["frame"],
            duration_sec=(b["end_ms"] - b["start_ms"]) / 1000,
            retrieval_hints={k: b[k] for k in RetrievalHints.model_fields},
        )
        snap = prepare(query, reader)
        result = rank(snap, self.method, settings=self.cfg)
        if result.status == "fallback" and not self.allow_rerank_fallback:
            raise RuntimeError("rerank failed")
        channels = {
            "semantic": snap.rankings.semantic,
            "structure": snap.rankings.structure,
            **{f"beat_{i}": g.hits for i, g in enumerate(snap.rankings.beats)},
        }
        pool = {c.id: c for c in snap.candidates}
        rows = []
        for n, key in enumerate(result.order, 1):
            c = pool[key]
            card = reader.get_card(c.card_uid, c.content_hash)
            media = resolve_card_media(self.cfg.studio_media_root, card)
            rows.append(
                {
                    "candidate_id": key,
                    "rank": n,
                    "card_uid": c.card_uid,
                    "content_hash": c.content_hash,
                    "mode": c.mode,
                    "beat_id": c.beat_id,
                    "query_beat_ids": c.query_beat_ids,
                    "channel_ranks": c.ranks,
                    "action_indices": c.action_indices,
                    "card_origin_ms": round(card.start * 1000),
                    "source_start_ms": round(c.source_start_sec * 1000),
                    "source_end_ms": round(c.source_end_sec * 1000),
                    "scores": {k: channels[k][v - 1].score for k, v in c.ranks.items()},
                    "rrf": c.rrf,
                    "rerank_score": result.scores.get(key),
                    "evidence": media.model_dump(),
                    "actions": [
                        {
                            "index": i,
                            "action": card.actions[i].action,
                            "cue": card.actions[i].cue,
                            "clip_ms": round(card.actions[i].clip_sec * 1000),
                        }
                        for i in c.action_indices
                    ],
                }
            )
        data = {
            "schema": "retrieval.v1",
            "bundle_id": bundle_id,
            "segment_id": segment_id,
            "index_version": snap.profile_version,
            "simulated": self.simulated,
            "method": self.method,
            "status": result.status,
            "top": result.top,
            "excluded": snap.excluded,
            "candidates": rows,
            "decisions": [d.model_dump() for d in result.decisions],
        }
        return self.put("query", digest(data), dict(data, query_id=digest(data)))

    def evidence(self, query_id, candidate_id):
        q = self.get("query", query_id)
        return {c["candidate_id"]: c for c in q["candidates"]}[candidate_id]

    def frame(self, query_id, candidate_id, action_index):
        c = self.evidence(query_id, candidate_id)
        action = {a["index"]: a for a in c["actions"]}[action_index]
        card = self.source().get_card(c["card_uid"], c["content_hash"])
        root = self.cfg.studio_media_root
        url = resolve_card_media(root, card).preview_url
        if not url or url != c["evidence"]["preview_url"]:
            raise FileNotFoundError
        path = (root / unquote(url.removeprefix("/media/"))).resolve()
        require(path.is_relative_to((root / "videos").resolve()), "invalid media")
        frame = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-ss",
                str(action["clip_ms"] / 1000),
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:-2",
                "-c:v",
                "mjpeg",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15,
            check=True,
        )
        require(frame.stdout.startswith(b"\xff\xd8"), "missing frame")
        return {
            "query_id": query_id,
            "candidate_id": candidate_id,
            "clip_ms": action["clip_ms"],
            "mime_type": "image/jpeg",
            "data": base64.b64encode(frame.stdout).decode(),
        }

    def visual(self, bundle_id, plan: Visual, *, creative=False):
        segments = self.get("intents", bundle_id)["segments"]
        ids = [b["segment_id"] for b in segments]
        if not creative:
            unique([s.scene_id for s in plan.scenes])
            require([i for s in plan.scenes for i in s.segment_ids] == ids, "scene coverage")
            covered = []
            for d in plan.decisions:
                q = self.get("query", d.query_id)
                require(q["bundle_id"] == bundle_id, "stale query")
                covered.append(q["segment_id"])
                unique(d.candidate_ids)
                picks = [self.evidence(d.query_id, k) for k in d.candidate_ids]
                if d.mode == "combine":
                    require(len(picks) >= 2, "combination needs multiple references")
                elif d.mode == "discard":
                    require(not picks, "discard has references")
                else:
                    require(len(picks) == 1 and picks[0]["mode"] == d.mode, "wrong reuse mode")
                require(all(p["actions"] for p in picks), "missing actions")
            require(covered == ids, "mandatory retrieval missing or unordered")
        return self.put(
            "visual",
            plan.revision_id,
            {
                "schema": "visual_plan.v1",
                "bundle_id": bundle_id,
                "simulated": self.simulated,
                **plan.model_dump(),
            },
        )

    def storyboard(self, board: Board, save=False, *, creative=False):
        rev = board.plan_revision_id
        plan = self.get("visual", rev)
        segments = self.get("intents", plan["bundle_id"])["segments"]
        selected = {} if creative else {
            (d["query_id"], key): b["segment_id"]
            for b, d in zip(segments, plan["decisions"], strict=True)
            for key in d["candidate_ids"]
        }
        used = set()
        full_timeline = creative and self.timeline_duration_ms is not None
        cursor = 0 if full_timeline else segments[0]["start_ms"]
        timeline_end = self.timeline_duration_ms if full_timeline else segments[-1]["end_ms"]
        output = board.model_dump()
        for shot, row in zip(board.shots, output["shots"], strict=True):
            require(shot.start_ms == cursor, "shot gap or overlap")
            cursor = shot.end_ms
            active = [b for b in segments if b["start_ms"] < cursor and b["end_ms"] > shot.start_ms]
            if creative:
                row["segment_ids"] = [b["segment_id"] for b in active] or shot.segment_ids
            else:
                require([b["segment_id"] for b in active] == shot.segment_ids, "shot segment mismatch")
                allowed = {i: self.lines[i].text for b in active for i in b["subtitle_ids"]}
                previous = shot.start_ms
                for a in shot.actions:
                    check_evidence(a.anchor, allowed)
                    line = self.lines[a.anchor.subtitle_id]
                    require(
                        previous <= a.at_ms < cursor and line.start_ms <= a.at_ms < line.end_ms,
                        "invalid action anchor",
                    )
                    previous = a.at_ms
            for r, out in zip(shot.references, row["references"], strict=True):
                key = (r.query_id, r.candidate_id)
                if creative:
                    require(self.get("query", r.query_id)["bundle_id"] == plan["bundle_id"], "stale query")
                else:
                    require(selected.get(key) in shot.segment_ids, "unselected reference")
                c = self.evidence(*key)
                indices = r.action_indices
                available = c["action_indices"]
                if creative:
                    indices = out["action_indices"] = sorted(set(indices).intersection(available)) or available
                require(bool(indices) and all(i in available for i in indices)
                        and indices == sorted(set(indices)), "action interval mismatch")
                if indices != available:
                    times = {a["index"]: a["clip_ms"] for a in c["actions"]}
                    start = available.index(indices[0])
                    end = available.index(indices[-1]) + 1
                    c = dict(c, source_start_ms=c["source_start_ms"] + times[available[start]] - times[available[0]],
                             source_end_ms=c["source_end_ms"] if end == len(available) else
                             c["source_start_ms"] + times[available[end]] - times[available[0]])
                self.source().get_card(c["card_uid"], c["content_hash"])
                out.update(
                    {
                        k: c[k]
                        for k in (
                            "card_uid",
                            "content_hash",
                            "beat_id",
                            "source_start_ms",
                            "source_end_ms",
                        )
                    }
                )
                used.add(key)
        require(
            cursor == timeline_end and (creative or used == selected.keys()), "incomplete storyboard"
        )
        output.update(schema="storyboard.v1", estimated=self.estimated, simulated=self.simulated)
        self._wire(plan, output)
        return self.put("board", rev, output) if save else output

    @staticmethod
    def _wire(plan, output):
        """Produce A's strict submit_plan payload from verified B records."""
        visual = dict(plan)
        visual["style"] = {
            "description": visual["style"],
            "bundle_id": visual.pop("bundle_id"),
            "estimated": output["estimated"],
            "simulated": visual.pop("simulated"),
        }
        visual["query_ids"] = [d["query_id"] for d in visual["decisions"]]
        board = {k: v for k, v in output.items() if k not in ("estimated", "simulated", "shots")}
        board["shots"] = []
        for source in output["shots"]:
            row = dict(source)
            row["anchors"] = [{"at_ms": a["at_ms"], **a["anchor"]} for a in row["actions"]]
            row["card_refs"] = row.pop("references")
            for name in ("entry_state", "exit_state"):
                row[name] = {"description": row[name]}
            board["shots"].append(row)
        return {
            "plan": VisualPlan.model_validate(visual).wire(),
            "storyboard": Storyboard.model_validate(board).wire(),
        }

    def payload(self, revision_id):
        return self._wire(self.get("visual", revision_id), self.get("board", revision_id))

    def submit(self, revision_id, command_id, expected_version, target_revision_id):
        if self.workflow is None:
            raise KeyError("workflow")
        return self.workflow.command(
            {
                "schema": "command.v1",
                "project_id": self.project_id,
                "workflow_id": self.workflow_id,
                "command_id": command_id,
                "expected_version": expected_version,
                "target_revision_id": target_revision_id,
                "op": "submit_plan",
                "payload": self.payload(revision_id),
            },
            actor="director",
        )


def production_ports(authority):
    """Host resolves approved attempt IDs to C Workspace calls. Never accept paths or grants."""

    def render(payload):
        workspace, kwargs = authority.group(payload["attempt_id"])
        require(kwargs["task"]["attempt_id"] == payload["attempt_id"], "attempt mismatch")
        return workspace.render(**kwargs)

    def compose(payload):
        workspace, kwargs = authority.cut(payload["revision_id"])
        require(kwargs["grant"]["revision_id"] == payload["revision_id"], "cut mismatch")
        return workspace.cut(**kwargs)

    return {"render_group": render, "compose_cut": compose}
