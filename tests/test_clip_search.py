from types import SimpleNamespace

from perihelion.runtime import clip_search as cs


def catalog():
    return {"card": {"clips": [
        {"start": 0, "end": 2000, "facets": ["视觉"], "note": "同尺度条形图逐行对比"},
        {"start": 2000, "end": 4000, "facets": ["运动"], "note": "鼠标操作"},
        {"start": 4000, "end": 6000, "facets": ["布局"], "note": "双窗展示"},
    ]}}


def test_metadata_is_not_evidence(monkeypatch):
    monkeypatch.setattr("perihelion.runtime.learning.beats", lambda k: [])
    s = {"segment_id": "q", "text": "12月14日发布 GPT-6.1。", "frame": {
        "discourse_tag":"contrast", "entities":[{"id":"b123","time":456}]}}
    assert not cs.search(catalog(), [s])[0]
    assert cs.quantitative("分别为17倍和26倍")
    assert cs.quantitative("比较三台电脑的续航")
    assert not cs.quantitative("S12 在 12月14日发布了 GPT-6.1")


def test_fusion_cache_rerank_and_failure(tmp_path, monkeypatch):
    monkeypatch.setattr("perihelion.runtime.learning.beats", lambda k: [])
    cfg = SimpleNamespace(embed_model="test", embed_base_url="test", embed_dim=2)
    seen = []
    class Encoder:
        dim = 2
        def embed_batch(self, texts):
            seen.extend(texts)
            return [[1, 0] for _ in texts]

    def run():
        return cs.search(catalog(), [{"segment_id": "s", "text": "鼠标操作"}],
                         owner=tmp_path, cfg=cfg, embedder=Encoder())

    monkeypatch.setattr(cs, "rerank", lambda cfg,q,docs: [0.1,0.9])
    hits, trace = run()
    assert [c["start"] for c in hits["s"]] == [4000,2000]
    assert set(cs.CHANNELS) <= trace["s"]["clips"][0]["scores"].keys()
    assert {t.split("：")[0] for t in seen} == set(cs.CHANNELS)
    seen.clear()
    assert run()[0] == hits and not seen
    def fail(*args):
        raise ValueError("failed")
    monkeypatch.setattr(cs, "rerank", fail)
    assert run()[1]["s"]["error"] == "ValueError"
    monkeypatch.setattr(cs, "embeddings", fail)
    hits, trace = run()
    assert hits["s"][0]["start"] == 2000
    assert trace["s"]["mode"] == "本地匹配"
