"""Independent exact-cosine rankings. Fusion and policy belong to M4."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from perihelion.config import Settings, get_settings
from perihelion.ingest import TextEmbedder
from perihelion.projects.intent import RetrievalHints
from perihelion.schemas import ChoreographyCard

from .index import check_manifest, configured_embedder, connect, encode, read_card
from .schemas import BeatHit, BeatMatches, CardHit, RetrievalResults

# Join on the exact version before LIMIT. Deleted or re-annotated cards must
# never displace live results or point the planner at different actions.
_LIVE_CARDS = """
    FROM card_retrieval_profiles p
    JOIN original.cards c ON c.card_uid=p.card_uid AND c.content_hash=p.content_hash
"""
_CARD_SQL = {
    channel: f"""
        SELECT p.card_uid, p.content_hash, p.{channel}_text AS matched_text,
               1.0 - vec_distance_cosine(p.{channel}_vec, ?) AS score
        {_LIVE_CARDS}
        ORDER BY score DESC, p.card_uid LIMIT ?
    """
    for channel in ("semantic", "structure")
}
_BEAT_SQL = f"""
    SELECT p.card_uid, p.content_hash, 'L'||b.beat_number AS beat_id,
           b.text AS matched_text, b.action_indices, b.source_start_sec, b.source_end_sec,
           1.0 - vec_distance_cosine(b.beat_vec, ?) AS score
    {_LIVE_CARDS}
    JOIN card_retrieval_beats b ON b.card_uid=p.card_uid
    ORDER BY score DESC, p.card_uid, b.beat_number LIMIT ?
"""


def _card_hits(
    db: sqlite3.Connection, channel: Literal["semantic", "structure"], vector: bytes, k: int
) -> list[CardHit]:
    return [CardHit(channel=channel, **row) for row in db.execute(_CARD_SQL[channel], (vector, k))]


def _beat_hits(db: sqlite3.Connection, vector: bytes, k: int) -> list[BeatHit]:
    hits = []
    for row in db.execute(_BEAT_SQL, (vector, k)):
        data = dict(row)
        data["action_indices"] = json.loads(data["action_indices"])
        hits.append(BeatHit(**data))
    return hits


def _validate_k(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("top_k must be a positive integer")


class CardRetriever:
    def __init__(
        self, settings: Settings, index_path: Path | None, embedder: TextEmbedder | None
    ) -> None:
        self.settings = settings
        self.index_path = index_path
        with connect(settings, index_path) as db:
            self.profile_version = check_manifest(db, settings)
        self.embedder = configured_embedder(settings, embedder)

    @contextmanager
    def _snapshot(self) -> Iterator[sqlite3.Connection]:
        with connect(self.settings, self.index_path) as db:
            db.execute("BEGIN")
            if check_manifest(db, self.settings) != self.profile_version:
                raise ValueError("profile version changed, reopen the retriever")
            yield db

    def _queries(self, texts: list[str]) -> list[bytes]:
        cleaned = [text.strip() for text in texts]
        if not all(cleaned):
            raise ValueError("query text cannot be empty")
        return encode(self.embedder, cleaned)

    def _search_card(
        self, channel: Literal["semantic", "structure"], query_text: str, top_k: int
    ) -> list[CardHit]:
        _validate_k(top_k)
        (vector,) = self._queries([query_text])
        with self._snapshot() as db:
            return _card_hits(db, channel, vector, top_k)

    def search_semantic(self, query_text: str, top_k: int = 20) -> list[CardHit]:
        return self._search_card("semantic", query_text, top_k)

    def search_structure(self, query_text: str, top_k: int = 20) -> list[CardHit]:
        return self._search_card("structure", query_text, top_k)

    def search_beats(self, query_text: str, top_k: int = 20) -> list[BeatHit]:
        _validate_k(top_k)
        (vector,) = self._queries([query_text])
        with self._snapshot() as db:
            return _beat_hits(db, vector, top_k)

    def search_hints(
        self, hints: RetrievalHints, *, top_k: int = 20, beat_top_k: int = 10
    ) -> RetrievalResults:
        """Batch M2.4 texts, then read all rankings from one SQLite snapshot."""
        _validate_k(top_k)
        _validate_k(beat_top_k)
        texts = [hints.semantic_hint, hints.structure_hint]
        texts.extend(item.hint for item in hints.beat_hints)
        semantic, structure, *beats = self._queries(texts)
        with self._snapshot() as db:
            return RetrievalResults(
                semantic=_card_hits(db, "semantic", semantic, top_k),
                structure=_card_hits(db, "structure", structure, top_k),
                beats=[
                    BeatMatches(
                        query_beat_ids=item.beat_ids, hits=_beat_hits(db, vector, beat_top_k)
                    )
                    for item, vector in zip(hints.beat_hints, beats, strict=True)
                ],
            )

    def get_card(self, card_uid: str, content_hash: str | None = None) -> ChoreographyCard:
        with self._snapshot() as db:
            return read_card(db, card_uid, content_hash)


def open_retriever(
    *,
    index_path: Path | None = None,
    settings: Settings | None = None,
    embedder: TextEmbedder | None = None,
) -> CardRetriever:
    return CardRetriever(settings or get_settings(), index_path, embedder)
