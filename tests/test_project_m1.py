import json
import shutil
import struct
import subprocess
import wave
from concurrent.futures import ThreadPoolExecutor

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from perihelion.config import Settings
from perihelion.mcp_server import create_mcp_server
from perihelion.projects.__main__ import _execute, _parser
from perihelion.projects.alignment import read_script, render_srt
from perihelion.projects.assets import _native_path, import_asset
from perihelion.projects.subtitle_delivery import RetryableDeliveryError, deliver
from perihelion.projects.workflow import ProjectStore, VisualPlan


def _tone(path, blocks):
    with wave.open(str(path), "wb") as writer:
        writer.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        for sample, seconds in blocks:
            writer.writeframes(struct.pack("<h", sample) * (seconds * 48000))


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg"
)
def test_repair_alignment_and_base_layer_use_the_confirmed_recording(tmp_path):
    def command(*args):
        argv = ["--project", str(tmp_path / "project"), *map(str, args)]
        return _execute(_parser().parse_args(argv))

    def plan(name, data):
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    script = tmp_path / "script.txt"
    script.write_text("规划、记忆和工具调用。\n下面先讲记忆。\n这一句剪掉。", encoding="utf-8")
    source = tmp_path / "first.wav"
    pickup = tmp_path / "pickup.wav"
    _tone(source, [(1000, 1), (2000, 1), (3000, 1)])
    _tone(pickup, [(6000, 2)])
    initial = command("init", "--audio", source, "--script", script)
    old_digest = initial["audio"]["sha256"]
    assert command("brief")["script"][1]["id"] == "L002"

    repair = plan(
        "repair.json",
        {
            "audio_sha256": old_digest,
            "edits": [
                {
                    "line_id": "L002",
                    "start_ms": 1000,
                    "end_ms": 2000,
                    "replacement_file": pickup.name,
                }
            ],
        },
    )
    draft = command("repair", repair)
    new_digest = draft["audio"]["sha256"]
    assert new_digest != old_digest
    assert draft["audio"]["duration_ms"] == 4000
    assert command("show", "--revision", 1)["audio"]["sha256"] == old_digest
    assert not draft["confirmed"]
    edited_path = _native_path(tmp_path / "project" / draft["audio"]["path"])
    with wave.open(str(edited_path), "rb") as reader:
        for second, expected_sample in [(0.5, 1000), (1.5, 6000), (2.5, 6000), (3.5, 3000)]:
            reader.setpos(int(second * 48000))
            sample = struct.unpack("<h", reader.readframes(1)[:2])[0]
            assert sample == pytest.approx(expected_sample / 2**0.5, abs=2)
    with pytest.raises(ValueError, match="another audio version"):
        command("repair", repair)
    with pytest.raises(ValueError, match="another audio version"):
        command("confirm-audio", old_digest)

    align_data = {
        "audio_sha256": new_digest,
        "lines": [
            {"line_id": "L001", "span": {"start_ms": 0, "end_ms": 1000}},
            {"line_id": "L002", "span": {"start_ms": 1000, "end_ms": 3000}},
            {"line_id": "L003", "span": None},
        ],
    }
    align = plan("alignment.json", align_data)
    with pytest.raises(ValueError, match="confirm the audio"):
        command("align", align)
    command("confirm-audio", new_digest)
    command("align", align)
    output = tmp_path / "final.srt"
    command("export-srt", output)
    assert "00:00:01,000 --> 00:00:03,000\n下面先讲记忆。" in output.read_text(encoding="utf-8")
    assert "这一句剪掉。" not in output.read_text(encoding="utf-8")

    presenter = tmp_path / "presenter.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=32x32:r=10:d=4",
            "-c:v",
            "mpeg4",
            str(presenter),
        ],
        check=True,
    )
    visuals = plan(
        "visuals.json",
        {
            "audio_sha256": new_digest,
            "shots": [
                {
                    "kind": "background",
                    "color": "#112233",
                    "timeline": {"start_ms": 0, "end_ms": 1000},
                },
                {
                    "kind": "presenter",
                    "file": presenter.name,
                    "timeline": {"start_ms": 1000, "end_ms": 3000},
                    "source": {"start_ms": 2000, "end_ms": 4000},
                },
            ],
        },
    )
    final = command("confirm-visuals", visuals)
    assert command("confirm-visuals", visuals)["revision"] == final["revision"]
    handoff = command("handoff")
    assert handoff["subtitles"][1]["id"] == "L002"
    shot = handoff["visuals"][1]
    assert shot["locked"]
    assert shot["source"] == {"start_ms": 2000, "end_ms": 4000}
    assert shot["timeline"] == {"start_ms": 1000, "end_ms": 3000}


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="requires FFprobe")
async def test_grokbot_mcp_subtitle_callback(tmp_path):
    root = tmp_path / "m1"
    audio_file = tmp_path / "voice.wav"
    _tone(audio_file, [(1000, 3)])
    store = ProjectStore(root)
    asset = import_asset(root, audio_file, "audio")
    project = store.create(asset, read_script("原稿第一句。\n第二句。"), [])
    server = create_mcp_server(
        Settings(db_path=tmp_path / "cards.db", embed_api_key="", m1_project_dir=root)
    )
    tool_name = "submit_m1_subtitles"
    assert tool_name in {tool.name for tool in await server.list_tools()}
    srt_text = "\ufeff1\r\n00:00:00,000 --> 00:00:01,000\r\n实际录音第一句。\r\n"
    args = {
        "project_id": project.id,
        "audio_sha256": asset.sha256,
        "expected_revision": project.revision,
        "srt_text": srt_text,
    }
    with pytest.raises(ToolError, match="confirm the audio"):
        await server.call_tool(tool_name, args)
    confirmed = store.confirm(project, asset.sha256)
    args["expected_revision"] = confirmed.revision
    with pytest.raises(ToolError, match="another audio version"):
        await server.call_tool(tool_name, {**args, "audio_sha256": "0" * 64})
    with pytest.raises(ToolError, match="project_id does not match"):
        await server.call_tool(tool_name, {**args, "project_id": "0" * 32})
    with pytest.raises(ToolError, match="exceeds the recording"):
        await server.call_tool(
            tool_name, {**args, "srt_text": srt_text.replace("01,000", "04,000")}
        )
    with pytest.raises(ToolError, match="cannot overlap"):
        await server.call_tool(
            tool_name,
            {
                **args,
                "srt_text": srt_text + "\r\n2\r\n00:00:00,500 --> 00:00:02,000\r\n第二句。\r\n",
            },
        )
    receipt = (await server.call_tool(tool_name, args)).structured_content
    assert receipt == {
        "project_id": project.id,
        "audio_sha256": asset.sha256,
        "revision": confirmed.revision + 1,
        "subtitle_count": 1,
        "visuals_confirmed": False,
    }
    saved = store.load()
    assert "实际录音第一句。" in render_srt(saved.subtitles)
    assert saved.script[0].text == "原稿第一句。"
    finalized = store.confirm_visuals(
        saved, VisualPlan(audio_sha256=asset.sha256, shots=[]), tmp_path
    )
    retry = (await server.call_tool(tool_name, args)).structured_content
    assert retry == {**receipt, "revision": finalized.revision, "visuals_confirmed": True}
    corrected = {**args, "srt_text": srt_text.replace("实际录音", "修正之后")}
    with pytest.raises(ToolError, match="project revision changed"):
        await server.call_tool(tool_name, corrected)
    corrected["expected_revision"] = finalized.revision
    result = (await server.call_tool(tool_name, corrected)).structured_content
    assert result == {**receipt, "revision": finalized.revision + 1}

    request_id = "first-reliable-receipt"
    reliable = {**args, "request_id": request_id, "expected_revision": result["revision"]}
    lookup = {"project_id": project.id, "request_id": request_id}
    query_name = "get_m1_subtitle_request"
    assert (await server.call_tool(query_name, lookup)).structured_content["status"] == "not_found"

    with ThreadPoolExecutor(max_workers=2) as workers:
        writes = list(workers.map(lambda _: store.receive_srt(**reliable), range(2)))
    assert writes[0].revision == writes[1].revision == result["revision"] + 1

    later = store.confirm_visuals(
        store.load(), VisualPlan(audio_sha256=asset.sha256, shots=[]), tmp_path
    )
    historical = (await server.call_tool(query_name, lookup)).structured_content
    assert historical["status"] == "committed"
    assert historical["receipt"]["revision"] == later.revision - 1
    assert not historical["receipt"]["visuals_confirmed"]
    assert (await server.call_tool(tool_name, reliable)).structured_content == historical["receipt"]
    with pytest.raises(ToolError, match="different payload"):
        await server.call_tool(tool_name, {**reliable, "srt_text": "changed"})
    with pytest.raises(ToolError, match="different payload"):
        await server.call_tool(query_name, {**lookup, "expected_payload_hash": "0" * 64})


async def test_subtitle_delivery_reconciles_and_reuses_request_id():
    payload = {
        "project_id": "project",
        "audio_sha256": "audio",
        "expected_revision": 2,
        "srt_text": "text",
        "request_id": "retry-key",
    }
    calls = []
    sleeps = []

    async def call(name, args):
        assert args["request_id"] == payload["request_id"]
        calls.append(name)
        if name == "submit_m1_subtitles":
            assert args == payload
            raise RetryableDeliveryError("connection interrupted")
        if len(calls) == 2:
            return {"status": "not_found"}
        return {"status": "committed", "receipt": {"revision": 3}}

    async def sleep(seconds):
        sleeps.append(seconds)

    assert await deliver(call, payload, sleep=sleep) == {"revision": 3}
    assert calls == [
        "submit_m1_subtitles",
        "get_m1_subtitle_request",
        "submit_m1_subtitles",
        "get_m1_subtitle_request",
    ]
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= 0.5
    assert 0 <= sleeps[1] <= 1.0
