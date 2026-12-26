"""Rank confirmed editing preferences inside the caller's authorized scope."""

import re
from collections import Counter
from math import log

import numpy as np

from . import clip_search, memory


def terms(text):
    # Preserve numeric labels and English identifiers. Chinese has no word spaces.
    for part in re.findall(r"[一-鿿]+|[a-z0-9]+(?:[.][0-9]+)?%?", text.lower()):
        if len(part) > 1 and "一" <= part[0] <= "鿿":
            yield from (part[i : i + 2] for i in range(len(part) - 1))
        else:
            yield part


def bm25(query, documents):
    counts = [Counter(terms(d)) for d in documents]
    n = len(counts)
    average = sum(c.total() for c in counts) / n or 1
    df = Counter(t for c in counts for t in c)
    keys = set(terms(query))
    scores = []
    for c in counts:
        norm = 1.2 * (0.25 + 0.75 * c.total() / average)
        scores.append(
            sum(
                log((n + 1) / (df[t] + 0.5)) * c[t] * 2.2 / (c[t] + norm)
                for t in sorted(keys.intersection(c))
            )
        )
    return scores


def query_text(case):
    ctx = case["context"]
    seg = ctx.get("segment") or {}
    # Group assets are only possibilities. Never use their filenames as proof
    # that a particular shot needs the corresponding visual treatment.
    return " ".join(
        str(v)
        for v in (
            ctx.get("group_instruction"),
            ctx.get("project_instruction"),
            ctx.get("material_instruction"),
            case["match"].get("text"),
            seg.get("visual_hint"),
            seg.get("motion_hint"),
            ctx.get("narration"),
        )
        if v
    ).strip()


def pinned_rule(row):
    if "tier" in row:
        return row["tier"] == "core"
    return row["scope"] in memory.PINNED


def rank(owner, cfg, cases, pools, *, embedder=None, archive_only=False):
    """One embedding batch across shots. Return traceable selections by candidate ID."""
    queries = {sid: query_text(cases[sid]) for sid in pools}
    docs = {
        key: " ".join(filter(None, [row.get("problem"), row["condition"]])) or str(row["desired"])
        for rows in pools.values()
        for key, row in rows
        if not pinned_rule(row)
    }
    texts = list(dict.fromkeys(x for x in [*docs.values(), *queries.values()] if x))
    vectors, error = {}, None
    if not archive_only and docs and any(queries.values()):
        try:
            matrix = clip_search.embeddings(
                owner, cfg, texts, embedder, cache_name="memory_vectors.db"
            )
            if not np.isfinite(matrix).all():
                raise ValueError("invalid cached embedding")
            vectors = dict(zip(texts, matrix, strict=True))
        except Exception as exc:  # noqa: BLE001 - optional provider failures fall back to local ranking
            error = type(exc).__name__
    trace = {}
    for sid, pool in pools.items():
        pinned = [k for k, r in pool if pinned_rule(r)]
        rows = {k: r for k, r in pool if k not in pinned}
        match = cases[sid]["match"]
        topics = set(match.get("topics", ()))
        targets = set(match.get("action_targets", ()))
        query = queries[sid]
        channels = {"lexical": {}, "condition": {}, "editing": {}}
        if rows:
            lexical = bm25(
                query,
                [f"{r.get('problem', '')} {r['condition']} {r['desired']}" for r in rows.values()],
            )
            for (key, r), score in zip(rows.items(), lexical, strict=True):
                channels["lexical"][key] = score
                channels["editing"][key] = len(topics.intersection(r.get("topics", ()))) + int(
                    r["target"] in targets
                )
                if query and vectors and docs[key]:
                    channels["condition"][key] = float(vectors[query] @ vectors[docs[key]])
        # Reciprocal rank fusion with shared ranks for ties. Missing signals cast no vote.
        fused = Counter()
        for scores in channels.values():
            last = None
            position = 0
            for i, (key, value) in enumerate(sorted(scores.items(), key=lambda x: -x[1]), 1):
                if value <= 0:
                    break
                if value != last:
                    position, last = i, value
                fused[key] += 1 / (10 + position)

        def order(k, fused=fused, rows=rows):
            return (-fused[k], memory.rule_key(rows[k]))

        # A shot can need a chart, a caption and a timed reveal simultaneously.
        # Reserve coverage before spending the rest of the budget on near duplicates.
        ranked = sorted(fused, key=order)
        covered = {t for k, r in pool if k in pinned for t in r.get("topics", ())}
        chosen = []
        for key in ranked:
            hit = topics.intersection(rows[key].get("topics", ()))
            if hit - covered:
                chosen.append(key)
                covered.update(hit)
        chosen.extend(k for k in ranked if k not in chosen)
        if not chosen and not archive_only:
            # No usable signal: let the downstream agent see the eligible defaults.
            chosen = sorted((k for k, r in rows.items() if r.get("tier") != "archive"), key=order)
        trace[sid] = {
            "pinned": pinned,
            "selected": pinned + chosen[: cfg.memory_top_k],
            "channels": channels,
            "fused": dict(fused),
            "vector_error": error,
            "model": cfg.embed_model if vectors else None,
        }
    return trace
