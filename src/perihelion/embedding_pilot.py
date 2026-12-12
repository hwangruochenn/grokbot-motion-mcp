"""Export a fixed card sample and encode choreography text for model comparison."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from perihelion.config import get_settings
from perihelion.ingest import OpenAICompatibleEmbedder, normalize_zh_text
from perihelion.schemas import ChoreographyCard

QWEN_MODELS = {
    "0.6B": ("Qwen/Qwen3-Embedding-0.6B", 1024),
    "4B": ("Qwen/Qwen3-Embedding-4B", 2560),
    "8B": ("Qwen/Qwen3-Embedding-8B", 4096),
}


def sample_cards(db_path: Path, count: int) -> list[dict[str, str]]:
    by_video: dict[str, list[str]] = defaultdict(list)
    with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True) as conn:
        for uid, raw in conn.execute("SELECT card_uid, card_json FROM cards ORDER BY card_uid"):
            by_video[uid.rsplit(":", 1)[0]].append(raw)

    # Put one card per source video in the sample before selecting a second card.
    candidates = [
        (round_index, hashlib.sha256(f"{video_id}:{raw}".encode()).digest(), video_id, raw)
        for video_id, cards in by_video.items()
        for round_index, raw in enumerate(
            sorted(cards, key=lambda raw: hashlib.sha256(raw.encode()).digest())
        )
    ]
    if len(candidates) < count:
        raise ValueError(f"Database only contains {len(candidates)} cards, requested {count}")

    sample = []
    for _, _, video_id, raw in sorted(candidates)[:count]:
        card = ChoreographyCard.model_validate_json(raw)
        beats = sorted(card.actions, key=lambda beat: beat.clip_sec)
        actions = "\n".join(f"{i}. {beat.action}" for i, beat in enumerate(beats, start=1))
        sample.append(
            {
                "card_uid": card.card_uid,
                "video_id": video_id,
                "embedding_text": f"编排意图：{card.intent}\n画面动作（按时间顺序）：\n{actions}",
            }
        )
    return sample


def encode_cards(
    texts: Sequence[str],
    model: str,
    batch_size: int,
    output_dir: Path,
) -> tuple[np.ndarray, str, int]:
    if model == "configured":
        settings = get_settings()
        if not settings.embed_api_key.strip():
            raise ValueError("PERIHELION_EMBED_API_KEY is required for the configured API")
        embedder = OpenAICompatibleEmbedder(
            api_key=settings.embed_api_key.strip(),
            base_url=settings.embed_base_url,
            model=settings.embed_model,
            dim=settings.embed_dim,
            batch_size=min(batch_size, settings.embed_batch_size),
            cache_db_path=output_dir / "pilot_embed_cache.db",
        )
        return (
            np.asarray(embedder.embed_batch(texts), dtype=np.float32),
            settings.embed_model,
            settings.embed_dim,
        )

    from sentence_transformers import SentenceTransformer

    model_id, dim = QWEN_MODELS[model]
    embedder = SentenceTransformer(model_id, model_kwargs={"dtype": "auto"})
    vectors = embedder.encode(
        list(texts), batch_size=batch_size, normalize_embeddings=True, show_progress_bar=True
    )
    return np.asarray(vectors, dtype=np.float32), model_id, dim


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=get_settings().db_path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--model", choices=["sample", "configured", *QWEN_MODELS], default="sample")
    args = parser.parse_args(argv)
    if args.count < 1 or args.batch_size < 1:
        parser.error("--count and --batch-size must be positive")

    args.output.mkdir(parents=True, exist_ok=True)
    manifest = args.output / f"perihelion-intent-actions-{args.count}-cards.json"
    if manifest.exists():
        cards = json.loads(manifest.read_text(encoding="utf-8"))
    else:
        cards = sample_cards(args.db, args.count)
        manifest.write_text(
            json.dumps(cards, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    card_ids = [card["card_uid"] for card in cards]
    if len(cards) != args.count or len(set(card_ids)) != args.count:
        raise ValueError(f"Expected {args.count} distinct cards in {manifest}")
    print(
        f"{len(cards)} cards from {len({c['video_id'] for c in cards})} videos: {manifest}",
        flush=True,
    )
    if args.model == "sample":
        return

    texts = [normalize_zh_text(card["embedding_text"]).strip() for card in cards]
    vectors, model_id, dim = encode_cards(texts, args.model, args.batch_size, args.output)
    if vectors.shape != (args.count, dim) or not np.isfinite(vectors).all():
        raise ValueError(f"Invalid vectors for {model_id}: {vectors.shape}")
    if np.any(np.linalg.norm(vectors, axis=1) == 0):
        raise ValueError(f"Received a zero vector from {model_id}")

    output_file = args.output / f"{model_id.rsplit('/', 1)[-1]}-{args.count}-cards.npz"
    with NamedTemporaryFile(dir=args.output, delete=False) as temp_file:
        np.savez_compressed(
            temp_file,
            vectors=vectors,
            card_uids=card_ids,
            model_id=model_id,
            manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
        )
    Path(temp_file.name).replace(output_file)
    print(f"{model_id}: {vectors.shape} vectors saved to {output_file}")


if __name__ == "__main__":
    main()
