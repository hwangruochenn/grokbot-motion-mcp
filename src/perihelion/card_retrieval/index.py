"""Index already rewritten profiles. The source database is always attached read-only."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path

import numpy as np
import sqlite_vec

from perihelion.config import Settings, get_settings
from perihelion.ingest import HashingTextEmbedder, TextEmbedder, create_embedder
from perihelion.schemas import ChoreographyCard
from perihelion.store import pack_vector

from .schemas import CardRetrievalProfile

_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_manifest (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    profile_version TEXT NOT NULL, embedding_model TEXT NOT NULL, dim INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS card_retrieval_profiles (
    card_uid TEXT PRIMARY KEY, content_hash TEXT NOT NULL,
    semantic_text TEXT NOT NULL, structure_text TEXT NOT NULL,
    semantic_vec BLOB NOT NULL, structure_vec BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS card_retrieval_beats (
    card_uid TEXT REFERENCES card_retrieval_profiles ON DELETE CASCADE,
    beat_number INTEGER NOT NULL, action_indices TEXT NOT NULL,
    source_start_sec REAL NOT NULL, source_end_sec REAL NOT NULL,
    text TEXT NOT NULL, beat_vec BLOB NOT NULL,
    PRIMARY KEY (card_uid, beat_number)
);
"""


def configured_embedder(settings: Settings, embedder: TextEmbedder | None) -> TextEmbedder:
    if embedder is None:
        embedder = create_embedder(settings)
    if isinstance(embedder, HashingTextEmbedder):
        raise TypeError("M3.1 requires a configured embedding API, hashing is disabled")
    if embedder.dim != settings.embed_dim:
        raise ValueError("embedder dimension differs from configuration")
    return embedder


def encode(embedder: TextEmbedder, texts: Sequence[str]) -> list[bytes]:
    vectors = embedder.embed_batch(texts)
    if len(vectors) != len(texts):
        raise ValueError("embedding count mismatch")
    packed = []
    for vector in vectors:
        values = np.asarray(vector, dtype=np.float32)
        if values.shape != (embedder.dim,) or not np.isfinite(values).all():
            raise ValueError("invalid embedding dimension or non-finite value")
        norm = float(np.linalg.norm(values))
        if not 0 < norm < float("inf"):
            raise ValueError("invalid embedding norm")
        packed.append(pack_vector(values / norm))
    return packed


@contextmanager
def connect(
    settings: Settings, path: Path | None, *, create: bool = False
) -> Iterator[sqlite3.Connection]:
    source = settings.db_path.resolve()
    target = (path or source.with_name("card_retrieval.db")).resolve()
    if source == target or (target.exists() and source.samefile(target)):
        raise ValueError("retrieval index must be separate from source database")
    if not create and not target.is_file():
        raise FileNotFoundError(f"Missing M3.1 index: {target}. Run card_retrieval index first.")
    mode = "rwc" if create else "ro"
    with closing(sqlite3.connect(f"{target.as_uri()}?mode={mode}", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("ATTACH DATABASE ? AS original", (source.as_uri() + "?mode=ro",))
        if not create:
            db.enable_load_extension(True)
            try:
                sqlite_vec.load(db)
            finally:
                db.enable_load_extension(False)
        yield db


def check_manifest(
    db: sqlite3.Connection, settings: Settings, profile_version: str | None = None
) -> str:
    tables = {
        row[0] for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")
    }
    if not tables and profile_version is not None:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
    elif "retrieval_manifest" not in tables:
        raise ValueError("Unrecognized M3.1 index format. Use a separate index path.")
    if profile_version is not None:
        with db:
            db.execute(
                "INSERT OR IGNORE INTO retrieval_manifest VALUES (1, ?, ?, ?)",
                (profile_version, settings.embed_model, settings.embed_dim),
            )
    row = db.execute("SELECT * FROM retrieval_manifest WHERE id=1").fetchone()
    if (
        not row
        or row["embedding_model"] != settings.embed_model
        or row["dim"] != settings.embed_dim
        or (profile_version is not None and row["profile_version"] != profile_version)
    ):
        raise ValueError("index version, embedding model or dimension mismatch")
    return row["profile_version"]


def read_card(db: sqlite3.Connection, card_uid: str, content_hash: str | None) -> ChoreographyCard:
    row = db.execute(
        "SELECT content_hash, card_json FROM original.cards WHERE card_uid=?", (card_uid,)
    ).fetchone()
    if not row:
        raise KeyError(card_uid)
    if content_hash is not None and row["content_hash"] != content_hash:
        raise ValueError(f"{card_uid}: source version changed")
    card = ChoreographyCard.model_validate_json(row["card_json"])
    if card.card_uid != card_uid:
        raise ValueError(f"{card_uid}: inconsistent card UID")
    return card


def index_profiles(
    profiles: Iterable[CardRetrievalProfile],
    *,
    profile_version: str,
    index_path: Path | None = None,
    settings: Settings | None = None,
    embedder: TextEmbedder | None = None,
) -> int:
    """Publish a whole card and its beats atomically after all vectors succeed."""
    if not profile_version.strip():
        raise ValueError("profile_version must identify the rewrite model and prompt")
    cfg = settings or get_settings()
    encoder = configured_embedder(cfg, embedder)
    count = 0
    with connect(cfg, index_path, create=True) as db:
        check_manifest(db, cfg, profile_version)
        for profile in profiles:
            uid = profile.card_uid
            card = read_card(db, uid, profile.content_hash)
            if any(abs(card.start + a.clip_sec - a.source_sec) > 0.001 for a in card.actions):
                raise ValueError(f"{uid}: inconsistent source and clip timestamps")
            intervals = [beat.source_range(card) for beat in profile.beat_texts]
            texts = [profile.semantic_text, profile.structure_text]
            texts.extend(beat.text for beat in profile.beat_texts)
            semantic, structure, *beats = encode(encoder, texts)
            with db:
                db.execute("DELETE FROM card_retrieval_profiles WHERE card_uid=?", (uid,))
                db.execute(
                    "INSERT INTO card_retrieval_profiles VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        uid,
                        profile.content_hash,
                        profile.semantic_text,
                        profile.structure_text,
                        semantic,
                        structure,
                    ),
                )
                for i, beat in enumerate(profile.beat_texts):
                    db.execute(
                        "INSERT INTO card_retrieval_beats VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            uid,
                            i + 1,
                            json.dumps(beat.action_indices),
                            *intervals[i],
                            beat.text,
                            beats[i],
                        ),
                    )
            count += 1
    return count
