"""Exercise the Day 2 CLI using a temporary SQLite card library."""

import json
from pathlib import Path

import pytest

from perihelion.blind_eval import BLIND_FILE, M1, M4, MANIFEST_FILE, RULE, VOTES_FILE, main
from perihelion.config import get_settings
from perihelion.eval_runner import infer_discourse_from_asr
from perihelion.ingest import HashingTextEmbedder, OpenAICompatibleEmbedder
from perihelion.schemas import ChoreographyCard
from perihelion.store import PerihelionStore


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def dataset(tmp_path, monkeypatch):
    db = tmp_path / "cards.db"
    embedder = HashingTextEmbedder(dim=64)
    store = PerihelionStore(db, embed_dim=embedder.dim)
    asr_a = "第一步准备外框，然后把零件依次装进去。"
    asr_b = "对比两个无人机，左边更重，右边更轻。"
    asr_c = "总之，每天留十分钟复盘。"
    custom_hint = "alternate focal subjects in parallel comparison"
    _, rule_a = infer_discourse_from_asr(asr_a)
    _, rule_b = infer_discourse_from_asr(asr_b)
    _, rule_c = infer_discourse_from_asr(asr_c)

    def add(uid, duration, asr, intent_vector):
        card = ChoreographyCard(
            card_uid=uid,
            id=uid,
            title=uid,
            start=0,
            end=duration,
            intent="复用结构",
            materials=["图形"],
            actions=[
                {
                    "source_sec": 1,
                    "clip_sec": 1,
                    "cue": "出现时",
                    "action": "展示素材",
                }
            ],
        )
        store.upsert_card_idempotent(
            card,
            author="test",
            content_hash=uid,
            intent_vec=intent_vector,
            utterance_vec=embedder.embed(asr),
        )

    for prefix, asr, hint in (("a", asr_a, custom_hint), ("b", asr_b, rule_b)):
        for index in range(3):
            add(f"{prefix}:short{index}", 5, asr, embedder.embed(hint))
            add(f"{prefix}:old{index}", 12, asr, embedder.embed(f"{hint} unrelated"))
    for index in range(3):
        add(f"a:rule{index}", 12, asr_a, embedder.embed(rule_a))
    for index in range(15):
        add(f"a:filler{index}", 12, asr_a, [-value for value in embedder.embed(custom_hint)])
    for index in range(2):
        add(f"c:small{index}", 6, asr_c, embedder.embed(rule_c))
    add("blocked:out", 12, asr_a, embedder.embed(custom_hint))

    def segment(sid, asr, duration, domain, rhetorical_type, **options):
        return {
            "segment_id": sid,
            "asr_text": asr,
            "duration_sec": duration,
            "rhetorical_type": rhetorical_type,
            "exclude_card_prefixes": [f"{p}:" for p in ("a", "b", "c", "blocked") if p != domain],
            **options,
        }

    pair = {"contrast_pair_id": "pair_ab", "contrast_pair_kind": "same_topic_diff_relation"}
    inputs = {
        "segments": [
            segment(
                "a",
                asr_a,
                16,
                "a",
                "composition",
                **pair,
                grokbot_hint=custom_hint,
                grokbot_discourse_tag="contrast",
                prompt_version="v2",
            ),
            segment("b", asr_b, 15, "b", "contrast", **pair),
            segment("empty", asr_c, 8, "c", "summary", max_materials=0),
            segment("shared", asr_c, 8, "c", "summary", grokbot_hint="  "),
        ]
    }
    input_path = tmp_path / "segments.json"
    _write(input_path, inputs)
    monkeypatch.setenv("PERIHELION_EMBED_DIM", "64")
    get_settings.cache_clear()
    yield input_path, db
    get_settings.cache_clear()


def _prepare(dataset, output: Path, seed: int = 42) -> None:
    inputs, db = dataset
    main(
        [
            "prepare",
            "--input",
            str(inputs),
            "--out-dir",
            str(output),
            "--db",
            str(db),
            "--seed",
            str(seed),
        ]
    )


def test_init_template(tmp_path):
    path = tmp_path / "new" / "segments.json"
    main(["init-template", "--out", str(path)])
    result = _read(path)
    segments = result["segments"]
    assert 15 <= len(segments) <= 20
    assert len({segment["segment_id"] for segment in segments}) == len(segments)
    assert sum(bool(segment["asr_text"]) for segment in segments) == 2
    assert {segment["contrast_pair_kind"] for segment in segments} >= {
        "same_structure_diff_topic",
        "same_topic_diff_relation",
    }
    assert (
        len({segment["contrast_pair_id"] for segment in segments if segment["contrast_pair_id"]})
        == 3
    )
    assert "grokbot_hint / grokbot_discourse_tag / prompt_version" in result["instructions"]


def test_prepare_retrieves_and_blinds(dataset, tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        pytest.fail("盲测启用了 bandit 或 memory")

    monkeypatch.setattr(PerihelionStore, "get_bandit_arms", unavailable)
    monkeypatch.setattr(PerihelionStore, "match_contextual_memories", unavailable)
    first, same, different = (tmp_path / name for name in ("first", "same", "different"))
    _prepare(dataset, first)
    _prepare(dataset, same)
    _prepare(dataset, different, seed=43)

    for filename in (MANIFEST_FILE, BLIND_FILE, VOTES_FILE):
        assert (first / filename).read_bytes() == (same / filename).read_bytes()
    for filename in (BLIND_FILE, VOTES_FILE):
        data = (first / filename).read_text(encoding="utf-8")
        for hidden in (
            M1,
            M4,
            RULE,
            "semantic_score",
            "final_score",
            "intent_sim",
            "discourse_hint",
            "v2",
        ):
            assert hidden not in data

    manifest = _read(first / MANIFEST_FILE)["segments"]
    blind = _read(first / BLIND_FILE)["segments"]
    votes = _read(first / VOTES_FILE)["segments"]
    a, b, empty, shared = manifest
    assert set(a["arms"]) == {M1, M4, RULE}
    assert set(b["arms"]) == set(shared["arms"]) == {M1, M4}
    assert a["prompt_version"] == "v2"
    for name in (M1, M4):
        assert a["arms"][name]["discourse_hint"] == a["grokbot_hint"]
        assert a["arms"][name]["discourse_tag"] == "contrast"
        assert b["arms"][name]["discourse_hint"] == b["rule_hint"]
        assert b["arms"][name]["discourse_tag"] == b["rule_discourse_tag"]
        assert len(a["arms"][name]["stage1_top20_uids"]) == 20
        assert empty["arms"][name]["stage1_top20_uids"] == []
    assert a["arms"][RULE]["discourse_hint"] == a["rule_hint"]
    assert a["arms"][RULE]["discourse_tag"] == "steps"
    assert a["arms"][M1]["top3"][0]["structural_bonus"] == pytest.approx(-0.036)
    assert a["arms"][M4]["top3"][0]["structural_bonus"] == pytest.approx(-0.012)
    assert all(hit["card_uid"].startswith("a:old") for hit in a["arms"][M1]["top3"])
    assert all(hit["card_uid"].startswith("a:short") for hit in a["arms"][M4]["top3"])
    assert all(hit["card_uid"].startswith("a:rule") for hit in a["arms"][RULE]["top3"])

    assert blind[0]["candidates"] != _read(different / BLIND_FILE)["segments"][0]["candidates"]
    assert len(blind[-1]["candidates"]) == 2  # Two identical Top-2 pools share one review per UID.
    public_fields = {"card_uid", "title", "intent", "duration_sec", "tags", "materials", "actions"}
    for source, review, vote in zip(manifest, blind, votes, strict=True):
        expected = {
            arm["arm_token"]: [card["card_uid"] for card in arm["top3"]]
            for arm in source["arms"].values()
        }
        pooled = [card["card_uid"] for card in review["candidates"]]
        assert len(pooled) == len(set(pooled))
        assert set(pooled) == {uid for uids in expected.values() for uid in uids}
        assert review["pool_status"] == ""
        for card in review["candidates"]:
            assert card["score"] is None and card["notes"] == ""
            assert card.keys() == public_fields | {"score", "notes"}
            assert all(action.keys() == {"clip_sec", "cue"} for action in card["actions"])
        for arm in vote["arms"]:
            assert arm["selected_card_uid"] is None and arm["rationale"] == ""
            assert all(card.keys() == public_fields for card in arm["candidates"])
            assert [card["card_uid"] for card in arm["candidates"]] == expected[arm["arm_token"]]


@pytest.fixture
def filled_run(dataset, tmp_path):
    output = tmp_path / "run"
    _prepare(dataset, output)
    manifest = _read(output / MANIFEST_FILE)
    sheet = _read(output / BLIND_FILE)
    votes = _read(output / VOTES_FILE)
    grades = {
        "a": {M1: [2, 0, 0], M4: [2, 1, 0], RULE: [1, 0, 0]},
        "b": {M1: [2, 1, 0], M4: [1, 0, 0]},
        "empty": {M1: [], M4: []},
        "shared": {M1: [1, 0], M4: [1, 0]},
    }
    selections = {"a": {M1: 1, M4: 0, RULE: 0}, "b": {M1: 0}, "shared": {M1: 0, M4: 0}}
    for source, review, vote in zip(
        manifest["segments"], sheet["segments"], votes["segments"], strict=True
    ):
        sid = source["segment_id"]
        ballot = {arm["arm_token"]: arm for arm in vote["arms"]}
        card_score = {}
        for name, arm in source["arms"].items():
            uids = [card["card_uid"] for card in arm["top3"]]
            card_score.update(zip(uids, grades[sid][name], strict=True))
            chosen = selections.get(sid, {}).get(name)
            if chosen is not None:
                ballot[arm["arm_token"]]["selected_card_uid"] = uids[chosen]
                ballot[arm["arm_token"]]["rationale"] = "保留关键动作"
        for card in review["candidates"]:
            card["score"] = card_score[card["card_uid"]]
            card["notes"] = "可换配色"
        if sid in {"empty", "shared"}:
            review["pool_status"] = "no_good_card_in_pool"
    _write(output / BLIND_FILE, sheet)
    _write(output / VOTES_FILE, votes)
    return output


def test_score_metrics_and_cases(filled_run, capsys):
    main(["score", "--dir", str(filled_run)])
    terminal = capsys.readouterr().out
    report = (filled_run / "report.md").read_text(encoding="utf-8")
    total, remainder = report.split("## 长段切片（≥15 秒）", maxsplit=1)
    long, pairs = remainder.split("## 对照样例", maxsplit=1)
    assert "| M1_old_baseline | 4 | 50.0% | 25.0% | 50.0% | 50.0% | 1 | 2 | 0.0% |" in total
    assert "| M4_both_fixed | 4 | 25.0% | 25.0% | 0.0% | 50.0% | 1 | 2 | 50.0% |" in total
    assert "| M4_rule_hint | 1 | 0.0% | 0.0% | — | 66.7% | 0 | 0 | 100.0% |" in total
    assert "| M4_grokbot_hint | 1 | 100.0% | 100.0% | 0.0% | 33.3% | 0 | 0 | 100.0% |" in total
    assert "| M4_both_fixed vs M1_old_baseline | 4 | 1 / 2 / 1 | 0 / 3 / 1 |" in total
    assert "| M4_grokbot_hint vs M4_rule_hint | 1 | 1 / 0 / 0 | 1 / 0 / 0 |" in total
    assert "| M1_old_baseline | 2 | 100.0% | 50.0% | 50.0% | 50.0% | 0 | 0 | 0.0% |" in long
    assert "| M4_both_fixed | 2 | 50.0% | 50.0% | 0.0% | 50.0% | 0 | 0 | 100.0% |" in long
    assert "| pair_ab | same_topic_diff_relation | a |" in pairs
    assert "| pair_ab | same_topic_diff_relation | b |" in pairs
    assert "### M4 明显改善\n\n#### a" in report
    assert "### M4 退化\n\n#### b" in report
    assert "### 有好卡却选错\n\n#### a" in report
    assert all(detail in report for detail in ("第一步准备外框", "可换配色", "保留关键动作"))
    assert "候选中无合适卡（2 段） empty、shared" in report
    assert "b / arm_" in terminal and "selected_card_uid 为 null" in terminal
    assert "empty / arm_" not in terminal


def test_score_abstention_with_good_card(filled_run):
    source = _read(filled_run / MANIFEST_FILE)["segments"][0]
    best_arm = source["arms"][M4]["arm_token"]
    votes = _read(filled_run / VOTES_FILE)
    ballot = next(arm for arm in votes["segments"][0]["arms"] if arm["arm_token"] == best_arm)
    ballot["selected_card_uid"] = None
    _write(filled_run / VOTES_FILE, votes)

    out = filled_run / "custom.md"
    main(["score", "--dir", str(filled_run), "--out", str(out)])
    report = out.read_text(encoding="utf-8")
    assert "| M4_both_fixed | 4 | 25.0% | 0.0% | 100.0% |" in report
    assert "| M4_both_fixed vs M1_old_baseline | 4 | 0 / 3 / 1 |" in report


def test_score_validates_before_reporting(filled_run, capsys):
    sheet = _read(filled_run / BLIND_FILE)
    votes = _read(filled_run / VOTES_FILE)
    card = sheet["segments"][0]["candidates"][0]
    card["score"] = None
    votes["segments"][0]["arms"][0]["selected_card_uid"] = "not-in-this-group"
    _write(filled_run / BLIND_FILE, sheet)
    _write(filled_run / VOTES_FILE, votes)
    out = filled_run / "custom.md"
    with pytest.raises(SystemExit) as error:
        main(["score", "--dir", str(filled_run), "--out", str(out)])
    assert error.value.code == 2
    stderr = capsys.readouterr().err
    assert "未打分的卡" in stderr and card["card_uid"] in stderr
    assert "实选 not-in-this-group 不在该组 Top-3" in stderr
    assert not out.exists()


def test_prepare_embedding_cache_only_by_default(dataset, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PERIHELION_EMBED_API_KEY", "test-key")
    get_settings.cache_clear()
    requests = []

    def fake_request(self, chunk):
        requests.extend(chunk)
        return HashingTextEmbedder(dim=self.dim).embed_batch(chunk)

    monkeypatch.setattr(OpenAICompatibleEmbedder, "_request_chunk", fake_request)
    cold = tmp_path / "cold"
    with pytest.raises(SystemExit):
        _prepare(dataset, cold)
    assert not requests and not cold.exists()
    assert "--warm-cache" in capsys.readouterr().err

    inputs, db = dataset
    warm = tmp_path / "warm"
    main(
        ["prepare", "--input", str(inputs), "--out-dir", str(warm), "--db", str(db), "--warm-cache"]
    )
    assert requests
    requests.clear()
    _prepare(dataset, cold)
    assert not requests
    for filename in (MANIFEST_FILE, BLIND_FILE, VOTES_FILE):
        assert (warm / filename).read_bytes() == (cold / filename).read_bytes()
