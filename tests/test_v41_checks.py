import subprocess
from types import SimpleNamespace

from test_v41_experiments import fixture_video

from perihelion.runtime import offline_checks as oc

pytest_plugins = ["test_v41_experiments"]


def test_paired():
    run = {
        "spec": {"kind": "retrieval"},
        "cases": [
            {"id": "q", "order": ["a", "b"], "ranks": [["a", "b"], ["b", "a"]]},
            {"id": "q2", "order": ["a"], "ranks": [[], ["a"]]},
            {"id": "q3", "order": [], "ranks": [[], []]},
        ],
    }
    votes = {"0-0": {"value": "no"}, "0-1": {"value": "full"}, "1-0": {"value": "partial"}}
    out = oc.paired_retrieval(run, votes)
    assert out["metrics"]["hit"]["up"] == 1 and out["metrics"]["hit"]["n"] == 2
    assert out["metrics"]["rr"]["means"] == [0.25, 1]
    assert out["metrics"]["ndcg"]["up"] == 2
    votes["0-0"]["value"] = "unknown"
    assert oc.paired_retrieval(run, votes)["metrics"]["hit"]["n"] == 1


def test_focus(studio, monkeypatch):
    _root, w, client, path = studio
    start = w.snapshot()
    url = path + "/checks"
    assert client.get(url).json() == []
    assert client.post(url + "?kind=focus").status_code == 409
    rule = {
        "id": "sample",
        "scope": "global",
        "version": 1,
        "selector": "*",
        "condition": "",
        "exception": "",
        "target": "focus",
        "desired": "聚焦",
        "status": "active",
    }
    monkeypatch.setattr(oc.memory, "rules", lambda owner: [rule])
    old = oc.routing

    def isolated(inp):
        assert set(inp) == {"narration", "material", "instruction"}
        return old(inp)

    monkeypatch.setattr(oc, "routing", isolated)
    a = client.post(url + "?kind=focus").json()
    assert len(a["rows"]) == 12 and a["compare"] is None
    assert a["metrics"]["conditional"]["conflict"]["correct"] == 4
    assert a["metrics"]["current"]["read"]["correct"] == 4
    monkeypatch.setattr(oc, "routing", lambda _: "explicit")
    b = client.post(url + "?kind=focus").json()
    assert len(b["compare"]["regressed"]) == 4
    assert b["previous"] == a["id"]
    assert len(client.get(url).json()) == 2
    assert start == w.snapshot()
    client.cookies.clear()
    assert client.get(url).status_code == 404


def test_media(studio, monkeypatch):
    root, w, c, path = studio
    fixture_video(root, w)

    def fake(args, **kwargs):
        if args[0] == "ffprobe":
            return SimpleNamespace(
                stdout=b'{"streams":[{"avg_frame_rate":"30/1","width":960,"height":540,"duration":"1.0"}]}'
            )
        return SimpleNamespace(stdout=bytes(160 * 90 * 4))

    monkeypatch.setattr(subprocess, "run", fake)
    case = oc.preview_cases(root)[0]
    assert oc.scan(root, case)["issue"] == "no_timeline"
    case["expected_ms"] = 1049
    result = oc.scan(root, case)
    assert result["pass"] and result["dark_ms"] == [0]
    case["expected_ms"] = 1100
    assert oc.scan(root, case)["pass"] is False
    case["sha"] = "x"
    assert oc.scan(root, case)["pass"] is None
    assert c.post(path + "/checks?kind=media").json()["metrics"] == {"unknown": 2}


def test_not_comparable():
    a = {"rows": [], "rules": [1], "dataset": "a"}
    assert oc.comparison(a, dict(a, dataset="b")) is None
    assert oc.comparison(a, dict(a, rules=[2])) is None


def test_large_image_evidence():
    import numpy as np
    from PIL import Image

    from perihelion.runtime import frame_evidence as fe

    template = np.random.default_rng(52).integers(0, 255, (42, 128), dtype=np.uint8)
    frames = np.zeros((9, 90, 160), dtype=np.uint8)
    frames[1:5, 12:54, 8:136] = template
    frames[7, 12:54, 8:136] = template
    result = fe.matches(frames, Image.fromarray(template))
    assert len(result) == 1 and result[0]["width_pct"] == 80
    assert result[0]["start_ms"] == 250 and result[0]["end_ms"] == 1250
    assert fe.matches(frames, Image.fromarray(np.zeros_like(template))) is None
