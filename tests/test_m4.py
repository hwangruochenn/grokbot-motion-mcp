import json
from types import SimpleNamespace

import httpx
import pytest

from perihelion.card_retrieval import RetrievalResults
from perihelion.config import Settings
from perihelion.m4 import Options, Query, compare, prepare, rank
from perihelion.m4.__main__ import main
from perihelion.projects.intent import IntentSegment


def query(**options):
    return Query(
        utterance="四个工具合为一个平台",
        duration_sec=3,
        retrieval_hints={
            "semantic_hint": "统一整合",
            "structure_hint": "新增主体",
            "beat_hints": [
                {"beat_ids": ["B1"], "hint": "并列"},
                {"beat_ids": ["B2"], "hint": "整合"},
            ],
        },
        **options,
    )


def retriever():
    def hit(uid, channel):
        return {
            "card_uid": uid,
            "content_hash": uid + "v1",
            "score": 0.9,
            "matched_text": uid + channel,
            "channel": channel,
        }

    def card(uid, content_hash):
        assert content_hash == uid + "v1"
        duration = 24 if uid == "L" else 3
        return SimpleNamespace(
            start=10,
            end=10 + duration,
            duration=duration,
            actions=[
                SimpleNamespace(action="展示", cue="四个"),
                SimpleNamespace(action="汇聚", cue="合为"),
            ],
            materials=["1", "2"] if uid == "L" else [],
        )

    fragment = dict(
        **hit("L", "beat"), beat_id="L1", action_indices=[1], source_start_sec=11, source_end_sec=12
    )
    hits = RetrievalResults(
        semantic=[hit(u, "semantic") for u in "ABL"],
        structure=[hit(u, "structure") for u in "BLA"],
        beats=[{"query_beat_ids": [b], "hits": [fragment]} for b in ["B1", "B2"]],
    )
    return SimpleNamespace(search_hints=lambda *a, **kw: hits, get_card=card, profile_version="v1")


def settings():
    return Settings(
        _env_file=None, embed_api_key="mock", intent_api_key="mock", intent_model="other"
    )


def test_segment_adapter():
    segment = IntentSegment(
        subtitles=[{"id": "s1", "start_ms": 0, "end_ms": 3000, "text": "原文"}],
        retrieval_hints={"semantic_hint": "a", "structure_hint": "b", "beat_hints": []},
        boundary_reason="test",
        route_query={"asr_text": "原文", "duration_sec": 3},
    )
    assert Query.from_segment(segment).duration_sec == 3
    segment.retrieval_hints = None
    with pytest.raises(ValueError):
        Query.from_segment(segment)


def test_fusion_preserves_evidence():
    snapshot = prepare(query(), retriever())
    first, second, partial, last = snapshot.candidates
    assert first.card_uid == "B"
    assert first.rrf == pytest.approx(1 / 62 + 1 / 61)
    assert second.ranks == {"semantic": 1, "structure": 3}
    assert last.duration_factor == 0.25
    assert partial.query_beat_ids == [["B1"], ["B2"]]
    assert partial.action_indices == [1] and partial.rrf is None
    assert partial.document["actions"] == [{"index": 1, "action": "汇聚", "cue": "合为"}]
    assert partial.duration_factor == 1
    assert rank(snapshot, "baseline").top == ["C01", "C02", "C03"]


def test_weights_limits_and_exclusions():
    opts = Options(semantic_weight=10, rrf_k=5, pool_size=2, partial_slots=0)
    assert [i.card_uid for i in prepare(query(), retriever(), opts).candidates] == ["A", "B"]
    snapshot = prepare(query(max_materials=1, exclude_card_prefixes=["B"]), retriever())
    assert [(c.card_uid, c.mode) for c in snapshot.candidates] == [("A", "full"), ("L", "partial")]
    assert snapshot.excluded == {"L:full": "material_limit", "B": "excluded_source"}
    assert len(prepare(query(), retriever(), Options(pool_size=1)).candidates) == 1


def test_empty_pool_without_api():
    snapshot = prepare(query(exclude_card_prefixes=["A", "B", "L"]), retriever())
    assert all(r.status == "empty" and not r.top for r in compare(snapshot))


def response(decisions):
    return httpx.Response(
        200,
        json={
            "choices": [{"message": {"content": json.dumps({"ranking": decisions})}}],
            "usage": {"total_tokens": 123},
        },
    )


def test_compare_identical_inputs_and_ordering():
    sent = []

    def handle(request):
        data = json.loads(request.content)
        if data["model"] == "qwen3-rerank":
            sent.append(
                (
                    json.loads(data["input"]["query"]),
                    [json.loads(d) for d in data["input"]["documents"]],
                )
            )
            return httpx.Response(
                200,
                json={
                    "output": {
                        "results": [
                            {"index": i, "relevance_score": i / 4} for i in reversed(range(4))
                        ]
                    }
                },
            )
        assert data["model"] == "qwen-plus"
        assert data["response_format"]["json_schema"]["strict"]
        payload = json.loads(data["messages"][1]["content"])
        assert (payload["query"], payload["documents"]) == sent[0]
        return response(
            [
                {"id": d["id"], "usable": i == 2, "action_indices": [1], "reason": "测试"}
                for i, d in reversed(list(enumerate(payload["documents"])))
            ]
        )

    baseline, specialist, llm = compare(
        prepare(query(), retriever()), settings=settings(), transport=httpx.MockTransport(handle)
    )
    assert baseline.top[0] == "C01" and specialist.top[0] == "C04"
    assert specialist.scores["C04"] == 0.75 and llm.top == ["C03"]
    assert llm.usage["total_tokens"] == 123


@pytest.mark.parametrize("bad", ["missing", "duplicate", "unknown", "action", "timeout", "http"])
def test_fallback_for_failed_or_untrusted_responses(bad):
    def handle(request):
        if bad == "timeout":
            raise httpx.ReadTimeout("private")
        if bad == "http":
            return httpx.Response(429, text="private")
        ids = ["C01", "C02", "C03", "C04"]
        if bad == "missing":
            ids.pop()
        if bad == "duplicate":
            ids[-1] = "C01"
        if bad == "unknown":
            ids[-1] = "C12"
        return response(
            [
                {
                    "id": i,
                    "usable": True,
                    "action_indices": [99 if bad == "action" else 1],
                    "reason": "x",
                }
                for i in ids
            ]
        )

    baseline, specialist, llm = compare(
        prepare(query(), retriever()), settings=settings(), transport=httpx.MockTransport(handle)
    )
    for result in [specialist, llm]:
        assert result.status == "fallback" and result.top == baseline.top
        assert "private" not in result.model_dump_json()


def test_cli_replay_without_index(tmp_path, monkeypatch):
    source = tmp_path / "query.json"
    output = tmp_path / "report.json"
    replay = tmp_path / "replay.json"
    source.write_text(query().model_dump_json(), encoding="utf8")
    monkeypatch.setattr("perihelion.m4.__main__.open_retriever", lambda **kw: retriever())
    main(["--query", str(source), "--output", str(output)])
    monkeypatch.setattr("perihelion.m4.__main__.open_retriever", None)
    main(["--replay", str(output), "--output", str(replay)])
    assert json.loads(output.read_text(encoding="utf8")) == json.loads(
        replay.read_text(encoding="utf8")
    )
