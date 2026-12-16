"""
Task store + event broadcasting.

In-memory for this reference build (swap for PostgreSQL in production — the Task model
is already a Pydantic schema). Also fans task events out to any subscribed UI clients
(e.g. a dashboard or the companion app's status stream).
"""
from __future__ import annotations

import asyncio
from typing import AsyncIterator

from .agent.state import Task


class TaskStore:
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._subscribers: set[asyncio.Queue] = set()
        # Last progress lines of a long job on the PC (task id -> lines), for an app opened
        # in the middle of it. Not kept in the task: only the newest lines matter.
        self.progress: dict[str, list[str]] = {}
        self.track: dict[str, dict] = {}          # task id -> how far it is (stages, current)
        self.db = None  # optional app.db.postgres.Database — durable copy of every task
        self.cluster = None  # optional app.cluster.RedisCluster — snapshots + event fan-out

    # ---- persistence (Postgres) ----
    async def hydrate(self) -> int:
        """On startup, reload recent tasks from Postgres so history survives restarts.
        Tasks that were mid-flight when the server died are marked FAILED (their
        driver coroutine is gone) rather than left looking alive."""
        if not self.db:
            return 0
        from .agent.state import TERMINAL, TaskState
        n = 0
        for data in await self.db.load_tasks():
            try:
                t = Task(**data)
            except Exception:
                continue
            if t.state not in TERMINAL and t.state != TaskState.WAITING_FOR_USER:
                t.state = TaskState.FAILED
                t.error = t.error or "backend restarted while this task was running"
            self._tasks[t.id] = t
            n += 1
        return n

    def schedule_persist(self, task: Task) -> None:
        """Non-blocking durable write (coalesced + batched by the DB layer)."""
        data = None
        if self.db:
            data = task.model_dump(mode="json")
            self.db.enqueue_task(data)
        if self.cluster is not None and self.cluster.enabled:
            self.cluster.put_snapshot(data or task.model_dump(mode="json"))

    def create(self, task: Task) -> Task:
        self._tasks[task.id] = task
        self.schedule_persist(task)
        return task

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def all(self) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)

    # ---- event stream (for dashboards / live UI) ----
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish_progress(self, task: Task, text: str, track: dict | None = None) -> None:
        lines = self.progress.pop(task.id, [])
        self.progress[task.id] = (lines + [text])[-5:]
        if track:
            self.track.pop(task.id, None)
            self.track[task.id] = track
        for d in (self.progress, self.track):
            while len(d) > 50:
                d.pop(next(iter(d)))
        event = {"task_id": task.id, "kind": "progress", "detail": text,
                 "data": {"track": track} if track else {},
                 "owner": task.owner or task.device_id}
        self.publish_local(event)
        if self.cluster is not None and self.cluster.enabled:
            self.cluster.publish_event(event)

    def publish(self, task_id: str, kind: str, detail: str = "", **data) -> None:
        t = self._tasks.get(task_id)
        # `owner` lets other workers' streams filter visibility without the task object.
        event = {"task_id": task_id, "kind": kind, "detail": detail, "data": data,
                 "owner": (t.owner or t.device_id) if t else ""}
        self.publish_local(event)
        if self.cluster is not None and self.cluster.enabled:
            self.cluster.publish_event(event)

    def publish_local(self, event: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def events(self) -> AsyncIterator[dict]:
        q = self.subscribe()
        try:
            while True:
                yield await q.get()
        finally:
            self.unsubscribe(q)
