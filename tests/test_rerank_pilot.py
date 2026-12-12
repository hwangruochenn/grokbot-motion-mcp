import json

import httpx
import pytest

from perihelion.rerank_pilot import Candidate, evaluate, score_candidates


def test_rerank_fixed_pool_scores_once_and_tracks_partial_labels(tmp_path):
    calls = []
    docs = {str(i): f"action {i}" for i in range(6)}
    groups = {
        "q1": [
            Candidate(str(i), i + 1, label)
            for i, label in enumerate(
                [
                    "rejected",
                    "presenter_overlay",
                    "style_only",
                    "partial_adapt",
                    "unjudged",
                    "adapt",
                ]
            )
        ],
        "q2": [Candidate(str(i), i + 1, "unjudged") for i in range(6)],
    }

    def transport(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert payload["parameters"]["top_n"] == 5
        assert payload["input"]["documents"] == list(docs.values())[:5]
        return httpx.Response(
            200,
            json={
                "output": {
                    "results": [
                        {"index": i, "relevance_score": score}
                        for i, score in [(3, 0.95), (4, 0.8), (1, 0.4), (0, 0.4), (2, 0.2)]
                    ]
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:

        def scorer(hint, texts):
            return score_candidates(client, "https://example.test/rerank", hint, texts)

        args = groups, {"q1": "first", "q2": "second"}, docs, 5, scorer, tmp_path
        result = evaluate(*args)
        assert evaluate(*args) == result
    assert len(calls) == 2
    assert result["metrics"]["cosine"]["known_hits"] == {1: 0, 3: 0, 4: 1, 5: 1}
    assert result["metrics"]["qwen"]["known_hits"] == {1: 1, 3: 1, 4: 1, 5: 1}
    assert result["metrics"]["qwen"]["reviewed"] == 1
    assert result["metrics"]["qwen"]["unknown_slots"][3] == 1
    assert [r["card_uid"] for r in result["queries"][0]["ranking"]] == ["3", "4", "0", "1", "2"]


def test_incomplete_rerank_response_rejected():
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}}
                )
            )
        ) as client,
        pytest.raises(ValueError, match="complete candidate pool"),
    ):
        score_candidates(client, "https://example.test/rerank", "hint", ["a", "b"])
