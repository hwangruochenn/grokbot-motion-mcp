"""Local ledger. Only trusted Studio files and M7 stores supply events."""

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from perihelion.runtime.models import RunEvent


class StudioEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)
    schema_version: Literal["studio_event.v1"]
    event_id: str
    project_id: str
    job_id: str
    workflow_run_id: str
    segment_id: str | None = None
    revision_id: str | None = None
    parent_revision_id: str | None = None
    actor: Literal["user", "system", "agent", "tool"]
    type: str
    at: AwareDatetime
    payload: dict = Field(default_factory=dict)


def encode(data):
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest(data):
    return sha256(encode(data).encode()).hexdigest()


SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS workflows(
 workflow TEXT PRIMARY KEY,project TEXT NOT NULL,job TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources(
 source TEXT PRIMARY KEY,workflow TEXT NOT NULL REFERENCES workflows,
 segment TEXT,revision TEXT,cursor INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
 position INTEGER PRIMARY KEY,event_id TEXT UNIQUE NOT NULL,
 source TEXT NOT NULL REFERENCES sources,seq INTEGER NOT NULL,
 at TEXT NOT NULL,kind TEXT NOT NULL,segment TEXT,revision TEXT,
 body TEXT NOT NULL,UNIQUE(source,seq));
CREATE INDEX IF NOT EXISTS event_segment ON events(segment,revision);
CREATE TABLE IF NOT EXISTS snapshots(
 position INTEGER PRIMARY KEY,workflow TEXT NOT NULL REFERENCES workflows,
 version INTEGER NOT NULL,segment TEXT NOT NULL,revision TEXT NOT NULL,
 hash TEXT NOT NULL,body TEXT NOT NULL,UNIQUE(workflow,segment,revision,hash));
CREATE TABLE IF NOT EXISTS gaps(job TEXT PRIMARY KEY,error TEXT NOT NULL);
PRAGMA user_version=1;
COMMIT;
"""


class Ledger:
    def __init__(self, path="data/observability.db"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise ValueError("unsupported ledger version")
            if not version:
                db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def rows(self, sql, *args):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute(sql, args)]

    @staticmethod
    def _link(db, workflow, project, job):
        db.execute("INSERT OR IGNORE INTO workflows VALUES(?,?,?)", (workflow, project, job))
        if tuple(
            db.execute("SELECT project,job FROM workflows WHERE workflow=?", (workflow,)).fetchone()
        ) != (project, job):
            raise ValueError("workflow ownership conflict")

    @staticmethod
    def _page(db, source, workflow, segment, revision, items, after=0):
        db.execute(
            "INSERT OR IGNORE INTO sources VALUES(?,?,?,?,0)", (source, workflow, segment, revision)
        )
        owner, seg, rev, cursor = db.execute(
            "SELECT * FROM sources WHERE source=?", (source,)
        ).fetchone()[1:]
        if (owner, seg, rev) != (workflow, segment, revision) or after > cursor:
            raise ValueError("source ownership or cursor conflict")
        count = 0
        for seq, item in enumerate(items, after + 1):
            if item.get("seq", seq) != seq:
                raise ValueError("sequence gap")
            body = encode(item)
            if seq <= cursor:
                old = db.execute(
                    "SELECT body FROM events WHERE source=? AND seq=?", (source, seq)
                ).fetchone()
                if not old or old[0] != body:
                    raise ValueError("changed event")
                continue
            at = datetime.fromisoformat(item["at"])
            if at.utcoffset() is None:
                raise ValueError("missing timezone")
            db.execute(
                "INSERT INTO events(event_id,source,seq,at,kind,segment,revision,body) VALUES(?,?,?,?,?,?,?,?)",
                (
                    item["event_id"],
                    source,
                    seq,
                    at.astimezone(UTC).isoformat(),
                    item["type"],
                    item.get("segment_id", segment),
                    item.get("revision_id", revision),
                    body,
                ),
            )
            count += 1
        db.execute("UPDATE sources SET cursor=cursor+? WHERE source=?", (count, source))
        return count

    @staticmethod
    def _runtime(db, run, workflow, segment, revision, items, after=0):
        for item in items:
            if RunEvent.model_validate(item).run_id != run:
                raise ValueError("mixed M7 runs")
        return Ledger._page(db, "m7:" + run, workflow, segment, revision, items, after)

    def pull(self, store, run, workflow, segment, revision, limit=100):
        """Consume one page without touching M7's delivery flag."""
        rows = self.rows("SELECT cursor FROM sources WHERE source=?", "m7:" + run)
        after = rows[0]["cursor"] if rows else 0
        page = store.events(run, after, limit)
        if page["next_after"] != after + len(page["items"]):
            raise ValueError("bad M7 cursor")
        with self.transaction() as db:
            return self._runtime(db, run, workflow, segment, revision, page["items"], after)

    def ingest(self, path):
        path = Path(path)
        job = path.parent.name
        try:
            return self._ingest(path, job)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            with self.transaction() as db:
                db.execute("INSERT OR REPLACE INTO gaps VALUES(?,?)", (job, type(exc).__name__))
            raise

    def _ingest(self, path, job):
        d = json.loads(path.read_bytes())
        if d["id"] != job:
            raise ValueError("job mismatch")
        workflow = d.get("workflow_run_id") or "legacy:" + job
        events = []
        for raw in d.get("outbox", []):
            e = StudioEvent.model_validate(raw)
            if (e.project_id, e.job_id, e.workflow_run_id) != (job, job, workflow):
                raise ValueError("foreign event")
            events.append(e.model_dump(mode="json"))
        parts = list(d["parts"])
        known = {p.get("revision_id") for p in parts}
        for e in events:
            rev = e["revision_id"]
            if rev and rev not in known and rev.isalnum():
                file = path.with_name(rev + ".json")
                if file.is_file() and not file.is_symlink():
                    p = json.loads(file.read_bytes())
                    if (p["revision_id"], p["segment_id"]) != (rev, e["segment_id"]):
                        raise ValueError("snapshot mismatch")
                    parts.append(p)
                    known.add(rev)
        with self.transaction() as db:
            self._link(db, workflow, job, job)
            source = "studio:" + workflow
            n = self._page(db, source, workflow, None, None, events)
            if db.execute("SELECT cursor FROM sources WHERE source=?", (source,)).fetchone()[
                0
            ] > len(events):
                raise ValueError("truncated outbox")
            for i, p in enumerate(parts):
                seg = p.get("segment_id") or f"legacy:{job}:{i}"
                rev = p.get("revision_id") or "legacy_snapshot"
                snap = {
                    k: v for k, v in p.items() if k not in ("events", "path", "error", "failure")
                }
                db.execute(
                    "INSERT OR IGNORE INTO snapshots(workflow,version,segment,revision,hash,body) VALUES(?,?,?,?,?,?)",
                    (workflow, d.get("version", 0), seg, rev, digest(snap), encode(snap)),
                )
                if items := p.get("events"):
                    run = items[0]["run_id"]
                    # M8 can retain a previous preview across edits or legacy adoption.
                    previous = db.execute(
                        "SELECT workflow,segment,revision FROM sources WHERE source=?",
                        ("m7:" + run,),
                    ).fetchone()
                    mapping = (workflow, seg, rev)
                    if previous:
                        if not db.execute(
                            "SELECT 1 FROM workflows WHERE workflow=? AND job=?", (previous[0], job)
                        ).fetchone():
                            raise ValueError("foreign preview")
                        mapping = tuple(previous)
                    n += self._runtime(db, run, *mapping, items)
            db.execute("DELETE FROM gaps WHERE job=?", (job,))
            return n

    def timeline(self, workflow, after=0, limit=100):
        return self.rows(
            """SELECT position,source,seq,at,kind,events.segment,events.revision,event_id
            FROM events JOIN sources USING(source) WHERE workflow=? AND position>? ORDER BY position LIMIT ?""",
            workflow,
            after,
            limit,
        )

    def revisions(self, workflow, segment):
        rows = self.rows(
            """SELECT revision,hash,body,version FROM snapshots WHERE workflow=? AND segment=? ORDER BY position""",
            workflow,
            segment,
        )
        by_rev = {r["revision"]: json.loads(r["body"]) for r in rows}
        for r in rows:
            body = json.loads(r.pop("body"))
            parent = r["parent"] = body.get("parent_revision_id")
            old = by_rev.get(parent)
            r["changed_fields"] = (
                sorted(
                    k
                    for k in old.keys() | body.keys()
                    if k not in old or k not in body or old[k] != body[k]
                )
                if old is not None
                else None
            )
        return rows
