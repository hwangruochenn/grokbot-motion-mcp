"""Check shot-comparison timing coordinates and reference-source metadata."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = Path(__file__).resolve().parents[1] / "src/perihelion/runtime/creator.html"


def test_comparison_source_times_and_plan_vs_report():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    body = HTML.read_text(encoding="utf8").split("// Shot comparison model:", 1)[1]
    js = body[body.index("\n"):].split("// End shot comparison model.", 1)[0]
    script = js + """
const shot={shot_id:'s2',start_ms:32000,end_ms:38000,curated_card_ids:['ownid'],actions:['显示数据卡','将约200倍推近放大'],
 design_uses:[{why:'借层级',borrow:['布局'],clip:{source:'clip',start:1000,end:2500,note:'喜欢入场'},
 claim:{status:'used',group_ms:[1800,8900]}}]};
const g={motion_shots:[{start_ms:30000,end_ms:32000},shot,{start_ms:38000,end_ms:40000}],
 cards:[{shot_id:'s2',card_uid:'raw',candidate_id:'C03',source_start_ms:134300,source_end_ms:135700,preview:'/media/videos/raw.mp4'}]};
const s={progress:{segments:[{candidates:[{card_uid:'raw',candidate_id:'C03',card_origin_ms:130500}]}]}};
const catalog={assets:{'own/ownid':{title:'精选',intent:'喜欢放大',start:3000,end:4500,preview:'/v4-curated/ownid/preview'},
 clip:{preview:'/media/videos/clip.mp4'}},entries:{}};
const refs=comparisonSources(g,shot,s,catalog);
process.stdout.write(JSON.stringify({refs,claim:comparisonSpan(g,shot,refs[1]),planned:comparisonSpan(g,shot,refs[2]),
 skipped:comparisonSpan(g,shot,{claim:{status:'skipped',group_ms:[100,200]}})}));
"""
    out = subprocess.run([node, "-e", script], capture_output=True, check=True, timeout=15)
    data = json.loads(out.stdout)
    curated, clip, raw = data["refs"]
    assert curated["start"] == 3000 and curated["end"] == 4500
    assert curated["note"] == "喜欢放大"
    assert curated["plan"] == "将约200倍推近放大"
    assert clip["start"] == 1000 and clip["end"] == 2500
    assert raw["start"] == 3800 and raw["end"] == 5200
    assert data["claim"] == {"start": 1800, "end": 8900, "reported": True}
    assert data["planned"] == data["skipped"] == {"start": 2000, "end": 8000, "reported": False}
