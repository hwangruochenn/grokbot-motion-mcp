"""Optional M5 approval adapter and isolated M6 v1 compatibility probe."""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import mkdtemp

from .ports import count, frames, reply, verify_video
from .store import confined, digest, uid


class M5Approval:
    """Host binds an explicitly reviewed variant to its exact preview and immutable plan."""

    def __init__(self, store, resolve_review):
        self.store = store
        self.resolve_review = resolve_review

    def apply(self, change):
        data = change.input
        if data["op"] != "approve":
            return reply(change, "blocked", code="UNAVAILABLE")
        from perihelion.motion.__main__ import approve

        p = data["payload"]
        folder, choice = self.resolve_review(change.run_id, p["artifact_id"], p["plan_sha256"])
        if type(choice) is not int or choice not in (1, 2, 3):
            raise ValueError("invalid variant")
        source = confined(folder, f"{choice}.json")
        confined(folder, "context.json")
        if json.loads(source.read_bytes())["plan"] != data["plan"]:
            return reply(change, "blocked", code="APPROVAL_REQUIRED")
        dest = self.store.root / ("approval-" + digest(change.idempotency_key.encode()) + ".json")
        if not dest.exists():
            approve(Path(folder), choice, dest)
        return reply(change, output={"plan": json.loads(dest.read_bytes())})


def probe(raw, folder, size, timeout):
    """Only for approved self-contained v1 plans. Never issues a synthetic receipt."""
    plan = json.loads(raw)
    if plan["schema_version"] != "motion.v1" or plan["status"] != "approved" or plan["issues"]:
        raise ValueError("requires a self-contained approved motion.v1")
    folder.mkdir(parents=True, exist_ok=False)
    source = folder / "source.json"
    source.write_bytes(raw)
    out = folder / "render"
    with (folder / "process.log").open("xb") as log:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "perihelion.render",
                "--plan",
                str(source),
                "--output",
                str(out),
                "--size",
                str(size["width"]),
                str(size["height"]),
                "--fps",
                str(size["fps"]),
            ],
            check=False,
            stdout=log,
            stderr=log,
            timeout=timeout,
        )
    if result.returncode:
        raise ValueError("legacy render failed")
    manifest = json.loads(confined(out, "manifest.json").read_bytes())
    if manifest.get("status") != "preview_ready" or manifest.get("sha256") != digest(raw):
        raise ValueError("invalid legacy manifest")
    verify_video(confined(out, "preview.mp4"), size, plan)
    report = {
        "status": "blocked",
        "missing": ["render_result.v1", "snapshot_sha256", "actual_exit_state"],
        "frames": count(plan, size["fps"]),
        "media_verified": True,
        "sha256": digest(raw),
    }
    (folder / "compatibility.json").write_text(json.dumps(report), encoding="utf8")
    return report


class LegacyRenderer:
    def __init__(self, store):
        self.store = store

    def render(self, job):
        if job.input["mode"] != "preview":
            return reply(job, "blocked", code="LEGACY_MODE_UNSUPPORTED")
        with self.store.tx(False) as c:
            state = self.store.load(c, job.run_id).state
            ref, raw = self.store.read(c, state, job.input["plan_ref"]["artifact_id"], job.revision)
        if ref.model_dump() != job.input["plan_ref"] or state.execution != "live":
            return reply(job, "blocked", code="SOURCE_UNVERIFIED")
        try:
            probe(raw, self.store.root / "live" / job.attempt_id, job.input, job.timeout_ms / 1000)
        except (OSError, ValueError, subprocess.SubprocessError):
            return reply(job, "failed", code="LEGACY_FAILED")
        return reply(job, "blocked", code="LEGACY_RECEIPT_MISSING")


if __name__ == "__main__":
    raw = (Path(__file__).resolve().parents[3] / "docs" / "m6_example.json").read_bytes()
    folder = Path(mkdtemp(prefix="m7-v1-")) / uid()
    print(folder, flush=True)
    report = probe(raw, folder, {"width": 960, "height": 540, "fps": 30}, 120)
    plan = json.loads(raw)
    a3 = next(a for a in plan["actions"] if a["action_id"] == "a3")
    report["planned_focus_frame"] = frames(plan["start_ms"] + a3["start_ms"], 30) - frames(
        plan["start_ms"], 30
    )
    print(json.dumps(report))
