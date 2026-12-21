import pytest

from perihelion.evaluation.repair_bench import run
from perihelion.runtime import repair


def test_faults():
    metrics = run()["metrics"]
    assert metrics["routing"]["numerator"] == 30
    assert metrics["one_pass"]["numerator"] == 15
    assert metrics["false_invocation"]["numerator"] == 0
    assert metrics["rejection"]["value"] == 1


def test_static_only():
    scene = {"js": 'throw Error(); tl.to("#x"+i,{x:2})', "html": "<div></div>"}
    assert repair.inspect_scene(scene)["code"] == "uncertain"
    scene["js"] = 'tl.to("#x",{duration:-1})'
    scene["html"] = '<b id="y">42%</b>'
    with pytest.raises(repair.RepairStopped):
        repair.apply_patch(
            scene["js"], {"before": "#x", "after": "#y"}, 1, code="missing_dom_target", scene=scene
        )


def test_no_internal_acorn(monkeypatch):
    monkeypatch.setattr(repair, "AST", "require('internal/unavailable-acorn')")
    scene = {"html": '<div id="a"></div>'}

    def inspect(js):
        return repair.inspect_scene(dict(scene, js=js), 4)["code"]

    assert inspect('/*tl.to("#missing",{})*/ throw Error(); tl.to("#a",{duration:1})') == "ok"
    assert inspect('// ignore\ndocument.querySelector(".missing")') == "missing_dom_target"
    assert inspect('gsap.from("#a",{duration:-1})') == "invalid_timeline_value"
    assert inspect('tl.to("#a"+i,{duration:1})') == "uncertain"
    assert inspect('tl.to("div span",{x:1})') == "uncertain"
