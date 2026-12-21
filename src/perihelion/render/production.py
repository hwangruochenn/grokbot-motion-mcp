"""V4 preview adapters. The scheduler supplies grants independently of agent data."""

import hashlib
import re
import subprocess
from copy import deepcopy
from pathlib import Path

from ..runtime import assembly as media
from ..runtime.planning import ComponentRequest
from . import OPS, Plan, require
from .__main__ import run


def digest(data):
    return hashlib.sha256(media.encode(data)).hexdigest()


def capabilities():
    impl = media.sha(Path(__file__).with_name("__init__.py"))
    examples = {
        "stagger_slide": {"direction": "right", "stagger_ms": 200},
        "bounce": {"amplitude_ratio": 0.06},
        "focus": {"scale": 1.25, "others": "dim"},
        "overview": {},
    }
    components = []
    for op, model in OPS.items():
        components.append(
            {
                "op": op,
                "version": "1.0.0",
                "implementation_sha256": impl,
                "params_schema": model.model_json_schema(),
                "target_kinds": ["text"],
                "min_targets": 1,
                "max_targets": 1 if op == "focus" else 5,
                "reads": ["visible", "position"],
                "writes": ["position", "opacity", "visible", "scale"],
                "min_frames": 1,
                "asset_kinds": [],
                "style_families": ["jade-01"],
                "entry_requirements": ["hidden" if op == "stagger_slide" else "landed"],
                "exit_effects": [
                    {
                        "stagger_slide": "visible",
                        "bounce": "rest",
                        "focus": "focused",
                        "overview": "equal scale",
                    }[op]
                ],
                "example": {
                    "action_id": "a",
                    "op": op,
                    "version": "1.0.0",
                    "targets": ["e1"],
                    "start_ms": 0,
                    "end_ms": 500,
                    "params": examples[op],
                },
            }
        )
    return {
        "schema_version": "capabilities.v1",
        "registry_version": digest(components),
        "components": components,
    }


def bind(source):
    p = deepcopy(source)
    if p["schema_version"] == "motion.v2":
        require(p.pop("registry_version") == capabilities()["registry_version"], "STALE_REGISTRY")
        require(not p.pop("assets"), "MISSING_ASSET")
        require(p.pop("style_sha256") is None, "UNSUPPORTED_STYLE")
        require(p["entry_state"].pop("snapshot_sha256") is None, "SNAPSHOT_REQUIRED")
        ids = p.pop("request_ids")
        require(isinstance(ids, list) and all(isinstance(i, str) for i in ids), "INVALID_REQUEST")
        for k, entity in p["entities"].items():
            require(set(entity) == {"kind", "text"} and entity["kind"] == "text", "UNSUPPORTED_OP")
            p["entities"][k] = entity["text"]
        for a in p["actions"]:
            require(
                a.pop("version") == "1.0.0" and a["op"] in OPS and len(a["targets"]) <= 5,
                "UNSUPPORTED_OP",
            )
        p["schema_version"] = "motion.v1"
    return Plan.model_validate(p)


def allocate(root, grant, attempt):
    require(
        attempt == grant["attempt_id"]
        and re.fullmatch("[A-Za-z0-9_-]{1,96}", attempt)
        and not re.fullmatch("(?i:con|nul|aux|prn|com[0-9]|lpt[0-9])", attempt),
        "FORBIDDEN",
    )
    folder = root.resolve(strict=True) / attempt
    folder.mkdir()
    return folder


def blocked(code, version=None):
    return {
        "status": "blocked",
        "blocked_reason": code,
        "code": code,
        "message": code,
        "retryable": code in {"MISSING_ASSET", "MEDIA_ERROR"},
        "current_version": version,
    }


def error_code(exc):
    if isinstance(exc, FileExistsError):
        return "LOCKED"
    if str(exc).startswith("缺少素材"):
        return "MISSING_ASSET"
    if str(exc).startswith("素材发生变化"):
        return "STALE_INPUT"
    if isinstance(exc, (OSError, subprocess.SubprocessError)):
        return "MEDIA_ERROR"
    return str(exc) if re.fullmatch("[A-Z_]+", str(exc)) else "INVALID_INPUT"


def inspect_video(path, count):
    raw = media.run(
        "ffmpeg",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-vf",
        "scale=64:36",
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "-",
    )
    size = 64 * 36
    require(len(raw) == count * size, "DECODE_ERROR")
    frames = [raw[i : i + size] for i in range(0, len(raw), size)]
    require(all(max(f) > 12 for f in frames), "BLACK_FRAME")
    return {"decoded_frames": count, "black_frames": 0, "distinct_frames": len(set(frames))}


def produce(root, task, grant):
    """root is the trusted assigned group directory. No caller-supplied paths."""
    result = {
        "schema": "production_result.v1",
        **{k: task.get(k) for k in ("group_id", "attempt_id", "input_sha256", "plan_revision_id")},
    }
    source = task.get("motion", {})
    receipt = {
        "schema_version": "render_result.v1",
        "run_id": task.get("run_id"),
        "attempt_id": task.get("attempt_id"),
        "mode": "preview",
        "artifacts": {},
        "status": "blocked",
        "actual_exit_state": None,
        "snapshot_sha256": None,
        "diagnostics": [],
    }
    result["render_result"] = receipt
    try:
        require(task["schema"] == "production_task.v1" and "output_dir" not in task, "FORBIDDEN")
        for k in ("group_id", "plan_revision_id", "attempt_id", "input_sha256", "run_id"):
            require(task[k] == grant[k], "STALE_INPUT")
        inputs = {
            k: v for k, v in task.items() if k not in ("run_id", "attempt_id", "input_sha256")
        }
        require(digest(inputs) == grant["input_sha256"], "STALE_INPUT")
        for k in ("group_id", "project_id", "revision"):
            require(source[k] == grant[k], "STALE_INPUT")
            receipt[k] = source[k]
        if task.get("component_request"):
            req = ComponentRequest.model_validate(task["component_request"])
            require(
                all(getattr(req, k) == source[k] for k in ("project_id", "group_id", "revision")),
                "STALE_INPUT",
            )
            require(not req.missing_assets, "MISSING_ASSET")
            require(req.request_id in source.get("request_ids", []), "INVALID_REQUEST")
        require(not task.get("assets") and source["base_kind"] == "background", "MISSING_ASSET")
        plan = bind(source)
        params = task["render"]
        require(params == {"width": 960, "height": 540, "fps": 30}, "INVALID_RENDER")
        folder = allocate(root, grant, task["attempt_id"])
        (folder / "source.json").write_bytes(media.encode(inputs))
        path = folder / "motion.json"
        path.write_bytes(media.encode(plan.model_dump()))
        out = folder / "media"
        m = run(path, out, size=(960, 540), fps=30, background=True)
        checks = inspect_video(out / "preview.mp4", m["frames"])
        if plan.actions:
            require(checks["distinct_frames"] > 1, "STATIC_VIDEO")
        objects = m["exit_objects"]
        focus = next((k for k, v in objects.items() if v["emphasis"] > 0.5), None)
        state = {"visible": list(objects), "focus": focus}
        require(state == plan.exit_state.model_dump(), "EXIT_MISMATCH")
        snap = dict(**state, objects=objects, canvas=m["size"])
        (out / "snapshot.json").write_bytes(media.encode(snap))
        frames = ["media/" + v["file"] for v in m["keyframes"].values()]
        receipt.update(
            status="ok",
            actual_exit_state=state,
            snapshot_sha256=digest(snap),
            artifacts={
                "video": "media/preview.mp4",
                "manifest": "media/manifest.json",
                "keyframes": frames,
                "snapshot": "media/snapshot.json",
            },
        )
        prefix = folder.name + "/"
        hashes = {
            prefix + n: media.sha(folder / n)
            for n in [
                "source.json",
                "motion.json",
                "media/preview.mp4",
                "media/manifest.json",
                "media/snapshot.json",
                *frames,
            ]
        }
        result.update(
            status="awaiting_review",
            source_artifact_id=prefix + "source.json",
            preview_artifact_id=prefix + "media/preview.mp4",
            checks=checks,
            keyframes=[prefix + n for n in frames],
            hashes=hashes,
            cache_key=digest(
                [
                    inputs,
                    m["renderer_hash"],
                    media.sha(Path(m["font"])),
                    media.sha(Path(__file__).with_name("__main__.py")),
                ]
            ),
        )
        (folder / "result.json").write_bytes(media.encode(result))
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        code = error_code(exc)
        result.update(blocked(code, grant.get("version")))
        route = {"MISSING_ASSET": "asset", "UNSUPPORTED_OP": "component"}.get(code, "planner")
        receipt["diagnostics"].append(
            {
                "code": code,
                "action_id": None,
                "asset_id": None,
                "actual": None,
                "expected": "verified group",
                "local_fix": True,
                "hint": "Check source and grant",
                "route": route,
            }
        )
    return result


def compose_cut(root, request, grant, agent):
    """One trusted agent per cut. This adapter never exports."""
    cut = {"schema": "cut.v1"}
    try:
        m = media.Request.model_validate(request, strict=True)
        data = m.model_dump()
        require(
            grant["manifest_sha256"] == digest(data)
            and grant["manifest_revision"] == m.manifest_revision,
            "STALE_INPUT",
        )
        refs = media.files(root, m)
        require(len({s.segment_id for s in m.segments}) == len(m.segments), "INVALID_INPUT")
        end = m.segments[-1].end_ms
        if m.subtitle_mode == "soft_srt":
            cues = re.findall(
                r"(?m)^(\d\d:\d\d:\d\d,\d{3}) --> (\d\d:\d\d:\d\d,\d{3})\s*$",
                refs[m.subtitles.artifact_id].read_text(encoding="utf-8-sig"),
            )

            def ms(t):
                h, n, s, f = map(int, re.split("[:,]", t))
                require(n < 60 and s < 60, "INVALID_SUBTITLE")
                return ((h * 60 + n) * 60 + s) * 1000 + f

            require(cues and all(ms(a) < ms(b) <= end for a, b in cues), "INVALID_SUBTITLE")
        folder = allocate(root, grant, m.assembly_id)
        (folder / "request.json").write_bytes(media.encode(data))
        result = media.compose(root.resolve(), m, folder, agent, preview=True)
        (folder / "assembly.json").write_bytes(media.encode(result))
        require(result["status"] == "preview_ready", "ASSEMBLY_FAILED")
        path = folder / "preview.mp4"
        checks = result["checks"]
        checks.update(inspect_video(path, checks["frames"]))
        if m.subtitle_mode == "soft_srt":
            require(
                any(s["codec_name"] == "mov_text" for s in media.probe(path)), "INVALID_SUBTITLE"
            )
        cut.update(
            status="awaiting_cut",
            revision_id=grant["revision_id"],
            manifest_revision=m.manifest_revision,
            group_versions=[
                {"group_id": s.segment_id, "revision_id": s.revision_id} for s in m.segments
            ],
            audio=data["audio"],
            subtitles=data["subtitles"],
            duration_ms=checks["duration_ms"],
            preview_artifact_id=result["artifact_id"],
            sha256=result["sha256"],
            checks=checks,
            export=None,
            command_artifact_id=folder.name + "/assembly.json",
        )
        (folder / "cut.json").write_bytes(media.encode(cut))
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as exc:
        cut.update(blocked(error_code(exc), grant.get("version")))
    return cut


class Workspace:
    """Host-owned project root. Only pass tasks returned by Workflow.dispatch."""

    def __init__(self, root):
        self.root = root.resolve(strict=True)

    def evidence_path(self, wire):
        # Preserve all 256 bits in a case-insensitive filesystem.
        import base64
        key = digest(wire)
        short = self.root / (base64.b32encode(bytes.fromhex(key)).decode().rstrip("=") + ".ev")
        legacy = self.root / (key + ".evidence.json")
        return short if short.exists() or short.is_symlink() or not legacy.exists() else legacy

    def _record(self, wire, hashes):
        index = self.evidence_path(wire)
        with index.open("xb") as f:
            f.write(media.encode(hashes))
        if wire.get("schema") == "production_result.v1" and wire.get("status") == "completed":
            folder = self.root / wire["attempt_id"]
            if folder.is_dir() and folder.resolve().parent == self.root:
                tmp = folder / "studio-receipt.json.tmp"
                tmp.write_bytes(media.encode(wire))
                tmp.replace(folder / "studio-receipt.json")
        return wire

    def verify(self, wire):
        import json

        try:
            index = self.evidence_path(wire)
            if index.is_symlink():
                return False
            refs = json.loads(index.read_bytes())
            return bool(refs) and all(
                (self.root / n).resolve().is_relative_to(self.root)
                and media.sha(self.root / n) == h
                for n, h in refs.items()
            )
        except (OSError, ValueError):
            return False

    def render(self, task, motion, *, project_id, run_id, component_request=None):
        from ..runtime.contracts import ProductionResult, ProductionTask

        t = ProductionTask.model_validate(task).wire()
        base = {
            "schema": "production_result.v1",
            "attempt_id": t["attempt_id"],
            "input_digest": t["input_digest"],
        }

        def stop(reason):
            return ProductionResult(**base, status="blocked", reason=reason).wire()

        args = {
            k: v
            for k, v in t.items()
            if k not in ("schema", "attempt_id", "input_digest", "output_dir")
        }
        if digest(args) != t["input_digest"] or t["output_dir"] != t["attempt_id"]:
            return stop("STALE_INPUT")
        shots = t["inputs"].get("shots", [])
        if (
            not shots
            or motion.get("start_ms") != shots[0].get("start_ms")
            or motion.get("end_ms") != shots[-1].get("end_ms")
        ):
            return stop("INVALID_TIMING")
        inputs = {
            "schema": t["schema"],
            "group_id": t["group_id"],
            "plan_revision_id": t["plan_revision_id"],
            "dispatch": args,
            "motion": motion,
            "assets": t["asset_ids"],
            "component_request": component_request,
            "render": t["render_params"] or {"width": 960, "height": 540, "fps": 30},
        }
        inputs.update(run_id=run_id, attempt_id=t["attempt_id"], input_sha256=digest(inputs))
        grant = {
            k: inputs[k]
            for k in ("run_id", "attempt_id", "input_sha256", "group_id", "plan_revision_id")
        }
        grant.update(project_id=project_id, revision=motion.get("revision"))
        r = produce(self.root, inputs, grant)
        if r["status"] != "awaiting_review":
            return stop(r["code"])
        refs = r["hashes"]
        wire = ProductionResult(
            **base,
            status="completed",
            source_artifact_id=refs[r["source_artifact_id"]],
            preview_artifact_id=refs[r["preview_artifact_id"]],
            keyframes=[refs[n] for n in r["keyframes"]],
            checks={"decoded": True, "no_black_frames": True, "exit_matches": True},
        ).wire()
        return self._record(wire, refs)

    def cut(self, request, grant, agent):
        from ..runtime.contracts import Cut

        r = compose_cut(self.root, request, grant, agent)
        if r["status"] != "awaiting_cut":
            return r
        wire = Cut(
            schema="cut.v1",
            revision_id=r["revision_id"],
            manifest_revision=str(r["manifest_revision"]),
            group_versions=[g["revision_id"] for g in r["group_versions"]],
            audio_id=r["audio"]["sha256"] if r["audio"] else None,
            subtitle_id=r["subtitles"]["sha256"],
            duration_ms=r["duration_ms"],
            preview_artifact_id=r["sha256"],
            export_digest=r["sha256"],
            checks={"decoded": True, "av_sync": True, "subtitle_mode": True},
        ).wire()
        refs = {r["preview_artifact_id"]: r["sha256"]}
        refs.update(
            {
                n: media.sha(p)
                for n, p in media.files(self.root, media.Request.model_validate(request)).items()
            }
        )
        return self._record(wire, refs)
