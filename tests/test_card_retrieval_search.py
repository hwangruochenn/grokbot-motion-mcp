"""Exercise the public M3.1 entry points with real SQLite and deterministic embeddings."""

import json
import sqlite3
from contextlib import closing

import pytest

from perihelion.card_retrieval import (
    CardBeatProfile,
    CardRetrievalProfile,
    index_profiles,
    open_retriever,
)
from perihelion.card_retrieval.__main__ import main
from perihelion.config import Settings
from perihelion.ingest import compute_content_hash
from perihelion.projects.card_enrichment import ReuseDescription
from perihelion.projects.intent import RetrievalHints
from perihelion.schemas import ChoreographyCard


class Encoder:
    dim = 8

    def __init__(self):
        self.batches = []
        self.vectors = {
            name: [float(i == j) for i in range(self.dim)]
            for j, name in enumerate(["compare", "merge", "focus", "restore"])
        }

    def embed_batch(self, texts):
        self.batches.append(list(texts))
        return [self.vectors[text] for text in texts]


@pytest.fixture
def corpus(tmp_path):
    cfg = Settings(_env_file=None, db_path=tmp_path / "source.db", embed_model="test", embed_dim=8)
    profiles = []
    with closing(sqlite3.connect(cfg.db_path)) as db, db:
        db.execute(
            "CREATE TABLE cards(card_uid TEXT PRIMARY KEY, content_hash TEXT, card_json TEXT)"
        )
        for uid in ["B", "A"]:
            card = ChoreographyCard(
                card_uid=uid,
                id=uid,
                start=10,
                end=34,
                title=uid,
                intent="original",
                actions=[
                    {"source_sec": 10 + t, "clip_sec": t, "cue": str(i), "action": f"act{i}"}
                    for i, t in enumerate([0, 8, 8, 9.5, 21])
                ],
            )
            digest = compute_content_hash(card)
            db.execute("INSERT INTO cards VALUES (?,?,?)", (uid, digest, card.model_dump_json()))
            profiles.append(
                CardRetrievalProfile(
                    card_uid=uid,
                    content_hash=digest,
                    semantic_text="compare" if uid == "A" else "merge",
                    structure_text="merge" if uid == "A" else "compare",
                    beat_texts=[]
                    if uid == "B"
                    else [
                        {"action_indices": [1], "text": "focus"},
                        {"action_indices": [3, 4], "text": "restore"},
                    ],
                )
            )
    return cfg, Encoder(), profiles


@pytest.fixture
def retriever(corpus):
    cfg, encoder, profiles = corpus
    assert index_profiles(profiles, settings=cfg, embedder=encoder, profile_version="v1") == 2
    encoder.batches.clear()
    return open_retriever(settings=cfg, embedder=encoder)


def test_channels_and_source_intervals(corpus):
    cfg, encoder, profiles = corpus
    before = cfg.db_path.read_bytes()
    index_profiles(profiles, settings=cfg, embedder=encoder, profile_version="v1")
    r = open_retriever(settings=cfg, embedder=encoder)
    sem = r.search_semantic("compare", 1)
    assert len(sem) == 1 and sem[0].card_uid == "A" and sem[0].score == pytest.approx(1)
    assert sem[0].matched_text == "compare" and sem[0].channel == "semantic"
    assert r.search_structure("compare")[0].card_uid == "B"
    first, second = r.search_beats("focus")
    assert first.beat_id == "L1" and first.action_indices == [1]
    assert (first.source_start_sec, first.source_end_sec) == (18, 19.5)
    assert (second.source_start_sec, second.source_end_sec) == (19.5, 34)
    card = r.get_card(first.card_uid, first.content_hash)
    assert card.duration == 24 and card.actions[first.action_indices[0]].action == "act1"
    assert cfg.db_path.read_bytes() == before


def test_m2_hints_keep_separate_rankings_and_time_axes(corpus, retriever):
    _, encoder, _ = corpus
    hints = RetrievalHints(
        semantic_hint="compare",
        structure_hint="merge",
        beat_hints=[
            {"beat_ids": ["B1", "B2"], "hint": "restore"},
            {"beat_ids": ["B3"], "hint": "focus"},
        ],
    )
    result = retriever.search_hints(hints, top_k=1, beat_top_k=1)
    assert encoder.batches == [["compare", "merge", "restore", "focus"]]
    assert result.semantic[0].card_uid == result.structure[0].card_uid == "A"
    assert result.beats[0].query_beat_ids == ["B1", "B2"]
    assert result.beats[0].hits[0].beat_id == "L2"
    assert result.beats[0].hits[0].action_indices == [3, 4]
    assert result.beats[1].hits[0].beat_id == "L1"
    assert all(len(group.hits) == 1 for group in result.beats)
    assert retriever.search_hints(hints.model_copy(update={"beat_hints": []})).beats == []


def test_filter_changed_or_removed_source_before_limit(corpus, retriever):
    cfg, encoder, profiles = corpus
    hit = retriever.search_beats("focus")[0]
    with closing(sqlite3.connect(cfg.db_path)) as db, db:
        db.execute("UPDATE cards SET content_hash='changed' WHERE card_uid='A'")
    assert retriever.search_semantic("compare", 1)[0].card_uid == "B"
    assert retriever.search_beats("focus") == []
    with pytest.raises(ValueError, match="source version"):
        retriever.get_card(hit.card_uid, hit.content_hash)
    with pytest.raises(ValueError, match="source version"):
        index_profiles(profiles[1:], settings=cfg, embedder=encoder, profile_version="v1")
    with closing(sqlite3.connect(cfg.db_path)) as db, db:
        db.execute("DELETE FROM cards WHERE card_uid='B'")
    assert retriever.search_structure("compare") == []


def test_reindex_does_not_leave_old_beats(corpus, retriever):
    cfg, encoder, profiles = corpus
    index_profiles(profiles, settings=cfg, embedder=encoder, profile_version="v1")
    assert len(retriever.search_beats("focus")) == 2
    profiles[1].beat_texts.clear()
    index_profiles(profiles, settings=cfg, embedder=encoder, profile_version="v1")
    assert retriever.search_beats("focus") == []
    assert [h.card_uid for h in retriever.search_structure("focus")] == ["A", "B"]


@pytest.mark.parametrize("bad", [[], [1], [0] * 8, [float("nan")] * 8, [float("inf")] * 8])
def test_invalid_vector_never_publishes_part_of_a_card(corpus, retriever, bad):
    cfg, encoder, profiles = corpus
    encoder.vectors["restore"] = bad
    profiles[1].semantic_text = "merge"
    with pytest.raises(ValueError, match="embedding"):
        index_profiles(profiles[1:], settings=cfg, embedder=encoder, profile_version="v1")
    assert retriever.search_semantic("compare")[0].score == pytest.approx(1)
    with pytest.raises(ValueError, match="embedding"):
        retriever.search_beats("restore")


@pytest.mark.parametrize("intervals", [[[1, 3]], [[2, 1]], [[1], [1]], [[3], [2]], [[-1]], [[]]])
def test_reject_invalid_intervals(corpus, intervals):
    record = corpus[2][1].model_dump()
    record["beat_texts"] = [{"action_indices": indices, "text": "focus"} for indices in intervals]
    with pytest.raises(ValueError):
        CardRetrievalProfile.model_validate(record)


def test_reject_unknown_action_and_version_mismatch(corpus, retriever):
    cfg, encoder, profiles = corpus
    with pytest.raises(ValueError, match="mismatch"):
        open_retriever(settings=cfg.model_copy(update={"embed_model": "another"}), embedder=encoder)
    with pytest.raises(ValueError, match="mismatch"):
        index_profiles(profiles, settings=cfg, embedder=encoder, profile_version="v2")
    profiles[1].beat_texts[1].action_indices = [5]
    with pytest.raises(ValueError, match="out of range"):
        index_profiles(profiles[1:], settings=cfg, embedder=encoder, profile_version="v1")
    assert not encoder.batches


def test_invalid_queries_and_missing_index(corpus, tmp_path, retriever):
    cfg, encoder, profiles = corpus
    with pytest.raises(ValueError):
        retriever.search_structure(" ")
    with pytest.raises(ValueError):
        retriever.search_beats("focus", -1)
    with pytest.raises(FileNotFoundError):
        open_retriever(settings=cfg, index_path=tmp_path / "absent.db")
    with pytest.raises(TypeError, match="hashing"):
        open_retriever(settings=cfg)
    with pytest.raises(ValueError, match="separate"):
        index_profiles(
            profiles, settings=cfg, index_path=cfg.db_path, embedder=encoder, profile_version="v1"
        )
    assert not encoder.batches


def test_legacy_reviews_use_one_based_numbers():
    interval = ReuseDescription(
        action_numbers=[1, 2], text="focus", entry_state="before", exit_state="after"
    )
    assert CardBeatProfile.from_review(interval).action_indices == [0, 1]
    assert CardBeatProfile(action_indices=[1, 2], text="focus").action_indices == [1, 2]


def test_open_reader_rejects_replaced_index(corpus, retriever):
    path = corpus[0].db_path.with_name("card_retrieval.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE retrieval_manifest SET profile_version='v2'")
    with pytest.raises(ValueError, match="profile version changed"):
        retriever.search_semantic("compare")


def test_cli(tmp_path, monkeypatch, capsys, corpus):
    cfg, encoder, profiles = corpus
    monkeypatch.setattr("perihelion.card_retrieval.index.get_settings", lambda: cfg)
    monkeypatch.setattr("perihelion.card_retrieval.search.get_settings", lambda: cfg)
    monkeypatch.setattr("perihelion.card_retrieval.index.create_embedder", lambda _: encoder)
    file = tmp_path / "profiles.jsonl"
    file.write_text("\n".join(p.model_dump_json() for p in profiles), encoding="utf-8")
    main(["index", "--profiles", str(file), "--profile-version", "v1"])
    assert json.loads(capsys.readouterr().out) == {"indexed": 2}
    main(["search", "--channel", "beat", "--query", "focus", "--top-k", "1"])
    assert json.loads(capsys.readouterr().out)[0]["action_indices"] == [1]
    hints = tmp_path / "hints.json"
    hints.write_text('{"semantic_hint":"merge","structure_hint":"compare","beat_hints":[]}')
    main(["search-hints", "--hints", str(hints)])
    assert json.loads(capsys.readouterr().out)["semantic"][0]["card_uid"] == "B"
