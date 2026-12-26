import json
from pathlib import Path

import numpy as np
from PIL import Image

from perihelion.render.production import capabilities, compose_cut, digest, produce
from perihelion.runtime import assembly as media
from perihelion.runtime.assembly_agent import FakeDirector


def five(attempt="g1", amplitude=0.06):
    p = json.loads((Path(__file__).parents[1] / "docs/m6_example.json").read_bytes())
    ids = list("abcde")

    def action(op, targets, start, end, **params):
        return {
            "action_id": str(start),
            "op": op,
            "version": "1.0.0",
            "targets": targets,
            "start_ms": start,
            "end_ms": end,
            "params": params,
        }

    p.update(
        schema_version="motion.v2",
        registry_version=capabilities()["registry_version"],
        request_ids=[],
        style_sha256=None,
        assets=[],
        start_ms=0,
        end_ms=6000,
        entities={
            k: {"kind": "text", "text": v}
            for k, v in zip(ids, ["感知", "规划", "长期记忆", "工具调用", "自我反思"])
        },
        exit_state={"visible": ids, "focus": "d"},
        actions=[
            action("stagger_slide", ids, 500, 2200, direction="right", stagger_ms=300),
            action("bounce", ids, 2200, 2500, amplitude_ratio=amplitude),
            action("focus", ["c"], 3000, 3500, scale=1.25, others="dim"),
            action("overview", ids, 4000, 4500),
            action("focus", ["d"], 4800, 5300, scale=1.25, others="dim"),
        ],
    )
    p["entry_state"]["snapshot_sha256"] = None
    t = {
        "schema": "production_task.v1",
        "motion": p,
        "group_id": "memory",
        "plan_revision_id": "p1",
        "preferences": {},
        "neighbors": {},
        "assets": [],
        "render": {"width": 960, "height": 540, "fps": 30},
    }
    t.update(input_sha256=digest(t), attempt_id=attempt, run_id="r")
    return t, {
        k: t[k] for k in ("run_id", "group_id", "attempt_id", "input_sha256", "plan_revision_id")
    } | {"project_id": "demo", "revision": 1}


def test_grants(tmp_path):
    assert produce(tmp_path, *five("../bad"))["code"] == "FORBIDDEN"
    task, g = five()
    task["preferences"]["speed"] = 2
    assert produce(tmp_path, task, g)["code"] == "STALE_INPUT"
    assert not list(tmp_path.iterdir())


def test_production(tmp_path):
    r = produce(tmp_path, *five())
    assert r["status"] == "awaiting_review", r
    assert r["checks"]["decoded_frames"] == 180
    assert r["checks"]["black_frames"] == 0

    def pixels(i):
        return np.asarray(Image.open(tmp_path / f"g1/media/frame-{i}.png"), dtype=float)

    overview = pixels(90)
    for i, k in [(105, 2), (159, 3)]:
        delta = np.abs(pixels(i) - overview)
        # Bright card area grows only in the focused column.
        cols = np.array_split(pixels(i)[:, 77:882], 5, axis=1)
        assert delta.mean() > 1
        assert np.argmax([(x > 145).sum() for x in cols]) == k
    assert np.abs(pixels(135) - overview).mean() < 2
    assert produce(tmp_path, *five())["code"] == "LOCKED"
    redo = produce(tmp_path, *five("g2", 0.03))
    assert redo["status"] == "awaiting_review", redo
    assert redo["cache_key"] != r["cache_key"]
    assert redo["render_result"]["snapshot_sha256"] == r["render_result"]["snapshot_sha256"]
    assert all(media.sha(tmp_path / n) == h for n, h in r["hashes"].items())


def test_cut(tmp_path):
    def ref(n):
        return {"artifact_id": n, "sha256": media.sha(tmp_path / n)}

    media.run(
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=blue:s=320x180:r=30:d=1",
        str(tmp_path / "clip.mp4"),
    )
    media.run(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(tmp_path / "voice.wav")
    )
    (tmp_path / "sub.srt").write_text("1\n00:00:00,500 --> 00:00:01,500\nhello\n", encoding="utf8")
    m = media.Request(
        project_id="demo",
        workflow_run_id="r",
        manifest_revision=1,
        assembly_id="cut1",
        audio=ref("voice.wav"),
        silent=False,
        subtitles=ref("sub.srt"),
        subtitle_mode="soft_srt",
        style={},
        segments=[
            dict(
                **ref("clip.mp4"),
                segment_id=str(i),
                revision_id=f"v{i}",
                start_ms=i * 1000,
                end_ms=(i + 1) * 1000,
                source_out_ms=1000,
                approved=True,
                locked=True,
                captions_baked=False,
                actions=[],
                source_actions=[],
            )
            for i in range(2)
        ],
    )
    g = {
        "manifest_sha256": digest(m.model_dump()),
        "manifest_revision": 1,
        "attempt_id": "cut1",
        "revision_id": "c1",
    }

    def cut():
        return compose_cut(tmp_path, m.model_dump(), g, FakeDirector())

    r = cut()
    assert r["status"] == "awaiting_cut", r
    assert r["checks"]["size"] == [1920, 1080]
    assert abs(r["checks"]["av_error_ms"]) <= 50
    assert r["duration_ms"] == 2000 and r["export"] is None
    subs = media.run(
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(tmp_path / r["preview_artifact_id"]),
        "-map",
        "0:s",
        "-f",
        "srt",
        "-",
    )
    assert b"00:00:00,500 --> 00:00:01,500" in subs
    (tmp_path / "voice.wav").unlink()
    assert cut()["code"] == "MISSING_ASSET"


def test_dispatch(tmp_path):
    from perihelion.render.production import Workspace
    from perihelion.runtime.contracts import ProductionResult, ProductionTask

    w = Workspace(tmp_path)
    t, _ = five()
    args = {
        "group_id": "memory",
        "plan_revision_id": "plan",
        "adjacent_state": {},
        "preferences": [],
        "asset_ids": [],
        "render_params": {},
        "inputs": {"shots": [{"start_ms": 0, "end_ms": 6000}]},
    }
    task = ProductionTask(
        schema="production_task.v1",
        attempt_id="job",
        output_dir="job",
        input_digest=digest(args),
        **args,
    )
    r = w.render(task, t["motion"], project_id="demo", run_id="r")
    assert ProductionResult.model_validate(r).status == "completed", r
    assert w.verify(r)
    from perihelion.runtime.contracts import Cut

    media.run(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=6", str(tmp_path / "voice.wav")
    )
    (tmp_path / "sub.srt").write_text(
        "1\n00:00:03,000 --> 00:00:04,000\nmemory\n\n2\n00:00:04,800 --> 00:00:06,000\ntools\n",
        encoding="utf8",
    )

    def ref(n):
        return {"artifact_id": n, "sha256": media.sha(tmp_path / n)}

    m = media.Request(
        project_id="demo",
        workflow_run_id="r",
        manifest_revision=2,
        assembly_id="mix",
        audio=ref("voice.wav"),
        silent=False,
        subtitles=ref("sub.srt"),
        subtitle_mode="soft_srt",
        style={},
        segments=[
            dict(
                **ref("job/media/preview.mp4"),
                segment_id="memory",
                revision_id="job",
                start_ms=0,
                end_ms=6000,
                source_out_ms=6000,
                approved=True,
                locked=True,
                captions_baked=False,
                actions=[],
                source_actions=[],
            )
        ],
    )
    grant = {
        "manifest_sha256": digest(m.model_dump()),
        "manifest_revision": 2,
        "attempt_id": "mix",
        "revision_id": "c2",
    }
    cut = w.cut(m.model_dump(), grant, FakeDirector())
    assert Cut.model_validate(cut).group_versions == ["job"]
    assert cut["duration_ms"] == 6000 and w.verify(cut)
    info = json.loads((tmp_path / "mix/cut.json").read_bytes())
    assert info["checks"]["decoded_frames"] == 180 and abs(info["checks"]["av_error_ms"]) <= 50
    assert b"00:00:04,800" in media.run(
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(tmp_path / "mix/preview.mp4"),
        "-map",
        "0:s",
        "-f",
        "srt",
        "-",
    )
    (tmp_path / "job/media/preview.mp4").write_bytes(b"changed")
    assert not w.verify(r) and not w.verify(cut)
