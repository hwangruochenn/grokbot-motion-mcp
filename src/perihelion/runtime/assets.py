"""Project-scoped pull queue for GrokBot. Asset bytes stay in a host-owned catalog."""

import json
from time import time

from .models import Candidate
from .ports import reply
from .store import dump, uid


class AssetInbox:
    def __init__(self, runtime, verify_candidate):
        self.rt = runtime
        self.verify = verify_candidate
        with runtime.store.tx() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS asset_jobs(
                job TEXT PRIMARY KEY, project TEXT, run TEXT, revision INTEGER, attempt TEXT,
                query TEXT, lease TEXT, expires REAL, answer TEXT, UNIQUE(run,revision,query))""")

    def search(self, query):
        with self.rt.store.tx() as c:
            x = self.rt.store.load(c, query.run_id)
            s = x.state
            if not x.work or s.attempt_id != query.attempt_id or s.execution != "live":
                return reply(query, "blocked", code="SUPERSEDED")
            key = (query.run_id, query.revision, dump(query.input))
            row = c.execute(
                "SELECT * FROM asset_jobs WHERE run=? AND revision=? AND query=?", key
            ).fetchone()
            if row and row["answer"]:
                items = json.loads(row["answer"])
            else:
                c.execute(
                    """INSERT INTO asset_jobs VALUES(?,?,?,?,?,?,NULL,NULL,NULL)
                 ON CONFLICT(run,revision,query) DO UPDATE SET attempt=excluded.attempt""",
                    (uid(), s.project_id, s.run_id, s.revision, query.attempt_id, key[2]),
                )
                return reply(query, "blocked", code="ASSET_PENDING")
        if not all(self.verify(s.project_id, Candidate.model_validate(i)) is True for i in items):
            return reply(query, "blocked", code="ASSET_UNVERIFIED")
        return reply(query, output={"candidates": items})

    def _current(self, c, row):
        x = self.rt.store.load(c, row["run"])
        s = x.state
        if (
            s.wait_reason == "ASSET_PENDING"
            and s.attempt_id == row["attempt"]
            and s.revision == row["revision"]
            and s.execution == "live"
            and x.pending
        ):
            return x
        return None

    def claim(self, project):
        with self.rt.store.tx() as c:
            for row in c.execute(
                "SELECT * FROM asset_jobs WHERE project=? AND answer IS NULL AND (lease IS NULL OR expires<=?) ORDER BY rowid",
                (project, time()),
            ):
                x = self._current(c, row)
                if not x:
                    continue
                lease = uid()
                c.execute(
                    "UPDATE asset_jobs SET lease=?,expires=? WHERE job=?",
                    (lease, time() + 600, row["job"]),
                )
                return {
                    "job_id": row["job"],
                    "lease": lease,
                    "group_id": x.state.group_id,
                    "revision": row["revision"],
                    "query": json.loads(row["query"]),
                }
        return {}

    def report(self, project, job, lease, candidates):
        if not lease or not 1 <= len(candidates) <= 12:
            raise ValueError("invalid submission")
        items = [Candidate.model_validate(i) for i in candidates]
        if any(i.candidate_set_id != job for i in items) or len({i.asset_id for i in items}) != len(
            items
        ):
            raise ValueError("invalid candidate set")
        with self.rt.store.tx() as c:
            row = c.execute(
                "SELECT * FROM asset_jobs WHERE project=? AND job=? AND lease=? AND expires>? AND answer IS NULL",
                (project, job, lease, time()),
            ).fetchone()
            if not row or not (x := self._current(c, row)):
                return False
            c.execute(
                "UPDATE asset_jobs SET answer=? WHERE job=?",
                (dump([i.model_dump() for i in items]), job),
            )
            self.rt._queue(c, x, ["search"], x.pending["payload"])
            self.rt._save(c, x)
            return True
