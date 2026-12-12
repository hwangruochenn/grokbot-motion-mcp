"""Evaluate Qwen reranking on a frozen Perihelion cosine candidate list."""

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx

from perihelion.config import PROJECT_ROOT, get_settings

PILOT_DIR = PROJECT_ROOT / "评测"
MODEL = "qwen3-rerank"
INSTRUCTION = (
    "Rank motion cards by how well their ordered visual actions express the spoken "
    "segment's logical relationship after replacing the subject matter. Consider the "
    "roles of the objects, their changes and the final state. For a demonstration, "
    "check that an operation and its visible result can be shown. Ignore topic and style alone."
)
MOTION_REUSE_INSTRUCTION = (
    "Rank motion cards for cross-topic reuse in the new spoken segment. Identify the "
    "key beats from the transcript and its discourse hint. Prefer cards whose described "
    "visual actions, after replacing text, images, or objects, depict the key changes "
    "and outcome in the required order. A card that clearly depicts one key beat is "
    "useful and should outrank cards that match only the topic or visual style. "
    "Base the ranking on the visual actions explicitly documented for each card."
)
POSITIVE = {"adapt", "partial_adapt"}
UNKNOWN = {"unjudged", "undecided"}
CUTOFFS = (1, 3, 4, 5)


@dataclass(frozen=True)
class Candidate:
    uid: str
    rank: int
    label: str


def load_inputs(
    ranks: Path,
    queries: Path,
    cards: Path,
    *,
    representation: str | None = None,
    include_asr: bool = False,
):
    with ranks.open(encoding="utf-8-sig", newline="") as stream:
        groups = defaultdict(list)
        reader = csv.DictReader(stream)
        has_representation = "representation" in (reader.fieldnames or ())
        if has_representation and representation is None:
            raise ValueError("Select a representation when using the comparison CSV")
        if not has_representation and representation is not None:
            raise ValueError("The ranking CSV has no representation column")
        label_column = "judgment" if has_representation else "final_answer_label"
        for row in reader:
            if representation is not None and row["representation"] != representation:
                continue
            groups[row["query_id"]].append(
                Candidate(row["card_uid"], int(row["rank"]), row[label_column])
            )
    query_rows = json.loads(queries.read_text(encoding="utf-8-sig"))
    hints = {q["query_id"]: q["discourse_hint"].strip() for q in query_rows}
    if not groups or set(groups) != set(hints) or len(hints) != len(query_rows):
        raise ValueError("Query IDs must be unique and match the rankings")
    required = set()
    for qid, group in groups.items():
        group.sort(key=lambda c: c.rank)
        ids = {c.uid for c in group}
        if (
            not hints[qid]
            or len(ids) != len(group)
            or [c.rank for c in group] != list(range(1, len(group) + 1))
        ):
            raise ValueError(f"Invalid hint, duplicate UID or incomplete ranks for {qid}")
        required.update(ids)
    manifest = json.loads(cards.read_text(encoding="utf-8-sig"))
    docs = {row["card_uid"]: row["embedding_text"] for row in manifest}
    if len(docs) != len(manifest) or any(not text.strip() for text in docs.values()):
        raise ValueError("Duplicate UIDs or empty documents in card manifest")
    if missing := required.difference(docs):
        raise ValueError(f"Missing {len(missing)} candidate cards in {cards}: {min(missing)}")
    if include_asr:
        for row in query_rows:
            qid = row["query_id"]
            asr = row.get("asr_text", "").strip()
            if not asr:
                raise ValueError(f"Missing spoken transcript for {qid}")
            hints[qid] = f"新口播原文：{asr}\n表达结构：{hints[qid]}"
    return groups, hints, docs


def score_candidates(
    client: httpx.Client,
    endpoint: str,
    hint: str,
    docs: list[str],
    *,
    instruction: str = INSTRUCTION,
):
    response = client.post(
        endpoint,
        json={
            "model": MODEL,
            "input": {"query": hint, "documents": docs},
            "parameters": {"instruct": instruction, "top_n": len(docs)},
        },
    )
    response.raise_for_status()
    results = response.json()["output"]["results"]
    scores = {}
    for row in results:
        index, score = row["index"], row["relevance_score"]
        if type(index) is not int or index in scores or not math.isfinite(score):
            raise ValueError("Invalid document index or score in rerank response")
        scores[index] = float(score)
    if set(scores) != set(range(len(docs))):
        raise ValueError("Reranker did not score the complete candidate pool")
    return [scores[i] for i in range(len(docs))]


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
    Path(stream.name).replace(path)


def evaluate(
    groups,
    hints,
    docs,
    pool_size: int,
    scorer: Callable | None,
    cache: Path,
    *,
    instruction: str = INSTRUCTION,
):
    queries = []
    top1_changes = []
    for qid, group in groups.items():
        if pool_size > len(group):
            raise ValueError(f"{qid} contains only {len(group)} candidates")
        candidates = group[:pool_size]
        texts = [docs[c.uid] for c in candidates]
        scores = None
        if scorer is not None:
            request = [MODEL, instruction, hints[qid], texts]
            digest = hashlib.sha256(json.dumps(request, ensure_ascii=False).encode()).hexdigest()
            path = cache / f"{digest}.json"
            if path.exists():
                scores = json.loads(path.read_text(encoding="utf-8"))
            else:
                scores = scorer(hints[qid], texts)
                write_json(path, scores)
            if len(scores) != len(candidates) or not all(math.isfinite(s) for s in scores):
                raise ValueError(f"Invalid cached scores for {qid}")
        order = list(range(len(candidates)))
        if scores is not None:
            order.sort(key=lambda i: -scores[i])  # Stable cosine order for tied model scores.
        reviewed = any(c.label not in UNKNOWN for c in group)
        if reviewed and order[0] != 0:
            before, after = candidates[0], candidates[order[0]]
            top1_changes.append(
                {
                    "query_id": qid,
                    "before": {"card_uid": before.uid, "label": before.label},
                    "after": {"card_uid": after.uid, "label": after.label},
                }
            )
        queries.append(
            {
                "query_id": qid,
                "hint": hints[qid],
                "reviewed": reviewed,
                "top3_card_uids": [candidates[i].uid for i in order[:3]],
                "ranking": [
                    {
                        "card_uid": candidates[i].uid,
                        "cosine_rank": candidates[i].rank,
                        "score": scores[i] if scores is not None else None,
                        "label": candidates[i].label,
                    }
                    for i in order
                ],
            }
        )
    metrics = {}
    for method in ["cosine", "qwen"] if scorer is not None else ["cosine"]:
        judged = [q for q in queries if q["reviewed"]]
        rankings = [q["ranking"] for q in judged]
        if method == "cosine":
            rankings = [sorted(rows, key=lambda r: r["cosine_rank"]) for rows in rankings]
        metrics[method] = {
            "reviewed": len(judged),
            "known_hits": {
                k: sum(any(r["label"] in POSITIVE for r in rows[:k]) for rows in rankings)
                for k in CUTOFFS
            },
            "adapt_hits": {
                k: sum(any(r["label"] == "adapt" for r in rows[:k]) for rows in rankings)
                for k in CUTOFFS
            },
            "unresolved_queries": {
                k: sum(
                    not any(r["label"] in POSITIVE for r in rows[:k])
                    and any(r["label"] in UNKNOWN for r in rows[:k])
                    for rows in rankings
                )
                for k in CUTOFFS
            },
            "unknown_slots": {
                k: sum(r["label"] in UNKNOWN for rows in rankings for r in rows[:k])
                for k in CUTOFFS
            },
        }
    return {
        "model": MODEL if scorer else None,
        "instruction": instruction if scorer else None,
        "pool_size": pool_size,
        "metrics": metrics,
        "top1_changes": top1_changes,
        "queries": queries,
    }


def main(argv=None):
    settings = get_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ranks", type=Path, default=PILOT_DIR / "perihelion-offline-cosine-ranks.csv"
    )
    parser.add_argument(
        "--queries", type=Path, default=PILOT_DIR / "perihelion-reviewed-queries-15.json"
    )
    parser.add_argument(
        "--cards", type=Path, default=PILOT_DIR / "perihelion-intent-actions-100-cards.json"
    )
    parser.add_argument("--pool-size", type=int, default=10)
    parser.add_argument("--representation", choices=("intent+action", "intent+asr"))
    parser.add_argument(
        "--motion-reuse",
        action="store_true",
        help="Use the spoken transcript, discourse hint, and cross-topic reuse instruction",
    )
    parser.add_argument(
        "--baseline-only", action="store_true", help="Validate inputs without API calls"
    )
    parser.add_argument("--output-dir", type=Path, default=PILOT_DIR / "rerank-results")
    parser.add_argument("--endpoint", help="DashScope native text rerank URL for the key's region")
    args = parser.parse_args(argv)
    if args.pool_size < max(CUTOFFS):
        parser.error("--pool-size must be at least 5")
    groups, hints, docs = load_inputs(
        args.ranks,
        args.queries,
        args.cards,
        representation=args.representation,
        include_asr=args.motion_reuse,
    )
    instruction = MOTION_REUSE_INSTRUCTION if args.motion_reuse else INSTRUCTION
    cache = args.output_dir / "cache"
    if args.baseline_only:
        report = evaluate(groups, hints, docs, args.pool_size, None, cache, instruction=instruction)
    else:
        if not settings.embed_api_key:
            parser.error("Set PERIHELION_EMBED_API_KEY for DashScope")
        base = urlsplit(settings.embed_base_url)
        endpoint = args.endpoint or (
            f"https://{base.netloc}/api/v1/services/rerank/text-rerank/text-rerank"
        )
        with httpx.Client(
            timeout=60,
            headers={
                "Authorization": f"Bearer {settings.embed_api_key}",
            },
        ) as client:
            try:
                report = evaluate(
                    groups,
                    hints,
                    docs,
                    args.pool_size,
                    lambda hint, texts: score_candidates(
                        client, endpoint, hint, texts, instruction=instruction
                    ),
                    cache / hashlib.sha256(endpoint.encode()).hexdigest()[:16],
                    instruction=instruction,
                )
            except httpx.RequestError as exc:
                parser.exit(1, f"Rerank request failed: {type(exc).__name__}: {exc}\n")
    name = report["model"] or "cosine"
    report["rank_file"] = args.ranks.name
    report["rank_file_sha256"] = hashlib.sha256(args.ranks.read_bytes()).hexdigest()
    report["card_file_sha256"] = hashlib.sha256(args.cards.read_bytes()).hexdigest()
    report["query_file_sha256"] = hashlib.sha256(args.queries.read_bytes()).hexdigest()
    report["representation"] = args.representation
    report["query_mode"] = "asr+hint" if args.motion_reuse else "hint"
    path = args.output_dir / f"{args.ranks.stem}-{name}-pool{args.pool_size}.json"
    write_json(path, report)
    print(json.dumps(report["metrics"], indent=2))
    print(path)


if __name__ == "__main__":
    main()
