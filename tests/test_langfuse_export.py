import httpx
import pytest

from perihelion.runtime import langfuse_export as lf
from perihelion.runtime.benchmark import summarize


def test_redacted_snapshot(monkeypatch):
    data = {"rows": [], "queries": [], "dataset": "abc"}
    data["metrics"] = summarize(data)
    log = [
        {
            "seq": i,
            "type": t,
            "at": f"2026-12-21T10:00:0{i}+00:00",
            "payload": {"attempt_id": "secret", "group_id": "secret", "note": "secret"},
        }
        for i, t in enumerate(["dispatched", "production_result"])
    ]
    trace, batch = lf.batch_for("secret", log, data)
    assert lf.batch_for("secret", log, data) == (trace, batch)
    assert "secret" not in str(batch)
    assert batch[1]["body"]["level"] == "ERROR"
    assert batch[1]["body"]["startTime"] == log[0]["at"]
    assert "first_accept" not in [b["body"]["name"] for b in batch]

    def post(self, url, json, **kwargs):
        if url.endswith("/otel/v1/traces"):
            spans = json["resourceSpans"][0]["scopeSpans"][0]["spans"]
            assert kwargs["headers"]["x-langfuse-ingestion-version"] == "4"
            assert len(spans) == 2
            assert spans[0]["traceId"] == trace == spans[1]["traceId"]
            assert spans[1]["parentSpanId"] == spans[0]["spanId"]
            assert spans[1]["status"]["code"] == 2
            assert "secret" not in str(json)
            return httpx.Response(200, request=httpx.Request("POST", url), json={})
        assert all(e["type"] == "score-create" for e in json["batch"])
        return httpx.Response(
            207, request=httpx.Request("POST", url), json={"successes": json["batch"], "errors": []}
        )

    monkeypatch.setattr(httpx.Client, "post", post)
    settings = ("https://example.invalid", ("pk", "sk"))
    lf.send(settings, batch)
    original_post = post

    def partial(self, url, json, **kwargs):
        if url.endswith("/otel/v1/traces"):
            return original_post(self, url, json, **kwargs)
        return httpx.Response(
            207, request=httpx.Request("POST", url), json={"successes": [], "errors": []}
        )

    monkeypatch.setattr(httpx.Client, "post", partial)
    with pytest.raises(ValueError):
        lf.send(settings, batch)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda self, url, json, **kwargs: httpx.Response(
            200, request=httpx.Request("POST", url), json={"partialSuccess": {"rejectedSpans": "1"}}
        ),
    )
    with pytest.raises(ValueError):
        lf.send(settings, batch)


pytest_plugins = ["test_v41_experiments"]


def test_studio_export(studio, monkeypatch):
    from test_v41_experiments import fixture_video

    root, w, c, path = studio
    fixture_video(root, w)
    url = path + "/bench"
    monkeypatch.setattr(lf, "config", lambda: None)
    assert c.post(url + "/langfuse").status_code == 409
    sent = []
    monkeypatch.setattr(lf, "config", lambda: ("base", ("pk", "sk")))
    monkeypatch.setattr(lf, "send", lambda settings, batch: sent.extend(batch))
    item = c.get(url).json()["rows"][0]["item"]
    assert (
        c.post(url + "/label", json={"item": item, "version": 0, "value": "accept"}).status_code == 200
    )
    assert c.post(url + "/langfuse").status_code == 200
    assert any(e["body"]["name"] == "first_accept" and e["body"]["value"] == 1 for e in sent)
