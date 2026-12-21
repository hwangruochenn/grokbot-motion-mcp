"""Grokbot handoff must preserve persisted cues and chronological production groups."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from perihelion.runtime.group_media import split_guide, folder_notes

HTML = Path(__file__).resolve().parents[1] / "src/perihelion/runtime/creator.html"


def export(snapshot):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not installed")
    js = HTML.read_text("utf8").split("// Semantic handoff:", 1)[1].split("// End semantic handoff.", 1)[0]
    script = "// Semantic handoff:" + js + "\nconst fs=require('fs');process.stdout.write(semanticHandoff(JSON.parse(fs.readFileSync(0,'utf8'))))"
    result = subprocess.run([node, "-e", script], input=json.dumps(snapshot, ensure_ascii=False).encode("utf8"),
                            capture_output=True, check=True, timeout=15)
    return result.stdout.decode("utf8")


def test_export_before_and_after_group_planning():
    snapshot = {"title": "测试", "timing_source": "srt", "duration_ms": 5000,
                "groups": [], "progress": {"segments": [
                    {"segment_id": "one", "start_ms": 500, "end_ms": 2005, "text": "第一句。"},
                    {"segment_id": "two", "start_ms": 3100, "end_ms": 4567, "text": "第二句！"}]}}
    initial = export(snapshot)
    assert "制作组尚未确定" in initial
    assert "00:00.500 – 00:02.005" in initial
    assert "00:03.100 – 00:04.567" in initial
    assert initial.count("### 语义段 ") == 2
    assert export({"progress":{"segments": []}}) == ""
    snapshot["groups"] = [
        {"group_id": "g02_finish", "segment_ids": ["two"], "motion_shots": [{"start_ms": 3000, "end_ms": 5000}]},
        {"group_id": "g01_intro", "segment_ids": ["one"], "motion_shots": [{"start_ms": 0, "end_ms": 3000}]},
    ]
    completed = export(snapshot)
    assert "### 第 01 组 · g01_intro" in completed
    assert "### 第 02 组 · g02_finish" in completed
    assert "00:00.000 – 00:03.000" in completed
    for line in snapshot["progress"]["segments"]:
        assert completed.count(line["text"]) == 1
    assert "对应语义段：01（one）" in completed
    assert "对应语义段：02（two）" in completed


def test_asset_guide_matches_ordinal_not_group_id_suffix():
    guide = "## 第 01 组\n使用 intro.png\n## 第 03 组\n使用 finish.mp4"
    rows = [{"id":"a","name":"intro.png"},{"id":"b","name":"finish.mp4"}]
    mapping = split_guide(guide, ["g01_opening","g02_details","g03_ending"], rows)
    assert mapping["g01_opening"]["files"] == ["a"]
    assert mapping["g02_details"]["files"] == []
    assert mapping["g03_ending"]["files"] == ["b"]
    assert folder_notes({"folder": {"groups": mapping, "note": guide}}, "g02_details") == ""
