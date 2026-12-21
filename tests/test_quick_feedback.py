"""Quick evaluation selects exact group-relative shots and validates ranges."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest


def test_feedback_group_time_and_cross_shot_interval():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    html = (Path(__file__).resolve().parents[1] / "src/perihelion/runtime/creator.html").read_text("utf8")
    code = html.split("// Quick feedback model:", 1)[1].split("// End quick feedback model.", 1)[0]
    code = code[code.index("\n"):]
    code += """
const shots=[{shot_id:'s1',start_ms:124080,end_ms:130420},{shot_id:'s2',start_ms:130420,end_ms:137300}];
process.stdout.write(JSON.stringify({
  ids:[0,6339,6340,13220].map(ms=>feedbackShot(shots,ms).shot_id),
  second:feedbackRange(shots,shots[1]),
  good:feedbackValidRange(shots,shots[1],[6000,8000]),
  unrelated:feedbackValidRange(shots,shots[1],[0,4000]),
  outside:feedbackValidRange(shots,shots[1],[7000,15000]),
  empty:feedbackValidRange(shots,shots[1],[8000,8000])
}));
"""
    result = subprocess.run([node, "-e", code], capture_output=True, check=True, timeout=15)
    d = json.loads(result.stdout)
    assert d["ids"] == ["s1", "s1", "s2", "s2"]
    assert d["second"] == [6340, 13220]
    assert d["good"] and not d["unrelated"] and not d["outside"] and not d["empty"]
