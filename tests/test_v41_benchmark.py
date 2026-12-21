from test_v41_experiments import fixture_video

from perihelion.runtime import benchmark as b

pytest_plugins = ["test_v41_experiments"]


def test_pool_metrics():
    m = b.ranking([["no", "full", "partial"], [], ["unknown"], ["no"], ["full"]])
    assert m["judged"] == 3 and m["hit"] == 2 and m["empty"] == 1
    assert m["mrr"] == 0.5 and m["ndcg_n"] == 2 and 0 < m["ndcg"] < 1
    assert b.ranking([[], ["unknown"]])["mrr"] is None


def test_review(studio):
    root, w, c, path = studio
    fixture_video(root, w)
    before = w.snapshot()
    url = path + "/bench"
    d = c.get(url).json()
    assert len(d["rows"]) == 1
    key = d["rows"][0]["item"]
    assert c.get(url + "/media/" + key).content == b"version1"
    vote = {"item": key, "version": 0, "value": "accept"}
    assert c.post(url + "/label", json=dict(vote, value="follow")).status_code == 422
    assert c.post(url + "/label", json=vote).status_code == 200
    assert c.post(url + "/label", json=vote).status_code == 409
    eid = c.post(url + "/freeze").json()["id"]
    assert c.post(url + "/freeze").json()["id"] == eid
    assert c.post(url + "/label", json=dict(vote, version=1, value="undo")).status_code == 200
    assert c.get(url).json()["metrics"]["creative"]["pending"] == 1
    assert c.get(url + "/reports/" + eid).json()["metrics"]["creative"]["accept"] == 1
    assert w.snapshot() == before
    assert c.get(url, headers={"X-Studio": "no"}).status_code == 403
    (root / ("1" * 32) / "media/preview.mp4").write_bytes(b"changed")
    assert c.get(url + "/media/" + key).status_code == 409
    assert c.post(url + "/label", json=dict(vote, version=2)).status_code == 409


def test_actual_context(studio):
    root, w, c, path = studio
    with w.store.tx() as db:
        s = w._load(db)
        w._save(
            db,
            s,
            "retrieval",
            "scheduler",
            {
                "segment_id": "s",
                "query_id": "q",
                "candidates": [{"rank": 1, "card_uid": "c", "actions": []}],
            },
        )
        s["board"] = {
            "shots": [
                {
                    "segment_ids": ["s"],
                    "shot_id": "x",
                    "start_ms": 100,
                    "end_ms": 800,
                    "anchors": [{"quote": "hello"}],
                }
            ]
        }
        w._save(db, s, "submit_plan", "director", {})
    fixture_video(root, w)
    from perihelion.runtime.memory import record

    record(w, "1" * 32, {"x": {"effective": [{"desired": "focus"}]}})
    url = path + "/bench"
    rows = {x["track"]: x for x in c.get(url).json()["rows"]}
    assert rows["memory"]["span"] == [0, 700]
    assert rows["retrieval"]["text"] == "hello"
    for k, v in [("retrieval", "partial"), ("memory", "ignore")]:
        assert (
            c.post(
                url + "/label", json={"item": rows[k]["item"], "version": 0, "value": v}
            ).status_code
            == 200
        )
    metrics = c.get(url).json()["metrics"]
    assert metrics["ranking"]["hit"] == 1 and metrics["memory"]["ignore"] == 1


def test_rate_exclusions():
    rows = [
        {"item": v, "track": "creative", "vote": {"value": v}}
        for v in ("accept", "revise", "unknown", "changed", "undo")
    ]
    rates = b.summarize({"rows": rows, "queries": []})["rates"]
    assert rates["first_accept"] == {"eligible": 2, "count": 1, "rate": 0.5}
    assert rates["follow"]["rate"] is None

