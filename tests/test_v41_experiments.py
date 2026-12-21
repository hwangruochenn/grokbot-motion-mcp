import hashlib
import io
import json
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from perihelion.runtime import analytics
from perihelion.runtime import experiments as exp
from perihelion.runtime.store import Store, dump
from perihelion.runtime.studio_host import COOKIE, install
from perihelion.runtime.workflow_v4 import Workflow


@pytest.fixture
def studio(tmp_path):
    key = "a" * 32
    cookie = "b" * 64
    owner = tmp_path / hashlib.sha256(cookie.encode()).hexdigest()
    root = owner / key
    w = Workflow(Store(root), key, key, key)
    (root / "brief.json").write_text('{"text":"Sample"}')
    app = FastAPI()
    install(app, tmp_path)
    client = TestClient(app, headers={"X-Studio": "creator"})
    client.cookies.set(COOKIE, cookie)
    return root, w, client, f"/v4/jobs/{key}"


def fixture_video(root, w):
    with w.store.tx() as c:
        s = w._load(c)
        for i in (1, 2):
            aid = str(i) * 32
            file = root / aid / "media/preview.mp4"
            file.parent.mkdir(parents=True)
            file.write_bytes(f"version{i}".encode())
            w._save(c, s, "dispatched", "scheduler", {"group_id": "group_01", "attempt_id": aid})
            w._save(
                c,
                s,
                "production_result",
                "producer",
                {
                    "attempt_id": aid,
                    "status": "completed",
                    "preview_artifact_id": hashlib.sha256(file.read_bytes()).hexdigest(),
                },
            )


def test_blind_http_and_isolation(studio):
    root, w, client, path = studio
    fixture_video(root, w)
    before = (root / "runtime.sqlite3").read_bytes()
    overview = client.get(path + "/analytics").json()
    assert overview["metrics"]["completed"] == 2
    assert overview["metrics"]["unknown"] == 2
    assert overview["metrics"]["first_total"] == 1
    assert overview["elapsed"]["n"] == 2
    url = path + "/experiments"
    eid = client.post(url + "?kind=video").json()["id"]
    assert client.post(url + "?kind=video").json()["id"] == eid
    assert len(client.get(url).json()) == 1
    run = url + "/" + eid
    view = client.get(run).json()
    assert view["results"] is None and "order" not in dump(view) and "attempt" not in dump(view)
    assert client.get(run + "/report").status_code == 409
    assert {client.get(run + "/media/0/" + str(i)).content for i in (0, 1)} == {
        b"version1",
        b"version2",
    }
    assert client.get(run + "/media/-1/0").status_code == 404
    cmd = {"item": "0", "value": "left", "version": 0}
    assert client.post(run + "/vote", json=cmd).json()["completed"] == 1
    assert client.post(run + "/vote", json=cmd).status_code == 409
    assert (
        client.post(run + "/vote", json=dict(cmd, version=1, value="undo")).json()["completed"] == 0
    )
    assert client.post(run + "/vote", json=dict(cmd, version=2, value="tie")).json()["results"] == {
        "tie": 1
    }
    with zipfile.ZipFile(io.BytesIO(client.get(run + "/report").content)) as z:
        assert len(z.read("reviews.jsonl").splitlines()) == 3
        assert json.loads(z.read("results.json")) == {"tie": 1}
    assert before == (root / "runtime.sqlite3").read_bytes()
    (root / ("1" * 32) / "media/preview.mp4").write_bytes(b"changed")
    assert sorted(client.get(run + "/media/0/" + str(i)).status_code for i in (0, 1)) == [200, 409]
    client.cookies.clear()
    for endpoint in (path + "/analytics", run, run + "/report", run + "/media/0/0"):
        assert client.get(endpoint).status_code == 404


def test_offline_retrieval_no_rubric_leak(studio, monkeypatch):
    root, _w, client, path = studio
    seen = []

    def fake(selections, segments, limit, cfg):
        assert cfg is None and limit == 3
        assert len(segments) == 8 and all(
            set(x) == {"text", "segment_id", "frame"} for x in segments
        )
        seen.append(segments[0]["text"])

        def clip(key):
            return {"clip_id": key, "source": key, "start": 0, "end": 100, "note": "sample"}

        return {"E01": [clip("a"), clip("b")] if len(seen) == 1 else [clip("b")]}, {}

    monkeypatch.setattr(exp.clip_search, "search", fake)
    eid = exp.launch(root, "retrieval")
    assert seen[1].startswith(seen[0]) and seen[0] != seen[1]
    run = path + "/experiments/" + eid
    view = client.get(run).json()
    assert len(view["tasks"]) == 2 and len(view["empty"]) == 7
    for t in view["tasks"]:
        cmd = {
            "item": t["item"],
            "version": 0,
            "value": "unknown" if t["clip"]["source"] == "a" else "partial",
        }
        view = client.post(run + "/vote", json=cmd).json()
    first, third, other, _ = view["results"]
    assert first["unknown"] == 1 and third["hit"] == 1 and first["empty"] == 7
    assert other["hit"] == 1 and other["total"] == 8
    assert not (root.parent / "learning.db").exists()


def test_rollup_and_unreadable_project(studio):
    root, w, client, path = studio
    fixture_video(root, w)
    broken = root.parent / ("c" * 32)
    broken.mkdir()
    (broken / "runtime.sqlite3").write_bytes(b"not a db")
    (broken / "brief.json").write_text("{}")
    x = client.get(path + "/analytics?all_projects=true").json()
    assert x["missing"] == 1 and len(x["projects"]) == 1
    assert analytics.stats([10, 30, 200]) == {"n": 3, "p50": 30, "p95": 200}
    assert not (root.parent / "experiments").exists()


def test_policy_eval(studio):
    _root, w, client, path = studio
    prior = w.snapshot()
    a = client.post(path + "/policy-eval").json()
    assert a["previous"] is None
    assert a["passed"] == len(a["rows"]) >= 18, [x for x in a["rows"] if not x["passed"]]
    b = client.post(path + "/policy-eval").json()
    assert b["previous"]["id"] == a["id"]
    assert w.snapshot() == prior
