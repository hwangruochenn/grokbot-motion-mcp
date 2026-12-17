"""CLI for indexing existing profiles and querying the three M3.1 channels."""

import argparse
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import httpx
from pydantic import TypeAdapter

from perihelion.config import get_settings
from perihelion.projects.card_enrichment import ReviewedCard, read_cards
from perihelion.projects.intent import RetrievalHints

from . import CardBeatProfile, CardRetrievalProfile, index_profiles, open_retriever


def review_profiles(path: Path) -> Iterator[CardRetrievalProfile]:
    """Small baseline for local integration when only M2 annotations are available."""
    reviews = TypeAdapter(list[ReviewedCard]).validate_json(path.read_bytes())
    cards = {item.card.card_uid: item.card for item in read_cards(get_settings().db_path)}
    for review in reviews:
        annotation = review.annotation
        yield CardRetrievalProfile(
            card_uid=review.card_uid,
            content_hash=review.content_hash,
            semantic_text=cards[review.card_uid].intent,
            structure_text="；".join(step.text for step in annotation.action_sequence),
            beat_texts=[CardBeatProfile.from_review(b) for b in annotation.reusable_intervals],
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index-path", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="Embed rewritten profiles from a JSONL file")
    index.add_argument("--profiles", type=Path, required=True)
    index.add_argument("--profile-version", required=True, help="Rewrite model and prompt revision")
    reviews = commands.add_parser("index-reviews", help="Index one-based M2 reviews separately")
    reviews.add_argument("--reviews", type=Path, required=True)
    search = commands.add_parser("search")
    search.add_argument("--channel", choices=["semantic", "structure", "beat"], required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--top-k", type=int, default=20)
    batch = commands.add_parser("search-hints")
    batch.add_argument("--hints", type=Path, required=True, help="M2.4 RetrievalHints JSON file")
    batch.add_argument("--top-k", type=int, default=20)
    batch.add_argument("--beat-top-k", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        if args.command == "index-reviews":
            if (
                not args.index_path
                or args.index_path.resolve()
                == get_settings().db_path.resolve().with_name("card_retrieval.db")
            ):
                parser.error("Use --index-path with a separate database for M2 reviews")
            count = index_profiles(
                review_profiles(args.reviews),
                profile_version="m2-reviews-v1",
                index_path=args.index_path,
            )
            print(json.dumps({"indexed": count}))
            return
        if args.command == "index":
            with args.profiles.open(encoding="utf-8-sig") as file:
                profiles = (CardRetrievalProfile.model_validate_json(s) for s in file if s.strip())
                count = index_profiles(
                    profiles, profile_version=args.profile_version, index_path=args.index_path
                )
            print(json.dumps({"indexed": count}))
            return
        retriever = open_retriever(index_path=args.index_path)
        if args.command == "search-hints":
            hints = RetrievalHints.model_validate_json(args.hints.read_text(encoding="utf-8-sig"))
            results = retriever.search_hints(hints, top_k=args.top_k, beat_top_k=args.beat_top_k)
            print(results.model_dump_json(indent=2))
            return
        search_fn = {
            "semantic": retriever.search_semantic,
            "structure": retriever.search_structure,
            "beat": retriever.search_beats,
        }[args.channel]
        hits = search_fn(args.query, args.top_k)
        print(json.dumps([hit.model_dump() for hit in hits], ensure_ascii=False, indent=2))
    except httpx.HTTPError as exc:
        parser.error(f"Embedding API request failed ({type(exc).__name__})")
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, sqlite3.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
