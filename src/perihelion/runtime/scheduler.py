"""Local priority scheduling, resource gates and coalescing of identical reads."""

import asyncio
import itertools
from collections import Counter

from .graph import ExecutionPlan
from .planning import TOOLS, LocalTask
from .store import digest, dump


class Scheduler:
    def __init__(self, runtime, *, capacity=None, workers=6):
        self.rt = runtime
        limits = {"check": 4, "render": 1, "asset": 1, "planner": 2, "codex": 1, "component": 1}
        limits.update(capacity or {})
        if min(*limits.values(), workers) < 1:
            raise ValueError("invalid capacity")
        self.slots = {k: asyncio.Semaphore(v) for k, v in limits.items()}
        self.workers = workers
        self.inflight = {}

    async def share(self, key, fn):
        if key not in self.inflight:
            job = asyncio.create_task(fn())
            self.inflight[key] = job
            job.add_done_callback(lambda _: self.inflight.pop(key, None))
        return await asyncio.shield(self.inflight[key])

    async def inspect(self, graph, handlers, scope):
        """Independent read branches run concurrently. Missing handlers fail closed."""
        graph = ExecutionPlan.model_validate(graph)
        if not scope or len(graph.tasks) > 8:
            raise ValueError("invalid inspection scope or size")
        for task in graph.tasks:
            LocalTask.model_validate(task.model_dump(include={"task_id", "kind", "depends_on"}))
        results = {}

        async def inspect_one(t):
            graph.change(t.task_id, "running")

            async def evaluate():
                async with self.slots["check"]:
                    return await asyncio.wait_for(
                        handlers[t.kind](), self.rt.limits.timeout_ms / 1000
                    )

            try:
                key = digest(dump([scope, graph.revision, t.kind]).encode())
                results[t.task_id] = await self.share(key, evaluate)
            except (KeyError, ValueError, RuntimeError, OSError):
                graph.change(t.task_id, "failed")
                return
            graph.change(t.task_id, "succeeded")

        while ready := graph.ready():
            await asyncio.gather(*(inspect_one(t) for t in ready))
        return graph, results

    async def run(self, runs, *, foreground=None, steps=32, policy=None):
        """One mutable step per run. A blocked group never holds a worker for human input."""
        if steps < 1:
            raise ValueError("steps must be positive")
        q = asyncio.PriorityQueue()
        seq = itertools.count()
        counts = Counter()
        errors = []
        runs = list(dict.fromkeys(runs))

        def enqueue(run):
            q.put_nowait((counts[run] + (0 if run == foreground else 2), next(seq), run))

        for run in runs:
            self.rt.recover(run)
            enqueue(run)

        async def worker():
            while True:
                _, _, run = await q.get()
                try:
                    x = self.rt.store.get(run)
                    if x.work and not x.state.attempt_id:
                        pool = TOOLS[x.work["op"]].pool
                        async with self.slots[pool]:
                            await asyncio.to_thread(self.rt.tick, run, expected_pool=pool)
                    elif policy and not x.work and x.state.status in ("blocked", "awaiting_review"):
                        if not await policy.advance(self, run):
                            continue
                    else:
                        continue
                    counts[run] += 1
                    if counts[run] < steps:
                        enqueue(run)
                except Exception as exc:  # noqa: BLE001 -- preserve errors after independent groups finish
                    errors.append(exc)
                finally:
                    q.task_done()

        tasks = [asyncio.create_task(worker()) for _ in range(min(self.workers, len(runs)))]
        try:
            await q.join()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if errors:
            raise ExceptionGroup("runtime workers", errors)
        return {run: self.rt.get(run) for run in runs}

    async def pump(self, project_id, *, foreground=None, policy=None, steps=32):
        """One bounded project pass, safe to call after restarting the M8 host."""
        with self.rt.store.tx(False) as c:
            rows = c.execute(
                """SELECT run FROM runs
                WHERE json_extract(data,'$.state.project_id')=?
                AND (json_extract(data,'$.work') IS NOT NULL OR
                    (? AND json_extract(data,'$.state.wait_reason') IN ('COMPONENT_REQUIRED','REVISION_REQUIRED')))
                ORDER BY rowid""",
                (project_id, policy is not None),
            ).fetchall()
        return await self.run(
            [r[0] for r in rows], foreground=foreground, policy=policy, steps=steps
        )

from .workflow_v4 import Workflow as Workflow  # noqa: PLC0414
