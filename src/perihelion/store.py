"""SQLite WAL + sqlite-vec storage layer for Perihelion."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import sqlite_vec

from perihelion.schemas import ChoreographyCard

_UPSERT_CARD_SQL = """
INSERT INTO cards (
    card_uid, raw_id, author, title, intent,
    tags_json, materials_json, cue_chain, duration,
    card_json, content_hash, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(card_uid) DO UPDATE SET
    title = excluded.title,
    intent = excluded.intent,
    tags_json = excluded.tags_json,
    materials_json = excluded.materials_json,
    cue_chain = excluded.cue_chain,
    duration = excluded.duration,
    card_json = excluded.card_json,
    content_hash = excluded.content_hash
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def pack_vector(vec: Sequence[float]) -> bytes:
    """Serialize float sequence into sqlite-vec float32 little-endian bytes."""
    return sqlite_vec.serialize_float32([float(v) for v in vec])


DEFAULT_PRIOR_ALPHA = 2.0
DEFAULT_PRIOR_BETA = 1.0


@dataclass(frozen=True, slots=True)
class BanditArm:
    """Beta(alpha, beta) conjugate posterior state for a (discourse_tag, card_uid) arm."""

    discourse_tag: str
    card_uid: str
    alpha: float = DEFAULT_PRIOR_ALPHA
    beta: float = DEFAULT_PRIOR_BETA
    impressions: int = 0
    accepts: int = 0

    @property
    def mean(self) -> float:
        """Posterior expected reward E[theta] = alpha / (alpha + beta)."""
        return self.alpha / (self.alpha + self.beta)


@dataclass(frozen=True, slots=True)
class EpisodicMemory:
    """Contrastive disambiguation rule or historical edit-diff correction note."""

    mem_id: str
    mem_type: str  # "disambiguation" | "edit_diff"
    trigger_text: str
    rule_note: str
    rejected_card_uid: str | None = None
    chosen_card_uid: str | None = None
    active: bool = True
    created_at: str = ""


@dataclass(frozen=True, slots=True)
class EvalRunRecord:
    """Offline evaluation & RSI gatekeeper ledger entry."""

    run_id: str
    policy_version: str
    dataset_hash: str
    recall_at_3: float
    hit_at_1: float
    subbeat_mae: float
    promoted: bool = False
    metrics_json: str = "{}"
    created_at: str = ""


class PerihelionStore:
    """Single-file SQLite WAL store with sqlite-vec dual-vector tables."""

    def __init__(self, db_path: Path | str, embed_dim: int = 64) -> None:
        self.db_path = Path(db_path)
        self.embed_dim = embed_dim
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")

        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
        return conn

    @contextmanager
    def connection(self) -> Generator[sqlite3.Connection]:
        """Yield a read-ready WAL connection and always close it on exit."""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        """Yield a connection inside an explicit BEGIN IMMEDIATE transaction."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()


    def init_schema(self) -> None:
        """Create the 4 core relational tables and 2 sqlite-vec virtual tables."""
        dim = self.embed_dim
        ddl_statements = (
            """
            CREATE TABLE IF NOT EXISTS cards (
                card_uid TEXT PRIMARY KEY,
                raw_id TEXT NOT NULL,
                author TEXT NOT NULL,
                title TEXT NOT NULL,
                intent TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                materials_json TEXT NOT NULL,
                cue_chain TEXT NOT NULL,
                duration REAL NOT NULL,
                card_json TEXT NOT NULL,
                content_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS retired_cards (
                card_uid TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL UNIQUE,
                original_row_json TEXT NOT NULL,
                intent_vec BLOB,
                utterance_vec BLOB,
                reason TEXT NOT NULL,
                retired_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS cards_vec USING vec0(
                card_uid TEXT PRIMARY KEY,
                intent_vec float[{dim}] distance_metric=cosine,
                utterance_vec float[{dim}] distance_metric=cosine
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS bandit_arms (
                discourse_tag TEXT NOT NULL,
                card_uid TEXT NOT NULL,
                alpha REAL NOT NULL DEFAULT 2.0,
                beta REAL NOT NULL DEFAULT 1.0,
                impressions INTEGER NOT NULL DEFAULT 0,
                accepts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (discourse_tag, card_uid)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS episodic_memories (
                mem_id TEXT PRIMARY KEY,
                mem_type TEXT NOT NULL,
                trigger_text TEXT NOT NULL,
                rejected_card_uid TEXT,
                chosen_card_uid TEXT,
                rule_note TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """,
            f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_vec USING vec0(
                mem_id TEXT PRIMARY KEY,
                trigger_vec float[{dim}] distance_metric=cosine
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS eval_runs (
                run_id TEXT PRIMARY KEY,
                policy_version TEXT NOT NULL,
                dataset_hash TEXT NOT NULL,
                recall_at_3 REAL NOT NULL,
                hit_at_1 REAL NOT NULL,
                subbeat_mae REAL NOT NULL,
                promoted INTEGER NOT NULL DEFAULT 0,
                metrics_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS feedback_events (
                event_id TEXT PRIMARY KEY,
                session_only INTEGER NOT NULL DEFAULT 0,
                result_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS review_sessions (
                session_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('draft', 'finalized')),
                segments_json TEXT NOT NULL,
                final_selection_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
        )
        # Execute each DDL individually instead of executescript() so BEGIN IMMEDIATE stays atomic
        with self.transaction() as conn:
            for ddl in ddl_statements:
                conn.execute(ddl)

    def upsert_card_idempotent(
        self,
        card: ChoreographyCard,
        *,
        author: str,
        content_hash: str,
        intent_vec: Sequence[float],
        utterance_vec: Sequence[float],
    ) -> bool:
        """原子写入或更新卡片；若 content_hash 已存在则幂等跳过并返回 False。"""
        if len(intent_vec) != self.embed_dim or len(utterance_vec) != self.embed_dim:
            raise ValueError(f"向量维度必须等于 embed_dim={self.embed_dim}")

        now = utc_now_iso()
        packed_intent = pack_vector(intent_vec)
        packed_utterance = pack_vector(utterance_vec)

        with self.transaction() as conn:
            if conn.execute(
                "SELECT 1 FROM retired_cards WHERE card_uid = ? OR content_hash = ?",
                (card.card_uid, content_hash),
            ).fetchone() is not None:
                return False
            existing = conn.execute(
                "SELECT 1 FROM cards WHERE content_hash = ?",
                (content_hash,),
            ).fetchone()
            if existing is not None:
                return False

            conn.execute(
                _UPSERT_CARD_SQL,
                (
                    card.card_uid,
                    card.id,
                    author,
                    card.title,
                    card.intent,
                    json.dumps(card.tags, ensure_ascii=False),
                    json.dumps(card.materials, ensure_ascii=False),
                    card.cue_chain,
                    card.duration,
                    card.model_dump_json(),
                    content_hash,
                    now,
                ),
            )
            conn.execute("DELETE FROM cards_vec WHERE card_uid = ?", (card.card_uid,))
            conn.execute(
                "INSERT INTO cards_vec (card_uid, intent_vec, utterance_vec) VALUES (?, ?, ?)",
                (card.card_uid, packed_intent, packed_utterance),
            )
            return True

    def retire_card(self, card_uid: str, *, reason: str) -> bool:
        """Remove a card from live retrieval and keep an exact recovery record."""
        with self.transaction() as conn:
            card = conn.execute("SELECT * FROM cards WHERE card_uid = ?", (card_uid,)).fetchone()
            if card is None:
                return False
            vectors = conn.execute(
                "SELECT intent_vec, utterance_vec FROM cards_vec WHERE card_uid = ?",
                (card_uid,),
            ).fetchone()
            intent_vec, utterance_vec = tuple(vectors) if vectors is not None else (None, None)
            conn.execute(
                """INSERT INTO retired_cards (
                    card_uid, content_hash, original_row_json, intent_vec, utterance_vec,
                    reason, retired_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (card_uid, card["content_hash"], json.dumps(dict(card), ensure_ascii=False),
                 intent_vec, utterance_vec, reason, utc_now_iso()),
            )
            conn.execute("DELETE FROM cards_vec WHERE card_uid = ?", (card_uid,))
            conn.execute("DELETE FROM cards WHERE card_uid = ?", (card_uid,))
            return True

    def count_cards(self) -> int:
        with self.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM cards").fetchone()
            return int(row["cnt"])

    def has_content_hash(self, content_hash: str) -> bool:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM cards WHERE content_hash = ? "
                "UNION ALL SELECT 1 FROM retired_cards WHERE content_hash = ?",
                (content_hash, content_hash),
            ).fetchone()
            return row is not None

    def get_card(self, card_uid: str) -> ChoreographyCard | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT card_json FROM cards WHERE card_uid = ?",
                (card_uid,),
            ).fetchone()
            if row is None:
                return None
            return ChoreographyCard.model_validate_json(row["card_json"])

    def list_cards(self) -> list[ChoreographyCard]:
        with self.connection() as conn:
            rows = conn.execute("SELECT card_json FROM cards ORDER BY created_at, card_uid").fetchall()
            return [ChoreographyCard.model_validate_json(r["card_json"]) for r in rows]

    def list_tables(self) -> set[str]:
        with self.connection() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            return {str(r["name"]) for r in rows}

    def journal_mode(self) -> str:
        with self.connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower()

    # ------------------------------------------------------------------
    # Day 4: Contextual Bandit arms & Episodic Disambiguation Memories
    # ------------------------------------------------------------------

    def get_bandit_arms(
        self,
        discourse_tag: str,
        card_uids: Sequence[str],
    ) -> dict[str, BanditArm]:
        """批量读取指定修辞场景下的 Bandit(alpha, beta)；未入库新卡自动赋予乐观先验 Beta(2.0, 1.0)。"""
        unique_uids = list(dict.fromkeys(card_uids))
        if not unique_uids:
            return {}

        arms: dict[str, BanditArm] = {
            uid: BanditArm(discourse_tag=discourse_tag, card_uid=uid) for uid in unique_uids
        }
        placeholders = ",".join("?" for _ in unique_uids)
        sql = f"""
            SELECT discourse_tag, card_uid, alpha, beta, impressions, accepts
            FROM bandit_arms
            WHERE discourse_tag = ? AND card_uid IN ({placeholders})
        """
        with self.connection() as conn:
            rows = conn.execute(sql, [discourse_tag, *unique_uids]).fetchall()

        for row in rows:
            uid = str(row["card_uid"])
            arms[uid] = BanditArm(
                discourse_tag=str(row["discourse_tag"]),
                card_uid=uid,
                alpha=float(row["alpha"]),
                beta=float(row["beta"]),
                impressions=int(row["impressions"]),
                accepts=int(row["accepts"]),
            )
        return arms

    def update_bandit_arm(
        self,
        discourse_tag: str,
        card_uid: str,
        *,
        delta_alpha: float = 0.0,
        delta_beta: float = 0.0,
        impressions_inc: int = 1,
        accepts_inc: int = 0,
        connection: sqlite3.Connection | None = None,
    ) -> BanditArm:
        """原子执行 Beta 共轭后验增量更新：alpha += delta_alpha, beta += delta_beta。"""
        if delta_alpha < 0.0 or delta_beta < 0.0:
            raise ValueError("Beta 后验增量 delta_alpha 与 delta_beta 不能为负数")

        now = utc_now_iso()
        init_alpha = DEFAULT_PRIOR_ALPHA + delta_alpha
        init_beta = DEFAULT_PRIOR_BETA + delta_beta

        upsert_sql = """
            INSERT INTO bandit_arms (
                discourse_tag, card_uid, alpha, beta, impressions, accepts, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(discourse_tag, card_uid) DO UPDATE SET
                alpha = bandit_arms.alpha + ?,
                beta = bandit_arms.beta + ?,
                impressions = bandit_arms.impressions + ?,
                accepts = bandit_arms.accepts + ?,
                updated_at = excluded.updated_at
        """
        with (nullcontext(connection) if connection is not None else self.transaction()) as conn:
            conn.execute(
                upsert_sql,
                (
                    discourse_tag,
                    card_uid,
                    init_alpha,
                    init_beta,
                    impressions_inc,
                    accepts_inc,
                    now,
                    delta_alpha,
                    delta_beta,
                    impressions_inc,
                    accepts_inc,
                ),
            )
            row = conn.execute(
                """
                SELECT discourse_tag, card_uid, alpha, beta, impressions, accepts
                FROM bandit_arms
                WHERE discourse_tag = ? AND card_uid = ?
                """,
                (discourse_tag, card_uid),
            ).fetchone()

        assert row is not None
        return BanditArm(
            discourse_tag=str(row["discourse_tag"]),
            card_uid=str(row["card_uid"]),
            alpha=float(row["alpha"]),
            beta=float(row["beta"]),
            impressions=int(row["impressions"]),
            accepts=int(row["accepts"]),
        )

    def upsert_memory(
        self,
        memory: EpisodicMemory,
        *,
        trigger_vec: Sequence[float] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        """写入或更新一条辨析规则（disambiguation）或人工换卡错题记忆（edit_diff）。"""
        if memory.mem_type not in ("disambiguation", "edit_diff"):
            raise ValueError(f"不支持的 mem_type: {memory.mem_type}")
        if trigger_vec is not None and len(trigger_vec) != self.embed_dim:
            raise ValueError(f"trigger_vec 维度必须等于 embed_dim={self.embed_dim}")

        created_at = memory.created_at or utc_now_iso()
        sql = """
            INSERT INTO episodic_memories (
                mem_id, mem_type, trigger_text, rejected_card_uid,
                chosen_card_uid, rule_note, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(mem_id) DO UPDATE SET
                mem_type = excluded.mem_type,
                trigger_text = excluded.trigger_text,
                rejected_card_uid = excluded.rejected_card_uid,
                chosen_card_uid = excluded.chosen_card_uid,
                rule_note = excluded.rule_note,
                active = excluded.active,
                created_at = excluded.created_at
        """
        with (nullcontext(connection) if connection is not None else self.transaction()) as conn:
            conn.execute(
                sql,
                (
                    memory.mem_id,
                    memory.mem_type,
                    memory.trigger_text,
                    memory.rejected_card_uid,
                    memory.chosen_card_uid,
                    memory.rule_note,
                    1 if memory.active else 0,
                    created_at,
                ),
            )
            if trigger_vec is not None:
                conn.execute("DELETE FROM memories_vec WHERE mem_id = ?", (memory.mem_id,))
                conn.execute(
                    "INSERT INTO memories_vec (mem_id, trigger_vec) VALUES (?, ?)",
                    (memory.mem_id, pack_vector(trigger_vec)),
                )

    def find_relevant_memories(self, card_uids: Sequence[str]) -> list[EpisodicMemory]:
        """查询与候选卡片集合关联的所有激活态（active=1）辨析规则与错题记忆，按时间倒序排列。"""
        unique_uids = list(dict.fromkeys(card_uids))
        if not unique_uids:
            return []

        placeholders = ",".join("?" for _ in unique_uids)
        sql = f"""
            SELECT mem_id, mem_type, trigger_text, rejected_card_uid,
                   chosen_card_uid, rule_note, active, created_at
            FROM episodic_memories
            WHERE active = 1
              AND (rejected_card_uid IN ({placeholders}) OR chosen_card_uid IN ({placeholders}))
            ORDER BY created_at DESC, mem_id ASC
        """
        with self.connection() as conn:
            rows = conn.execute(sql, [*unique_uids, *unique_uids]).fetchall()

        return [
            EpisodicMemory(
                mem_id=str(r["mem_id"]),
                mem_type=str(r["mem_type"]),
                trigger_text=str(r["trigger_text"]),
                rejected_card_uid=str(r["rejected_card_uid"]) if r["rejected_card_uid"] else None,
                chosen_card_uid=str(r["chosen_card_uid"]) if r["chosen_card_uid"] else None,
                rule_note=str(r["rule_note"]),
                active=bool(r["active"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def match_contextual_memories(
        self,
        query_vec: Sequence[float],
        card_uids: Sequence[str],
        *,
        min_sim: float = 0.35,
    ) -> list[tuple[EpisodicMemory, float]]:
        """检索与当前查询向量余弦相似度 >= min_sim 且关联候选集的激活态对比记忆。"""
        unique_uids = list(dict.fromkeys(card_uids))
        if not unique_uids or len(query_vec) != self.embed_dim:
            return []

        placeholders = ",".join("?" for _ in unique_uids)
        sql = f"""
            SELECT m.mem_id, m.mem_type, m.trigger_text, m.rejected_card_uid,
                   m.chosen_card_uid, m.rule_note, m.active, m.created_at,
                   1.0 - vec_distance_cosine(v.trigger_vec, ?) AS sim
            FROM episodic_memories m
            JOIN memories_vec v ON m.mem_id = v.mem_id
            WHERE m.active = 1
              AND (m.rejected_card_uid IN ({placeholders}) OR m.chosen_card_uid IN ({placeholders}))
        """
        params = [pack_vector(query_vec), *unique_uids, *unique_uids]
        with self.connection() as conn:
            rows = conn.execute(sql, params).fetchall()

        matched: list[tuple[EpisodicMemory, float]] = []
        for r in rows:
            sim = float(r["sim"])
            if sim >= min_sim:
                matched.append(
                    (
                        EpisodicMemory(
                            mem_id=str(r["mem_id"]),
                            mem_type=str(r["mem_type"]),
                            trigger_text=str(r["trigger_text"]),
                            rejected_card_uid=(
                                str(r["rejected_card_uid"]) if r["rejected_card_uid"] else None
                            ),
                            chosen_card_uid=(
                                str(r["chosen_card_uid"]) if r["chosen_card_uid"] else None
                            ),
                            rule_note=str(r["rule_note"]),
                            active=bool(r["active"]),
                            created_at=str(r["created_at"]),
                        ),
                        sim,
                    )
                )
        matched.sort(key=lambda item: item[1], reverse=True)
        return matched

    # ------------------------------------------------------------------
    # Day 8–10: Idempotent Feedback Events & Evaluation Run Ledger
    # ------------------------------------------------------------------

    def get_feedback_event(
        self, event_id: str, *, connection: sqlite3.Connection | None = None
    ) -> str | None:
        with (nullcontext(connection) if connection is not None else self.connection()) as conn:
            row = conn.execute(
                "SELECT result_json FROM feedback_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            return str(row["result_json"]) if row is not None else None

    def save_feedback_event(
        self,
        event_id: str,
        *,
        session_only: bool,
        result_json: str,
        connection: sqlite3.Connection | None = None,
    ) -> None:
        now = utc_now_iso()
        with (nullcontext(connection) if connection is not None else self.transaction()) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO feedback_events (
                    event_id, session_only, result_json, created_at
                ) VALUES (?, ?, ?, ?)
                """,
                (event_id, 1 if session_only else 0, result_json, now),
            )

    def create_review_session(self, session_id: str, title: str, segments_json: str) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO review_sessions (
                    session_id, title, status, segments_json, created_at, updated_at
                ) VALUES (?, ?, 'draft', ?, ?, ?)
                """,
                (session_id, title, segments_json, now, now),
            )

    def get_review_session(
        self, session_id: str, *, connection: sqlite3.Connection | None = None
    ) -> sqlite3.Row | None:
        with (nullcontext(connection) if connection is not None else self.connection()) as conn:
            return conn.execute(
                "SELECT * FROM review_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()

    def list_review_sessions(self, *, limit: int, offset: int) -> list[sqlite3.Row]:
        with self.connection() as conn:
            return conn.execute(
                """
                SELECT session_id, title, status, created_at, updated_at,
                       json_array_length(segments_json) AS segment_count,
                       (SELECT COUNT(*) FROM json_each(segments_json)
                        WHERE json_extract(value, '$.selected_card_uid') IS NOT NULL)
                           AS selected_count
                FROM review_sessions
                ORDER BY updated_at DESC, rowid DESC LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()

    def update_review_session(
        self,
        connection: sqlite3.Connection,
        session_id: str,
        segments_json: str,
        *,
        final_selection_json: str | None = None,
    ) -> None:
        connection.execute(
            """
            UPDATE review_sessions
            SET segments_json = ?, final_selection_json = ?, status = ?, updated_at = ?
            WHERE session_id = ? AND status = 'draft'
            """,
            (
                segments_json, final_selection_json,
                "finalized" if final_selection_json is not None else "draft",
                utc_now_iso(), session_id,
            ),
        )

    def record_eval_run(self, record: EvalRunRecord) -> None:
        created_at = record.created_at or utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO eval_runs (
                    run_id, policy_version, dataset_hash, recall_at_3,
                    hit_at_1, subbeat_mae, promoted, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    policy_version = excluded.policy_version,
                    dataset_hash = excluded.dataset_hash,
                    recall_at_3 = excluded.recall_at_3,
                    hit_at_1 = excluded.hit_at_1,
                    subbeat_mae = excluded.subbeat_mae,
                    promoted = excluded.promoted,
                    metrics_json = excluded.metrics_json,
                    created_at = excluded.created_at
                """,
                (
                    record.run_id,
                    record.policy_version,
                    record.dataset_hash,
                    record.recall_at_3,
                    record.hit_at_1,
                    record.subbeat_mae,
                    1 if record.promoted else 0,
                    record.metrics_json,
                    created_at,
                ),
            )

    def list_eval_runs(self, limit: int = 20) -> list[EvalRunRecord]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT run_id, policy_version, dataset_hash, recall_at_3,
                       hit_at_1, subbeat_mae, promoted, metrics_json, created_at
                FROM eval_runs
                ORDER BY created_at DESC, run_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        return [
            EvalRunRecord(
                run_id=str(r["run_id"]),
                policy_version=str(r["policy_version"]),
                dataset_hash=str(r["dataset_hash"]),
                recall_at_3=float(r["recall_at_3"]),
                hit_at_1=float(r["hit_at_1"]),
                subbeat_mae=float(r["subbeat_mae"]),
                promoted=bool(r["promoted"]),
                metrics_json=str(r["metrics_json"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
