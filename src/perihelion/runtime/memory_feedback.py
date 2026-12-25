"""Join production snapshots to live human judgments. Never consulted by generation."""

import json
import sqlite3
from collections import Counter, defaultdict

from . import learning
from .store import digest, dump

LABELS = {
    "memory": {
        "follow": "适用且做到",
        "miss": "适用但遗漏",
        "ignore": "不适用且未干扰",
        "interfere": "不适用却干扰",
    },
    "memory_skip": {"correct_skip": "应当跳过", "false_skip": "本应选入"},
}


def item_id(job, track, identity):
    # Keep the original benchmark identity, including the exact historical rule and media.
    return digest(dump([job, track, identity]).encode())


def candidates(context):
    for rule in context.get("effective", []):
        yield "memory", rule
    for rule in context.get("skipped", []):
        if rule.get("reason") in ("explicit", "irrelevant", "semantic_skip", "topic", "retrieval", "unread"):
            yield "memory_skip", rule


def collect(db, scope, job, impacts):
    """Called within the memory panel's existing per-project read transaction."""
    completed = {}
    dispatched = {}
    for (raw,) in db.execute(
        "SELECT body FROM v4_log WHERE scope=? AND json_extract(body,'$.type') "
        "IN ('dispatched','production_result') ORDER BY seq",
        (scope,),
    ):
        event = json.loads(raw)
        p = event["payload"]
        aid = p["attempt_id"]
        if event["type"] == "dispatched":
            dispatched[aid] = p["group_id"]
        elif p["status"] == "completed" and aid in dispatched:
            completed[aid] = {"attempt": aid, "sha": p["preview_artifact_id"]}
    for ref, raw in db.execute("SELECT ref,body FROM v41_memory_context WHERE scope=?", (scope,)):
        for shot, context in json.loads(raw).items():
            for track, rule in candidates(context):
                if not rule.get("id") or not rule.get("version"):
                    continue
                row = {
                    "job": job,
                    "ref": ref,
                    "shot": shot,
                    "version": rule["version"],
                    "track": track,
                }
                if ref in completed:
                    row.update(
                        group=dispatched[ref],
                        item=item_id(job, track, [completed[ref], shot, rule]),
                        scenes=context.get("scenes", []),
                        signal=context.get("focus_signal"),
                    )
                impacts.setdefault(rule["id"], []).append(row)


def latest(owner):
    """Read once per panel. No creation of experiment DB, no notes or frozen-report votes."""
    path = owner / "experiments" / "studio.sqlite3"
    if not path.is_file():
        return {}
    if path.resolve() != owner.resolve() / "experiments" / "studio.sqlite3":
        return None
    try:
        with learning.readonly(path) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bench_labels'").fetchone():
                return {}
            return {
                (job, item): (version, value)
                for job, item, version, value in db.execute(
                    "SELECT job,item,version,json_extract(body,'$.value') FROM bench_labels "
                    "ORDER BY version"
                )
            }
    except sqlite3.Error:
        # An unavailable experiment store must not disable memory management.
        return None


def summarize(rows, votes):
    counts = Counter()
    jobs, groups = set(), set()
    judged = 0
    replay = Counter()
    for row in rows:
        version, value = votes.get((row["job"], row["item"]), (0, None))
        if value in LABELS[row["track"]]:
            jobs.add(row["job"])
            groups.add((row["job"], row["group"]))
            judged += 1
            if row["track"] == "memory" and row["signal"] is not None:
                replay["available"] += 1
                if row["signal"] in ("explicit", "irrelevant"):
                    replay["blocked"] += 1
                    if value in ("follow", "miss"):
                        replay["applicable"] += 1
                    elif value == "interfere":
                        replay["interference"] += 1
        elif value != "unknown":
            value = "pending"
        row.update(vote=value, vote_version=version)
        counts[value] += 1

    def rate(yes, no):
        n = counts[yes] + counts[no]
        return {
            "count": counts[yes],
            "eligible": n,
            "rate": round(counts[yes] / n, 4) if n else None,
        }

    return {
        "total": len(rows),
        "judged": judged,
        "projects": len(jobs),
        "groups": len(groups),
        "counts": dict(counts),
        "follow": rate("follow", "miss"),
        "interference": rate("interfere", "ignore"),
        "false_skip": rate("false_skip", "correct_skip"),
        "cases": rows,
        "replay": dict(replay),
    }


def attach(owner, rules, impacts):
    votes = latest(owner)
    for rule in rules:
        observations = impacts.get(rule["id"], [])
        rule["usage"] = [x for x in observations if x["track"] == "memory"]
        versions = defaultdict(list)
        for row in observations:
            if "item" in row:
                versions[row["version"]].append(row)
        versions.setdefault(rule["version"], [])
        rule["evaluations"] = (
            [
                dict(version=v, **summarize(versions[v], votes))
                for v in sorted(versions, reverse=True)
            ]
            if votes is not None
            else []
        )
    return votes is not None
