"""Persist script-first recording, subtitle and base-layer revisions in SQLite."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from itertools import pairwise
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field

from .alignment import (
    Alignment,
    ScriptLine,
    StrictModel,
    Subtitle,
    TimeRange,
    align_script,
    read_srt,
)
from .assets import AppliedRepair, Asset, RepairPlan, _checked_path, apply_repairs, import_asset
from .intent import IntentRun


class VisualInput(StrictModel):
    timeline: TimeRange
    kind: Literal["presenter", "screen", "video", "image", "background", "empty"]
    file: str | None = None
    source: TimeRange | None = None
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    locked: bool = True


class VisualPlan(StrictModel):
    audio_sha256: str
    shots: list[VisualInput]


class Visual(StrictModel):
    timeline: TimeRange
    kind: Literal["presenter", "screen", "video", "image", "background", "empty"]
    asset: Asset | None
    source: TimeRange | None
    color: str | None
    locked: bool


class Project(StrictModel):
    id: str
    revision: int
    script: list[ScriptLine]
    recording: Asset
    audio: Asset
    repairs: list[AppliedRepair] = Field(default_factory=list)
    confirmed: bool = False
    draft_subtitles: list[Subtitle] = Field(default_factory=list)
    subtitles: list[Subtitle] = Field(default_factory=list)
    visuals: list[Visual] | None = None

    @property
    def duration_ms(self) -> int:
        if self.audio.duration_ms is None:
            raise ValueError("project audio has no duration")
        return self.audio.duration_ms


class ProjectStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.db = self.root / "project.sqlite3"

    def create(
        self, recording: Asset, script: list[ScriptLine], draft_subtitles: list[Subtitle]
    ) -> Project:
        project = Project(
            id=uuid4().hex,
            revision=1,
            recording=recording,
            audio=recording,
            script=script,
            draft_subtitles=draft_subtitles,
        )
        return self._commit(project, 0, "import")

    def load(self, revision: int | None = None) -> Project:
        if not self.db.is_file():
            raise ValueError("project does not exist. Run init first")
        with closing(sqlite3.connect(self.db)) as conn:
            return self._load_revision(conn, revision)

    @staticmethod
    def _load_revision(conn: sqlite3.Connection, revision: int | None = None) -> Project:
        if revision is None:
            row = conn.execute(
                "SELECT state FROM revisions ORDER BY version DESC LIMIT 1"
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT state FROM revisions WHERE version = ?", (revision,)
            ).fetchone()
        if row is None:
            raise ValueError("project revision does not exist")
        return Project.model_validate_json(row[0])

    def _commit(self, project: Project, expected: int, event: str) -> Project:
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS revisions (
                    version INTEGER PRIMARY KEY,
                    event TEXT NOT NULL,
                    state TEXT NOT NULL
                )
            """)
            actual = conn.execute("SELECT COALESCE(MAX(version), 0) FROM revisions").fetchone()[0]
            if actual != expected:
                raise ValueError("project changed. Reload the current revision and retry")
            conn.execute(
                "INSERT INTO revisions (version, event, state) VALUES (?, ?, ?)",
                (project.revision, event, project.model_dump_json()),
            )
        return project

    def _update(self, project: Project, event: str, **changes: object) -> Project:
        return self._commit(
            project.model_copy(update={"revision": project.revision + 1, **changes}),
            project.revision,
            event,
        )

    def save_intent(self, run: IntentRun) -> int:
        project = self.load(run.source_revision)
        if run.project_id != project.id or run.audio_sha256 != project.audio.sha256:
            raise ValueError("intent run does not match its source project revision")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS intent_runs (
                    id INTEGER PRIMARY KEY,
                    source_revision INTEGER NOT NULL,
                    result TEXT NOT NULL
                )
            """)
            return int(
                conn.execute(
                    "INSERT INTO intent_runs (source_revision, result) VALUES (?, ?)",
                    (run.source_revision, run.model_dump_json()),
                ).lastrowid
            )

    def load_intent(self, source_revision: int | None = None) -> tuple[int, IntentRun]:
        project = self.load(source_revision)
        with closing(sqlite3.connect(self.db)) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'intent_runs'"
            ).fetchone():
                row = conn.execute(
                    "SELECT id, result FROM intent_runs WHERE source_revision = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (project.revision,),
                ).fetchone()
                if row:
                    return row[0], IntentRun.model_validate_json(row[1])
        raise ValueError(f"no intent analysis saved for source revision {project.revision}")

    def repair(self, project: Project, plan: RepairPlan, plan_directory: Path) -> Project:
        require_audio(project, plan.audio_sha256)
        previous_end = 0
        previous_start = -1
        valid_ids = {line.id for line in project.script}
        for edit in plan.edits:
            if (
                edit.line_id not in valid_ids
                or edit.start_ms < previous_end
                or edit.start_ms <= previous_start
                or edit.end_ms < edit.start_ms
                or edit.end_ms > project.duration_ms
            ):
                raise ValueError(f"invalid, overlapping, or out-of-order repair for {edit.line_id}")
            previous_start, previous_end = edit.start_ms, edit.end_ms
        applied = []
        for edit in plan.edits:
            replacement = import_asset(self.root, plan_directory / edit.replacement_file, "audio")
            duration = replacement.duration_ms
            if duration is None:
                raise ValueError("replacement audio has no duration")
            span = edit.replacement_span or TimeRange(start_ms=0, end_ms=duration)
            if span.end_ms > duration:
                raise ValueError(f"replacement span exceeds the recording for {edit.line_id}")
            applied.append(
                AppliedRepair(
                    line_id=edit.line_id,
                    start_ms=edit.start_ms,
                    end_ms=edit.end_ms,
                    replacement=replacement,
                    replacement_span=span,
                )
            )
        audio = apply_repairs(self.root, project.audio, applied)
        return self._update(
            project,
            "repair",
            audio=audio,
            repairs=applied,
            confirmed=False,
            draft_subtitles=[],
            subtitles=[],
            visuals=None,
        )

    def confirm(self, project: Project, digest: str) -> Project:
        require_audio(project, digest)
        _checked_path(self.root, project.audio)
        return (
            project if project.confirmed else self._update(project, "confirm_audio", confirmed=True)
        )

    def align(self, project: Project, alignment: Alignment) -> Project:
        require_audio(project, alignment.audio_sha256)
        if not project.confirmed:
            raise ValueError("confirm the audio before finalizing subtitles")
        captions = align_script(project.script, alignment, project.duration_ms)
        if captions == project.subtitles:
            return project
        return self._update(project, "align_script", subtitles=captions, visuals=None)

    def receive_srt(
        self,
        project_id: str,
        audio_sha256: str,
        expected_revision: int,
        srt_text: str,
        request_id: str | None = None,
    ) -> Project:
        if not self.db.is_file():
            raise ValueError("project does not exist. Run init first")
        payload_hash = subtitle_payload_hash(project_id, audio_sha256, expected_revision, srt_text)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self._load_revision(conn)
            if project.id != project_id:
                raise ValueError(
                    "project_id does not match the M1 project configured for this server"
                )
            if request_id is not None:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS subtitle_requests (
                        request_id TEXT PRIMARY KEY,
                        payload_hash TEXT NOT NULL,
                        revision INTEGER NOT NULL REFERENCES revisions(version)
                    )
                """)
                previous = conn.execute(
                    "SELECT payload_hash, revision FROM subtitle_requests WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if previous is not None:
                    if previous[0] != payload_hash:
                        raise ValueError("request_id already used with a different payload")
                    return self._load_revision(conn, previous[1])
            updated = self._apply_srt(project, audio_sha256, expected_revision, srt_text)
            if updated.revision != project.revision:
                conn.execute(
                    "INSERT INTO revisions (version, event, state) VALUES (?, 'receive_srt', ?)",
                    (updated.revision, updated.model_dump_json()),
                )
            if request_id is not None:
                conn.execute(
                    "INSERT INTO subtitle_requests (request_id, payload_hash, revision) VALUES (?, ?, ?)",
                    (request_id, payload_hash, updated.revision),
                )
            return updated

    def get_subtitle_request(
        self, project_id: str, request_id: str, expected_payload_hash: str | None = None
    ) -> Project | None:
        if not self.db.is_file():
            raise ValueError("project does not exist. Run init first")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("BEGIN")
            project = self._load_revision(conn)
            if project.id != project_id:
                raise ValueError(
                    "project_id does not match the M1 project configured for this server"
                )
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'subtitle_requests'"
            ).fetchone():
                return None
            row = conn.execute(
                "SELECT payload_hash, revision FROM subtitle_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            if expected_payload_hash is not None and row[0] != expected_payload_hash:
                raise ValueError("request_id already used with a different payload")
            return self._load_revision(conn, row[1])

    @staticmethod
    def _apply_srt(
        project: Project, audio_sha256: str, expected_revision: int, srt_text: str
    ) -> Project:
        require_audio(project, audio_sha256)
        if not project.confirmed:
            raise ValueError("confirm the audio before submitting the final SRT")
        captions = read_srt(srt_text, project.duration_ms)
        if not captions:
            raise ValueError("final SRT must contain at least one subtitle")
        if any(current.start_ms < previous.end_ms for previous, current in pairwise(captions)):
            raise ValueError("final SRT subtitles must be in order and cannot overlap")
        if captions == project.subtitles:
            return project
        if project.revision != expected_revision:
            raise ValueError(
                f"project revision changed to {project.revision}. Use the latest brief"
            )
        return project.model_copy(
            update={
                "revision": project.revision + 1,
                "subtitles": captions,
                "visuals": None,
            }
        )

    def confirm_visuals(self, project: Project, plan: VisualPlan, plan_directory: Path) -> Project:
        require_audio(project, plan.audio_sha256)
        if not project.subtitles:
            raise ValueError("finalize the subtitles before confirming the base layer")
        visuals = []
        previous_end = 0
        for shot in plan.shots:
            if shot.timeline.start_ms < previous_end or shot.timeline.end_ms > project.duration_ms:
                raise ValueError("base-layer shots must be in order, disjoint and inside the audio")
            visuals.append(self._visual(shot, plan_directory))
            previous_end = shot.timeline.end_ms
        if visuals == project.visuals:
            return project
        return self._update(project, "confirm_visuals", visuals=visuals)

    def _visual(self, shot: VisualInput, directory: Path) -> Visual:
        timed = shot.kind in {"presenter", "screen", "video"}
        needs_file = timed or shot.kind == "image"
        if needs_file != bool(shot.file) or timed != (shot.source is not None):
            raise ValueError(f"incorrect file or source range for {shot.kind}")
        if (shot.kind == "background") != (shot.color is not None):
            raise ValueError("provide a hex color only for a fixed background")
        asset = None
        if shot.file:
            asset = import_asset(self.root, directory / shot.file, "video" if timed else "image")
        if shot.source:
            if asset is None or asset.duration_ms is None or shot.source.end_ms > asset.duration_ms:
                raise ValueError("base-layer source range exceeds the source video")
            if (
                shot.source.end_ms - shot.source.start_ms
                != shot.timeline.end_ms - shot.timeline.start_ms
            ):
                raise ValueError("source and timeline ranges must have equal duration")
        return Visual(
            timeline=shot.timeline,
            kind=shot.kind,
            asset=asset,
            source=shot.source,
            color=shot.color,
            locked=shot.locked,
        )


def require_audio(project: Project, digest: str) -> None:
    if digest != project.audio.sha256:
        raise ValueError(
            "plan belongs to another audio version. Reload and align the current audio"
        )


def subtitle_payload_hash(
    project_id: str, audio_sha256: str, expected_revision: int, srt_text: str
) -> str:
    return hashlib.sha256(
        json.dumps([project_id, audio_sha256, expected_revision, srt_text]).encode()
    ).hexdigest()
