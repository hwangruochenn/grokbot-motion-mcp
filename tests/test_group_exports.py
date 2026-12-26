import itertools
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from perihelion.runtime import group_exports as ex
from perihelion.runtime.studio_host import install

normalize_video = ex.normalize_video


def complete(root, state, key, content):
    attempt = uuid4().hex
    folder = root / attempt / "media"
    folder.mkdir(parents=True)
    (folder / "preview.mp4").write_bytes(content)
    state["groups"][key] = {"status": "completed", "result": {
        "attempt_id": attempt, "preview_artifact_id": sha256(content).hexdigest()}}


@pytest.fixture
def project(tmp_path, monkeypatch):
    # Byte-only fixtures exercise the version ledger, independent of encoding.
    monkeypatch.setattr(ex, "normalize_video", lambda source, target: source)
    keys = ["group_02", "group_01"]
    state = {"workflow_id": "job", "state": "awaiting_cut", "groups": {},
             "board": {"groups": [{"group_id": k} for k in reversed(keys)]}}
    for key in keys:
        complete(tmp_path, state, key, key.encode())
    return tmp_path, state


def test_all_then_delta_then_single(project):
    root, state = project
    before = deepcopy(state)
    assert ex.status(root, state)["pending"] == 2
    first = ex.export(root, state, ex.ExportRequest(mode="all"))
    old = Path(first["directory"])
    assert (old / "1.mp4").read_bytes() == b"group_01"
    assert (old / "2.mp4").read_bytes() == b"group_02"
    assert state == before
    assert ex.status(root, state)["pending"] == 0
    complete(root, state, "group_02", b"updated")
    assert ex.status(root, state)["groups"]["group_02"]["status"] == "changed"
    second = ex.export(root, state, ex.ExportRequest(mode="changed"))
    assert [f["filename"] for f in second["files"]] == ["2.mp4"]
    assert (Path(second["directory"]) / "2.mp4").read_bytes() == b"updated"
    assert (old / "2.mp4").read_bytes() == b"group_02"
    assert ex.status(root, state)["pending"] == 0
    third = ex.export(root, state, ex.ExportRequest(mode="single", group_id="group_01"))
    assert [f["filename"] for f in third["files"]] == ["1.mp4"]
    assert ex.status(root, state)["pending"] == 0


def test_not_ready_and_invalid_source(project):
    root, state = project
    state["groups"]["group_01"]["status"] = "running"
    with pytest.raises(ValueError):
        ex.export(root, state, ex.ExportRequest(mode="all"))
    with pytest.raises(ValueError):
        ex.export(root, state, ex.ExportRequest(mode="single", group_id="group_01"))
    result = state["groups"]["group_02"]["result"]
    (root / result["attempt_id"] / "media" / "preview.mp4").write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        ex.export(root, state, ex.ExportRequest(mode="changed"))
    assert ex.status(root, state)["last"] is None
    assert not list((root / "exports").glob("batch-*"))


def test_export_route_guard_and_receipt(project, monkeypatch):
    root, state = project
    app = FastAPI()
    host = install(app, root / "host")
    w = SimpleNamespace(store=SimpleNamespace(root=root), snapshot=lambda: state)

    def authorize(key, request):
        if key != "job":
            raise HTTPException(404)
        return w

    monkeypatch.setattr(host, "_authorized", authorize)
    client = TestClient(app)
    url = "/v4/jobs/job/group-exports"
    assert client.post(url, json={"mode": "all"}).status_code == 403
    headers = {"X-Studio": "creator"}
    assert client.post(url.replace("job/", "other/"), json={"mode": "all"}, headers=headers).status_code == 404
    r = client.post(url, json={"mode": "all"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["status"]["pending"] == 0
    assert client.post(url, json={"mode": "changed"}, headers=headers).status_code == 409


def test_voice_exports_are_aligned_and_independent(project, monkeypatch):
    import array
    import json
    import math
    import shutil
    import wave

    from perihelion.runtime.assembly import probe, run

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    monkeypatch.setattr(ex, "normalize_video", normalize_video)
    root, state = project
    # A different tone in each second makes a wrong audio offset detectable.
    audio = root / "narration.wav"
    with wave.open(str(audio), "wb") as w:
        w.setparams((1, 2, 48000, 0, "NONE", ""))
        w.writeframes(array.array("h", (
            int(12000 * math.sin(2 * math.pi * (440 if n < 48000 else 880) * n / 48000))
            for n in range(96000)
        )).tobytes())
    (root / "brief.json").write_text(json.dumps({"audio": audio.name}), encoding="utf8")
    clip = root / "test.mp4"
    run("ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
        "color=c=blue:s=160x90:r=30:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip))
    for i, key in enumerate(("group_01", "group_02")):
        complete(root, state, key, clip.read_bytes())
        state["groups"][key]["shot_ids"] = [str(i)]
    state["board"]["shots"] = [
        {"shot_id": str(i), "start_ms": i * 1000, "end_ms": (i + 1) * 1000} for i in range(2)]
    silent = ex.export(root, state, ex.ExportRequest(mode="all"))
    assert ex.status_bundle(root, state)["pending"] == 0
    assert ex.status_bundle(root, state)["with_audio"]["pending"] == 2
    voiced = ex.export(root, state, ex.ExportRequest(mode="changed", include_audio=True))
    assert Path(voiced["directory"]).name.startswith("voice-batch-")
    assert Path(silent["directory"]).is_dir()
    assert len(voiced["files"]) == 2
    for i, entry in enumerate(voiced["files"]):
        target = Path(voiced["directory"]) / entry["filename"]
        streams = probe(target)
        assert [s["codec_type"] for s in streams] == ["video", "audio"]
        assert abs(float(streams[1]["duration"]) - 1) < .05
        assert entry["source_sha256"] != entry["sha256"]
        assert entry["start_frame"] == i * 30
        assert entry["end_frame"] == (i + 1) * 30
        # Compare copied compressed video stream, independent of MP4 metadata.
        def video_hash(path):
            return run("ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-c", "copy", "-f", "hash", "-")
        assert (streams[0]["width"], streams[0]["height"]) == (1920, 1080)
        assert video_hash(target) == video_hash(Path(silent["directory"]) / entry["filename"])
        pcm = array.array("h")
        pcm.frombytes(run("ffmpeg", "-v", "error", "-i", str(target), "-map", "0:a:0",
                          "-ac", "1", "-ar", "48000", "-f", "s16le", "-"))
        values = pcm[4800:43200]
        crossings = sum((a < 0) != (b < 0) for a, b in itertools.pairwise(values))
        assert abs(crossings / 1.6 - (440 if i == 0 else 880)) < 10
    assert ex.status_bundle(root, state)["with_audio"]["pending"] == 0
    assert ex.status_bundle(root, state)["pending"] == 0
    # New audio never makes the original silent export stale.
    with audio.open("r+b") as stream:
        stream.seek(-2, 2); stream.write(b"\0\0")
    assert ex.status_bundle(root, state)["with_audio"]["pending"] == 2
    assert ex.status_bundle(root, state)["pending"] == 0


def test_narration_export_requires_owned_audio(project):
    root, state = project
    with pytest.raises(ValueError, match="未导入口播"):
        ex.export(root, state, ex.ExportRequest(mode="all", include_audio=True))
    assert not ex.status_bundle(root, state)["audio_available"]
