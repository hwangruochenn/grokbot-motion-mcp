"""Local durable runtime. Transactions never span a provider call."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic import Field

from .graph import ExecutionPlan
from .models import AgentState, Model, Ref, RunEvent


def uid():
    return uuid4().hex


def dump(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def digest(data):
    return sha256(data).hexdigest()


def confined(root, relative):
    root = Path(root).resolve(strict=True)
    if (
        not isinstance(relative, str)
        or not relative
        or Path(relative).anchor
        or ":" in relative
        or ".." in Path(relative).parts
    ):
        raise ValueError("invalid artifact path")
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("artifact outside root")
    return path


class Conflict(ValueError):
    def __init__(self, s, reason="version conflict"):
        self.detail = {"message": reason, "state_version": s.state_version, "revision": s.revision}
        super().__init__(reason)


class Snapshot(Model):
    state: AgentState
    graph: ExecutionPlan | None = None
    work: dict | None = None
    pending: dict | None = None
    checked_previews: dict[str, str] = Field(default_factory=dict)
    candidates: list[dict] = Field(default_factory=list)
    original_status: str = "planning"
    last_failure: str | None = None
    preview_size: dict | None = None
    frozen: str | None = None
    last_unknown: str | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS v4_state(scope TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS v4_log(scope TEXT, seq INTEGER, body TEXT, snapshot TEXT, PRIMARY KEY(scope,seq));
CREATE TABLE IF NOT EXISTS v41_observation_outbox(
 obs_seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
 event_id TEXT NOT NULL UNIQUE, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS v41_obs_scope ON v41_observation_outbox(scope,obs_seq);
CREATE TABLE IF NOT EXISTS v41_memory_context(
 scope TEXT NOT NULL, ref TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(scope,ref));
CREATE TABLE IF NOT EXISTS v43_memory_routes(
 scope TEXT NOT NULL, ref TEXT NOT NULL, at TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(scope,ref));
CREATE TABLE IF NOT EXISTS v41_sources(
 scope TEXT NOT NULL, attempt TEXT NOT NULL, sha256 TEXT NOT NULL,
 PRIMARY KEY(scope,attempt));
CREATE TABLE IF NOT EXISTS v41_work(
 scope TEXT NOT NULL, attempt TEXT NOT NULL, phase TEXT NOT NULL,
 owner TEXT, epoch INTEGER NOT NULL DEFAULT 0, expires REAL NOT NULL DEFAULT 0,
 thread_id TEXT, turn_id TEXT, PRIMARY KEY(scope,attempt));
CREATE TABLE IF NOT EXISTS v41_reviews(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, review_id TEXT NOT NULL,
 attempt TEXT NOT NULL, shot TEXT NOT NULL, use_id TEXT NOT NULL,
 fingerprint TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(scope,review_id));
CREATE INDEX IF NOT EXISTS v41_review_target ON v41_reviews(scope,attempt,shot,use_id,seq);
CREATE TABLE IF NOT EXISTS runs(run TEXT PRIMARY KEY, version INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(run TEXT, version INTEGER, data TEXT, PRIMARY KEY(run,version));
CREATE TABLE IF NOT EXISTS commands(scope TEXT, id TEXT, fingerprint TEXT, response TEXT, PRIMARY KEY(scope,id));
CREATE TABLE IF NOT EXISTS events(run TEXT, seq INTEGER, id TEXT UNIQUE, body TEXT, delivered INTEGER DEFAULT 0, PRIMARY KEY(run,seq));
CREATE TABLE IF NOT EXISTS dependencies(attempt TEXT PRIMARY KEY, fingerprint TEXT);
CREATE TABLE IF NOT EXISTS reconciled(attempt TEXT PRIMARY KEY, response TEXT);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, run TEXT, step TEXT, lease REAL, request TEXT, response TEXT);
CREATE TABLE IF NOT EXISTS feedback(run TEXT, id TEXT, body TEXT, PRIMARY KEY(run,id));
CREATE TABLE IF NOT EXISTS confirmations(run TEXT, revision INTEGER, body TEXT, PRIMARY KEY(run,revision));
CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY,project TEXT,mode TEXT,owner TEXT,kind TEXT,sha TEXT,path TEXT,revision INTEGER);
CREATE TABLE IF NOT EXISTS plans(project TEXT,grp TEXT,revision INTEGER,mode TEXT,sha TEXT, PRIMARY KEY(project,grp,revision,mode));
"""


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / "runtime.sqlite3"
        with closing(sqlite3.connect(self.db, timeout=10, isolation_level=None)) as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def tx(self, write=True):
        c = sqlite3.connect(self.db, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield c
            c.commit()
        finally:
            c.close()

    def load(self, c, run):
        row = c.execute("SELECT data FROM runs WHERE run=?", (run,)).fetchone()
        if not row:
            raise LookupError("unknown run")
        return Snapshot.model_validate_json(row[0])

    def get(self, run):
        with self.tx(False) as c:
            return self.load(c, run)

    def emit(self, c, s, kind, actor="system", **payload):
        s.last_seq += 1
        event = RunEvent(
            schema_version="run_event.v1",
            event_id=uid(),
            run_id=s.run_id,
            seq=s.last_seq,
            project_id=s.project_id,
            group_id=s.group_id,
            revision=s.revision,
            step_id=s.step_id,
            attempt_id=s.attempt_id,
            execution=s.execution,
            actor=actor,
            type=kind,
            at=datetime.now(UTC).isoformat(),
            payload=payload,
        )
        c.execute(
            "INSERT INTO events(run,seq,id,body) VALUES(?,?,?,?)",
            (s.run_id, s.last_seq, event.event_id, event.model_dump_json()),
        )

    def save(self, c, snap, actions):
        s = snap.state
        s.next_actions = actions
        s.state_version += 1
        data = Snapshot.model_validate(snap).model_dump_json()
        key = (s.run_id, s.state_version, data)
        if s.state_version == 1:
            c.execute("INSERT INTO runs VALUES(?,?,?)", key)
        elif not c.execute(
            "UPDATE runs SET data=?,version=? WHERE run=? AND version=?",
            (data, s.state_version, s.run_id, s.state_version - 1),
        ).rowcount:
            raise Conflict(self.load(c, s.run_id).state)
        c.execute("INSERT INTO checkpoints VALUES(?,?,?)", key)

    def events(self, run, after=0, limit=100):
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("bad cursor")
        with self.tx(False) as c:
            self.load(c, run)
            items = [
                json.loads(r[0])
                for r in c.execute(
                    "SELECT body FROM events WHERE run=? AND seq>? ORDER BY seq LIMIT ?",
                    (run, after, limit),
                )
            ]
            return {"items": items, "next_after": items[-1]["seq"] if items else after}

    def flush(self, sink, limit=100):
        # The events table doubles as an outbox. M9 deduplicates by event_id.
        with self.tx(False) as c:
            rows = c.execute(
                "SELECT id,body FROM events WHERE delivered=0 ORDER BY rowid LIMIT ?", (limit,)
            ).fetchall()
        n = 0
        for event_id, body in rows:
            try:
                ack = sink.append(json.loads(body))
                if ack.get("event_id") != event_id or ack.get("accepted") is not True:
                    break
            except Exception:  # noqa: BLE001 -- preserve pending outbox
                break
            with self.tx() as c:
                c.execute("UPDATE events SET delivered=1 WHERE id=?", (event_id,))
            n += 1
        return n

    def put(self, c, project, mode, kind, data, revision, owner=None):
        h = digest(data)
        ref = Ref(artifact_id=uid(), sha256=h, kind=kind)
        path = self.root / mode / ref.artifact_id
        path.parent.mkdir(exist_ok=True)
        if path.parent.resolve() != path.parent:
            raise ValueError("unexpected storage root")
        with path.open("xb") as f:
            f.write(data)
        c.execute(
            "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)",
            (
                ref.artifact_id,
                project,
                mode,
                owner,
                kind,
                h,
                str(path.relative_to(self.root)),
                revision,
            ),
        )
        return ref

    def read(self, c, s, artifact, revision=None):
        row = c.execute("SELECT * FROM artifacts WHERE id=?", (artifact,)).fetchone()
        if (
            not row
            or row["project"] != s.project_id
            or row["mode"] != s.execution
            or (
                row["owner"] != getattr(s, "run_id", None)
                and not (row["owner"] is None and artifact == s.plan_ref.artifact_id)
            )
            or (revision is not None and row["revision"] != revision)
        ):
            raise LookupError("unknown artifact")
        data = confined(self.root, row["path"]).read_bytes()
        if digest(data) != row["sha"]:
            raise ValueError("artifact changed")
        return Ref(artifact_id=artifact, kind=row["kind"], sha256=row["sha"]), data
