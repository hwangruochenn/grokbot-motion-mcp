from perihelion.evaluation.retrieval_bench import fuse, rerank, run, score


def test_frozen():
    methods = run()["methods"]
    assert methods["cosine"]["metrics"]["Hit@1"]["numerator"] == 11
    assert methods["qwen3"]["metrics"]["Hit@1"]["numerator"] == 9
    assert methods["fallback"]["metrics"]["Hit@3"] == methods["cosine"]["metrics"]["Hit@3"]
    assert score([0], ["unjudged"])["MRR@3"] is None
    assert rerank([1, 2], [1, 1]) == [1, 2]
    assert fuse([[0, 1], [1, 0]], weights=(1, 2)) == [1, 0]
