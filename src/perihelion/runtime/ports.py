"""Adapters receive the ToolCall envelope. Mock video uses a synthetic test pattern."""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Literal, Protocol

from .models import ID, SHA, Candidate, Model, Nat, ToolCall, ToolResult
from .store import confined, digest, dump


class Planner(Protocol):
    def apply(self, change: ToolCall) -> ToolResult: ...


class Renderer(Protocol):
    def render(self, job: ToolCall) -> ToolResult: ...


class Asset(Protocol):
    def search(self, query: ToolCall) -> ToolResult: ...


class Component(Protocol):
    def request(self, request: ToolCall) -> ToolResult: ...


class Events(Protocol):
    def append(self, event: dict) -> dict: ...


class Memory(Protocol):
    def retrieve(self, query: dict) -> dict: ...


@dataclass(frozen=True)
class Ports:
    planner: Planner | None = None
    renderer: Renderer | None = None
    asset: Asset | None = None
    component: Component | None = None
    memory: Memory | None = None
    # Trusted live integration verifies source, locks and returns frozen draw inputs.
    dependencies: Callable | None = None
    approval_verified: Callable | None = None
    validate_plan: Callable | None = None


def frames(ms, fps):
    return (ms * fps + 500) // 1000


def count(plan, fps):
    return frames(plan["end_ms"], fps) - frames(plan["start_ms"], fps)


class Diagnostic(Model):
    code: ID
    action_id: ID | None
    asset_id: ID | None
    actual: object
    expected: object
    local_fix: bool
    hint: str
    route: ID


class Receipt(Model):
    schema_version: Literal["render_result.v1"]
    run_id: ID
    attempt_id: ID
    project_id: ID
    group_id: ID
    revision: Nat
    mode: Literal["preflight", "preview", "export"]
    status: Literal["ok", "blocked", "failed"]
    artifacts: dict
    actual_exit_state: dict | None
    snapshot_sha256: SHA | None
    diagnostics: list[Diagnostic]


def verify_render(call, plan, raw, root):
    job = call.input
    r = Receipt.model_validate(raw)
    if (r.run_id, r.attempt_id, r.project_id, r.group_id, r.revision, r.mode) != (
        call.run_id,
        call.attempt_id,
        plan["project_id"],
        plan["group_id"],
        call.revision,
        job["mode"],
    ):
        raise ValueError("receipt mismatch")
    if r.status != "ok":
        return r, {}
    if r.diagnostics:
        raise ValueError("unresolved diagnostic")
    folder = Path(root) / job["output_dir"]
    if not folder.resolve().is_relative_to(Path(root).resolve()):
        raise ValueError("outside output")

    def read(key):
        return confined(folder, r.artifacts[key]).read_bytes()

    files = {"manifest": read("manifest")}
    manifest = json.loads(files["manifest"])
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("invalid manifest")
    if manifest.get("sha256") != job["plan_ref"]["sha256"]:
        raise ValueError("manifest plan mismatch")
    if "size" in manifest and manifest["size"] != [job["width"], job["height"]]:
        raise ValueError("manifest dimensions mismatch")
    if manifest.get("fps", job["fps"]) != job["fps"]:
        raise ValueError("manifest fps mismatch")
    if "frames" in manifest and manifest["frames"] != count(plan, job["fps"]):
        raise ValueError("manifest frame count mismatch")
    if r.mode == "preflight":
        return r, files
    files["snapshot"] = read("snapshot")
    keys = r.artifacts["keyframes"]
    if (
        not isinstance(keys, list)
        or not keys
        or any(not confined(folder, k).stat().st_size for k in keys)
    ):
        raise ValueError("invalid keyframes")
    from PIL import Image

    for key in keys:
        with Image.open(confined(folder, key)) as image:
            image.verify()
    if (
        not files["snapshot"]
        or digest(files["snapshot"]) != r.snapshot_sha256
        or r.actual_exit_state != plan["exit_state"]
    ):
        raise ValueError("exit mismatch")
    video = confined(folder, r.artifacts["video"])
    verify_video(video, job, plan)
    files[r.mode] = video.read_bytes()
    return r, files


def verify_video(video, job, plan):
    stream = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=width,height,avg_frame_rate,nb_read_frames,duration",
                "-of",
                "json",
                str(video),
            ],
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    )["streams"][0]
    fps = job["fps"]
    n = count(plan, fps)
    if (
        n <= 0
        or int(stream["nb_read_frames"]) != n
        or Fraction(stream["avg_frame_rate"]) != fps
        or abs(Fraction(stream["duration"]) - Fraction(n, fps)) > Fraction(1, fps)
        or any(stream[k] != job[k] for k in ("width", "height"))
    ):
        raise ValueError("invalid media")


def reply(call, status="ok", output=None, code=None, retryable=False):
    return ToolResult(
        schema_version="tool_result.v1",
        run_id=call.run_id,
        step_id=call.step_id,
        attempt_id=call.attempt_id,
        status=status,
        output=output or {},
        error={"code": code, "message": code, "retryable": retryable} if code else None,
        usage={"elapsed_ms": 0, "tokens": None, "cost_usd": None},
    )


class Simulation:
    """Offline fixtures only. Does not produce a usable motion video."""

    def __init__(self, store, missing=True):
        self.store = store
        self.missing = missing

    def ports(self):
        return Ports(planner=self, renderer=self, asset=self)

    def search(self, query):
        item = Candidate(
            asset_id="sample", sha256=digest(b"sample"), candidate_set_id=query.step_id
        )
        return reply(query, output={"candidates": [item.model_dump()]})

    def apply(self, change):
        payload = change.input
        plan = payload["plan"].copy()
        if payload["op"] == "edit":
            p = payload["payload"]
            matches = [
                a
                for a in plan["actions"]
                if a["op"] == "bounce"
                and (not p["action_ids"] or a["action_id"] in p["action_ids"])
            ]
            if p["instruction"] != "回弹减半" or len(matches) != 1:
                return reply(change, "blocked", code="AMBIGUOUS_EDIT")
            matches[0]["params"]["amplitude_ratio"] *= 0.5
        elif payload["op"] == "restore":
            s = self.store.get(change.run_id).state
            rev = payload["payload"]["revision"]
            with self.store.tx(False) as c:
                row = c.execute(
                    "SELECT data FROM checkpoints WHERE run=? AND json_extract(data,'$.state.revision')=? ORDER BY version DESC LIMIT 1",
                    (s.run_id, rev),
                ).fetchone()
                if not row:
                    return reply(change, "blocked", code="UNKNOWN_REVISION")
                aid = json.loads(row[0])["state"]["plan_ref"]["artifact_id"]
                artifact = c.execute("SELECT path,sha FROM artifacts WHERE id=?", (aid,)).fetchone()
                data = confined(self.store.root, artifact["path"]).read_bytes()
                if digest(data) != artifact["sha"]:
                    return reply(change, "blocked", code="STALE_PLAN")
                plan = json.loads(data)
        elif payload["op"] != "confirm_asset":
            return reply(change, "blocked", code="NO_MOCK_EDIT")
        # Only the simulated M5 owns revision allocation.
        plan.update(revision=change.revision + 1, status="proposed")
        return reply(change, output={"plan": plan})

    def render(self, job):
        s = self.store.get(job.run_id).state
        with self.store.tx(False) as c:
            plan = json.loads(self.store.read(c, s, job.input["plan_ref"]["artifact_id"])[1])
            confirmed = c.execute("SELECT 1 FROM confirmations WHERE run=?", (s.run_id,)).fetchone()
        p = job.input
        mode = p["mode"]
        result = {
            "schema_version": "render_result.v1",
            "run_id": job.run_id,
            "attempt_id": job.attempt_id,
            "project_id": s.project_id,
            "group_id": s.group_id,
            "revision": job.revision,
            "mode": mode,
            "status": "ok",
            "artifacts": {},
            "actual_exit_state": None,
            "snapshot_sha256": None,
            "diagnostics": [],
        }
        if self.missing and not confirmed and mode == "preview":
            result.update(
                status="blocked",
                diagnostics=[
                    {
                        "code": "MISSING_ASSET",
                        "action_id": None,
                        "asset_id": "background",
                        "actual": None,
                        "expected": "confirmed",
                        "local_fix": True,
                        "hint": "confirm",
                        "route": "asset",
                    }
                ],
            )
            return reply(job, "blocked", result, "MISSING_ASSET")
        folder = self.store.root / p["output_dir"]
        folder.mkdir(parents=True, exist_ok=False)
        n = count(plan, p["fps"])
        (folder / "manifest.json").write_text(
            dump(
                {
                    "frames": n,
                    "sha256": p["plan_ref"]["sha256"],
                    "backend": "synthetic test pattern",
                    "size": [p["width"], p["height"]],
                    "fps": p["fps"],
                }
            ),
            encoding="utf8",
        )
        result["artifacts"]["manifest"] = "manifest.json"
        if mode != "preflight":
            w, h, fps = p["width"], p["height"], p["fps"]
            if not (2 <= w <= 1920 and 2 <= h <= 1080 and 0 < n <= 1800 and fps <= 120):
                return reply(job, "blocked", code="MOCK_LIMIT")
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"testsrc2=size={w}x{h}:rate={fps}",
                    "-frames:v",
                    str(n),
                    "-preset",
                    "ultrafast",
                    "-threads",
                    "2",
                    "-c:v",
                    "libx264",
                    "test.mp4",
                    "-frames:v",
                    "1",
                    "key.png",
                ],
                cwd=folder,
                check=True,
                timeout=30,
            )
            snapshot = dump(plan["exit_state"]).encode()
            (folder / "snapshot.json").write_bytes(snapshot)
            result["artifacts"].update(
                video="test.mp4", snapshot="snapshot.json", keyframes=["key.png"]
            )
            result.update(actual_exit_state=plan["exit_state"], snapshot_sha256=digest(snapshot))
        return reply(job, output=result)
