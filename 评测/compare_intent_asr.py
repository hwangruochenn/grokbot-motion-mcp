"""Compare intent + source ASR with the existing intent + actions vectors."""

import argparse
import csv
import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
import numpy as np

from perihelion.config import get_settings
from perihelion.embedding_pilot import encode_cards
from perihelion.ingest import build_utterance_text, normalize_zh_text
from perihelion.schemas import ChoreographyCard


EVAL_DIR = Path(__file__).resolve().parent
UNKNOWN = {None, "unjudged", "undecided"}


def rank_rows(vectors, queries, card_ids, labels):
    if not np.isfinite(vectors).all() or not np.isfinite(queries).all():
        raise ValueError("Non-finite embedding values")
    if np.any(np.linalg.norm(vectors, axis=1) == 0) or np.any(np.linalg.norm(queries, axis=1) == 0):
        raise ValueError("Cannot rank zero vectors")
    scores = (queries @ vectors.T) / (
        np.linalg.norm(queries, axis=1)[:, None] * np.linalg.norm(vectors, axis=1)
    )
    rows = {}
    for (qid, label), query_scores in zip(labels.items(), scores, strict=True):
        rows[qid] = [
            (card_ids[i], float(query_scores[i]), label.get(card_ids[i], "unjudged"))
            for i in np.argsort(-query_scores, kind="stable")
        ]
    return rows


def print_summary(name, rankings, scored, positives):
    for k in (1, 3, 5, 10):
        confirmed = 0
        unresolved = 0
        for qid in scored:
            top = rankings[qid][:k]
            if any(uid in positives[qid] for uid, _, _ in top):
                confirmed += 1
            elif any(label in UNKNOWN for _, _, label in top):
                unresolved += 1
        print(f"{name} Top {k}: {confirmed}/{len(scored)} confirmed; {unresolved} unresolved")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()

    answer = json.loads(args.answers.read_bytes())
    answers = {row["query_id"]: row for row in answer["queries"]}
    excluded = set(answer["retired_card_uids"])
    query_manifest = EVAL_DIR / "perihelion-reviewed-queries-15.json"
    query_bytes = query_manifest.read_bytes()
    with (
        np.load(EVAL_DIR / "text-embedding-v4-100-cards.npz", allow_pickle=False) as action_data,
        np.load(EVAL_DIR / "text-embedding-v4-15-query-hints.npz", allow_pickle=False) as query_data,
    ):
        if (
            action_data["model_id"] != query_data["model_id"]
            or action_data["manifest_sha256"] != query_data["card_manifest_sha256"]
            or str(query_data["manifest_sha256"]) != hashlib.sha256(query_bytes).hexdigest()
        ):
            raise ValueError("Yesterday's vector files and manifests do not match")
        keep = [i for i, uid in enumerate(action_data["card_uids"]) if uid not in excluded]
        card_ids = action_data["card_uids"][keep].tolist()
        action_vectors = action_data["vectors"][keep]
        query_vectors = query_data["vectors"]
        qids = query_data["query_ids"].tolist()
        model = str(action_data["model_id"])

    queries = json.loads(query_bytes)
    if qids != [row["query_id"] for row in queries] or set(qids) != set(answers):
        raise ValueError("Query not aligned with yesterday's vectors and answers")
    for query in queries:
        original = answers[query["query_id"]]
        if any(query[key] != original[key] for key in ("asr_text", "discourse_hint", "discourse_tag")):
            raise ValueError(f"Question differs from yesterday's answers: {query['query_id']}")

    settings = get_settings()
    with sqlite3.connect(settings.db_path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        source = dict(db.execute("SELECT card_uid, card_json FROM cards"))
    old_cards = json.loads((EVAL_DIR / "perihelion-intent-actions-100-cards.json").read_bytes())
    old_intents = {row["card_uid"]: row["embedding_text"].partition("\n")[0] for row in old_cards}
    manifest = []
    for uid in card_ids:
        card = ChoreographyCard.model_validate_json(source[uid])
        intent_line = f"编排意图：{card.intent}"
        asr = build_utterance_text(card)
        if intent_line != old_intents[uid] or not asr.strip():
            raise ValueError(f"Changed intent or missing source ASR for {uid}")
        manifest.append({"card_uid": uid, "embedding_text": f"{intent_line}\n原视频口播：\n{asr}"})

    output = EVAL_DIR / "intent-asr-ab"
    output.mkdir(exist_ok=True)
    manifest_path = output / "perihelion-intent-asr-99-cards.json"
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    texts = [normalize_zh_text(item["embedding_text"]).strip() for item in manifest]
    if any(len(text) > 2000 for text in texts):
        raise ValueError("An embedding input would be truncated")

    labels = {
        qid: {c["card_uid"]: c["judgment"] for c in answers[qid]["candidates"]}
        for qid in qids
    }
    positives = {qid: set(answers[qid]["positive_card_uids"]) for qid in qids}
    scored = [qid for qid in qids if answers[qid]["human_outcome"] != "unreviewed"]
    baseline = rank_rows(action_vectors, query_vectors, card_ids, labels)
    print(f"{len(card_ids)} shared cards, {len(qids)} shared queries, {len(scored)} reviewed queries")
    print_summary("intent + action", baseline, scored, positives)
    if args.baseline_only:
        return

    if settings.embed_model != model or settings.embed_dim != action_vectors.shape[1]:
        raise ValueError("Configured model/dimensions do not match the baseline")
    try:
        asr_vectors, _, _ = encode_cards(texts, "configured", settings.embed_batch_size, output)
    except httpx.RequestError as exc:
        raise SystemExit(f"Embedding API connection failed: {type(exc).__name__}: {exc}") from None
    if asr_vectors.shape != action_vectors.shape:
        raise ValueError(f"Unexpected ASR vector shape: {asr_vectors.shape}")
    experiment = rank_rows(asr_vectors, query_vectors, card_ids, labels)
    with NamedTemporaryFile(dir=output, delete=False) as temp:
        np.savez_compressed(
            temp,
            vectors=asr_vectors,
            card_uids=card_ids,
            model_id=model,
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        )
    Path(temp.name).replace(output / "text-embedding-v4-intent-asr-99-cards.npz")
    with (output / "perihelion-intent-action-vs-asr-ranks.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as stream:
        writer = csv.writer(stream)
        writer.writerow(("query_id", "representation", "rank", "card_uid", "cosine", "judgment"))
        for name, rankings in (("intent+action", baseline), ("intent+asr", experiment)):
            for qid, ranking in rankings.items():
                for rank, row in enumerate(ranking, 1):
                    writer.writerow((qid, name, rank, *row))
    print_summary("intent + original ASR", experiment, scored, positives)


if __name__ == "__main__":
    main()
