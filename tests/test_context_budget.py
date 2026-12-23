import json

import pytest
from test_v4_a import make, ready

from perihelion.runtime import analytics, context_budget, timeline


def test_prefix(tmp_path):
    w = make(tmp_path)
    (task,) = ready(w)
    state = w.snapshot()
    rows = []
    for i in range(2):
        prompt, m = context_budget.pack(
            "contract",
            {
                "task": {"plan": {"style": "蓝"}, "shots": [i]},
                "request": "fixed",
                "instruction": "secret",
            },
        )
        assert len(prompt.encode()) == sum(m["tier_bytes"]) == m["context_bytes"]
        with timeline.stage(w, "producer", task) as emit:
            emit("context", metrics=m)
        rows.append(dict(m, group_id=str(i)))
    assert rows[0]["prompt_digest"] != rows[1]["prompt_digest"]
    assert analytics.context_stats(rows)["prefix_reuse"]["rate"] == 1
    assert state == w.snapshot()
    with w.store.tx(False) as db:
        raw = db.execute(
            "SELECT body FROM v41_observation_outbox WHERE json_extract(body,'$.phase')='context'"
        ).fetchone()[0]
        assert "secret" not in raw and json.loads(raw)["prefix_digest"] == rows[0]["prefix_digest"]


@pytest.mark.parametrize("same_catalog", [True, False])
def test_render_cross_group_prefix(tmp_path, monkeypatch, same_catalog):
    from test_v4_a import done

    from perihelion.runtime import group_media, memory, studio_engine

    w = make(tmp_path)
    first, second = ready(w, 2)
    first.inputs["design_uses"] = [
        {"shot_id": "0", "clip": {"source": "card"}, "clip_ref": "c@1", "use_id": "u"}
    ]
    rule = {
        "id": "a",
        "version": 1,
        "scope": "global",
        "selector": "*",
        "desired": "zoom",
        "target": "focus",
        "routing": "material_focus",
        "evidence": ["private"],
    }
    monkeypatch.setattr(memory, "catalog", lambda *_: [rule])
    asset = tmp_path / "img"
    asset.write_bytes(b"fake")
    monkeypatch.setattr(
        group_media,
        "list_assets",
        lambda root, group, plan: [{"src": "photo"}] if same_catalog or group == "0" else [],
    )
    monkeypatch.setattr(group_media, "asset_path", lambda *_: asset)
    monkeypatch.setattr(group_media, "record_picks", lambda *_: None)
    monkeypatch.setattr(
        "perihelion.render.freeform.render_scene", lambda root, task, *a, **kw: done(task)
    )
    requests = []

    def model(worker, folder, role, data, task):
        prompt, metrics = context_budget.pack("skill", data, **data.trimming)
        requests.append((json.loads(prompt[prompt.index("{") :]), metrics))
        return {"html": "ok"}

    for task in (first, second):
        studio_engine.render(w, tmp_path, task, None, model)
    (a, x), (b, y) = requests
    assert a["task"]["design_uses"] and not b["task"].get("design_uses")
    assert a["shot_preference_ids"] and a["preference_catalog"]
    if same_catalog:
        assert b["shot_preference_ids"] and a["preference_catalog"] == b["preference_catalog"]
    else:
        assert not b["shot_preference_ids"] and not b["preference_catalog"]
        assert "zoom" not in str(b)
    assert "private" not in str(a)
    assert (x["prefix_digest"] == y["prefix_digest"]) == same_catalog
    assert x["prompt_digest"] != y["prompt_digest"]
    rows = [
        dict(x, stage="producer", group_id="0"),
        dict(x, stage="repair", group_id="r", prefix_digest="other"),
        dict(y, stage="producer", group_id="1"),
    ]
    stats = analytics.context_stats(rows)
    assert stats["prefix_reuse"]["denominator"] == 1
    assert stats["prefix_reuse"]["numerator"] == int(same_catalog)
    record = {
        "context": stats,
        "context_samples": [r["context_bytes"] for r in rows],
        "summary": {"reviews": {}},
        "memory": {},
        "search": {},
        "issues": [],
        "stages": [],
        "durations": [],
    }
    aggregate = analytics.aggregate([record, record])["context"]
    assert aggregate["prefix_reuse"]["denominator"] == 2 and aggregate["context_bytes"]["n"] == 6
