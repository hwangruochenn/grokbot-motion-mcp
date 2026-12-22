"""Frozen synthetic rankings and unit vectors. No embedder or remote reranker."""

from types import SimpleNamespace

import numpy as np

from ..m4 import pool
from ..runtime import clip_search as clips
from .metrics import metric
from .retrieval_bench import score


def summarize(rows):
    methods = {}
    for name in dict.fromkeys(r["method"] for r in rows):
        group = [r for r in rows if r["method"] == name]
        metrics = {}
        for key in group[0]["scores"]:
            values = [r["scores"][key] for r in group if r["scores"][key] is not None]
            metrics[key] = metric(sum(values), len(values), len(values))
        methods[name] = {"metrics": metrics}
    return {"rows": rows, "methods": methods}


class Frozen:
    profile_version = "fixture"

    def __init__(self, order):
        def hit(i, channel):
            return {
                "card_uid": str(i),
                "content_hash": "fixed",
                "matched_text": str(i),
                "channel": channel,
                "score": 1 / i,
            }

        self.results = pool.RetrievalResults(
            semantic=[hit(i, "semantic") for i in range(1, 11)],
            structure=[hit(int(i, 16), "structure") for i in order],
            beats=[
                {
                    "query_beat_ids": ["b"],
                    "hits": [
                        dict(
                            hit(i, "beat"),
                            beat_id="L1",
                            action_indices=[0],
                            source_start_sec=0,
                            source_end_sec=1,
                        )
                        for i in range(11, 16)
                    ],
                }
            ],
        )

    def search_hints(self, *args, **kwargs):
        return self.results

    def get_card(self, *args):
        return SimpleNamespace(
            start=0,
            end=2,
            duration=2,
            materials=[],
            actions=[
                SimpleNamespace(action="enter", cue="start"),
                SimpleNamespace(action="exit", cue="end"),
            ],
        )


def quota():
    rows = []
    # Gold IDs 1..10 are full cards, 11..15 local beats.
    for name, order, gold in [
        ("comparison", "213456789a", [1]),
        ("steps", "312456789a", [3]),
        ("summary", "123456789a", [3]),
        ("layout", "123456789a", [6]),
        ("transition", "123456789a", [11]),
        ("highlight", "231456789a", [11]),
        ("exit", "123456789a", [13]),
        ("entrance", "123456789a", [15]),
        ("mixed", "123456789a", [9, 12]),
        ("overview", "213456789a", [2, 11]),
    ]:
        query = pool.Query(
            utterance=name,
            retrieval_hints={"semantic_hint": name, "structure_hint": name, "beat_hints": []},
        )
        labels = ["adapt" if i <= 10 else "partial_adapt" for i in range(1, 16)]
        labels = [v if i in gold else "rejected" for i, v in enumerate(labels, 1)]
        for slots in (0, 2, 3, 5):
            snapshot = pool.prepare(
                query, Frozen(order), pool.Options(partial_slots=slots, pool_size=10)
            )
            ids = [int(c.card_uid) for c in snapshot.candidates]
            m = score([i - 1 for i in ids], labels)
            scores = {
                "Full-Hit@1": int(ids[0] in gold),
                "Full-Hit@3": int(any(i <= 10 and i in gold for i in ids[:3])),
                "Any-Hit@3": m["Hit@3"],
                "Pool-NDCG@3": m["Pool-NDCG@3"],
                "Any-Hit@10": int(bool(set(ids) & set(gold))),
                "Full-Hit@10": int(any(i <= 10 and i in gold for i in ids)),
            }
            rows.append(
                {"id": name, "method": str(slots), "order": ids, "gold": gold, "scores": scores}
            )
    return summarize(rows)


def clip():
    names = ["标题揭示", "卡片翻转", "地图路线", "条形图", "分步流程", "局部高亮"]
    docs = [({}, (), clips._terms(name), set(), None) for name in names]
    rows = []
    prototypes = np.eye(len(names))
    for text, gold, views, noise in [
        ("2025年3月1日 标题揭示", 0, [0, 0, 3], True),
        ("v2.1 和 v3.2 卡片翻转", 1, [3, 1, 1], True),
        ("2024年12月31日 旅途", 2, [2, 3, 2], True),
        ("GPT-4.1 与 GPT-5.2 发布", 0, [3, 0, 3], True),
        ("耗时从2秒到5秒", 3, [3, 3, 1], False),
        ("条形图展示销量", 3, [3, 4, 3], False),
        ("先后展开任务", 4, [4, 1, 4], False),
        ("地图路线局部高亮", 5, [5, 2, 5], False),
        ("卡片翻转展示分步流程", 4, [1, 4, 1], False),
        ("沿线行进", 2, [0, 2, 2], False),
    ]:
        segment = {"text": text}
        sim = prototypes @ prototypes[views].T
        for method, ch in [
            ("Lexical", None),
            ("Intent", 0),
            ("Visual", 1),
            ("Motion", 2),
            ("RRF", None),
        ]:
            order, _ = clips.rank_local(
                docs,
                segment,
                clips.query_views(segment),
                None if method == "Lexical" else sim,
                channel=ch,
            )
            rr = 1 / (1 + order.index(gold)) if gold in order[:3] else 0
            scores = {
                "Hit@1": int(rr == 1),
                "Hit@3": int(rr > 0),
                "MRR@3": rr,
                "Chart-block": int(not clips.quantitative(text) and 3 not in order)
                if noise
                else None,
            }
            rows.append(
                {"id": text, "method": method, "gold": gold, "order": order, "scores": scores}
            )
    return summarize(rows)
