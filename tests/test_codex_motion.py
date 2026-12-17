from unittest.mock import Mock

from fastapi.testclient import TestClient

from perihelion.runtime import codex_motion as cm
from perihelion.runtime.studio import app


def test_codex_motion(monkeypatch):
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir=Path.cwd()) as tmp:
        check_motion(Path(tmp), monkeypatch)


def check_motion(tmp_path, monkeypatch):
    key = "a" * 32
    monkeypatch.setattr(cm.c, "ROOT", tmp_path)
    root = tmp_path / key
    root.mkdir()
    d = {
        "id": key,
        "version": 1,
        "stage": 3,
        "brief": cm.c.Brief(text="隐私口播").model_dump(),
        "parts": [
            {
                "text": "隐私口播",
                "intent": "并列",
                "labels": ["保密", "测试"],
                "focus": 1,
                "ms": 3100,
            }
        ],
        "log": [],
    }
    from perihelion.motion.schemas import Reference

    d["parts"][0].update(
        cards=[{"uid": "fixture", "motion": "并列", "hit": {"beats": [], "indices": [0]}}], choice=0
    )
    monkeypatch.setattr(
        cm.c,
        "reference",
        lambda *args: Reference(
            uid="fixture",
            content_hash="test",
            title="fixture",
            preview=None,
            materials=[],
            actions=[{"action": "并列"}],
        ),
    )
    cm.review.migrate(d)
    cm.c.save(d)
    client = TestClient(app)
    url = f"/m8/{key}/codex"
    task = {"index": 0, "version": 1, "instruction": "轻微回弹"}
    assert client.post(url, json=task).status_code == 403
    client.headers.update({"X-Studio": "creator"})
    monkeypatch.setattr(cm, "binary", lambda: "test")
    invoke = Mock(
        return_value=cm.Motion(
            direction="right",
            slide_ms=900,
            stagger_ms=150,
            bounce_ms=240,
            amplitude=0.04,
            focus_ms=400,
            scale=1.13,
            others="dim",
        )
    )
    monkeypatch.setattr(cm, "invoke", invoke)
    preview = client.post(url, json=task).json()["prompt"]
    assert "隐私" not in preview and "保密" not in preview and not invoke.called
    task["confirmed"] = True
    assert client.post(url, json=task).status_code == 200
    invoke.assert_called_once_with(preview)
    updated = cm.c.load_job(key)
    assert not updated["error"], updated["error"]
    part = updated["parts"][0]
    assert (root / part["path"]).stat().st_size > 1000
    assert part["revision"] == 2
    feed = url + "/activity"
    data = client.get(feed).json()
    record = data["history"][0]
    assert record["after"] == part["revision_id"]
    assert record["instruction"] == task["instruction"]
    assert client.post(feed, json={"op": "pin", "id": record["id"]}).is_success
    assert client.get(feed).json()["favorites"] == [record["id"]]
    assert client.post(feed, json={"op": "cancel", "id": record["id"]}).status_code == 409
    assert client.post(url, json=task).status_code == 409
    invoke.side_effect = ValueError("bad")
    task["version"] = updated["version"]
    client.post(url, json=task)
    assert cm.c.load_job(key)["parts"][0]["path"] == part["path"]
    assert key not in cm.c.running
