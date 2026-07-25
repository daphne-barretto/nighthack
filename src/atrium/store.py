"""SQLite persistence.

Everything the daemon needs to survive a restart lives here. The single most important
column is ``tasks.session_id``: it holds the Copilot SDK session id, which is what lets an
in-flight task be picked back up with ``resume_session`` after the process dies.
"""

from __future__ import annotations

import json
from pathlib import Path

import aiosqlite

from .models import (
    ActionItem,
    Artifact,
    ConversationEvent,
    EventKind,
    Source,
    Space,
    Task,
    TaskStatus,
    now_ms,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS spaces (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL DEFAULT '',
    channel_jid TEXT,
    meeting_uuid TEXT,
    meeting_live INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_events (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    speaker TEXT NOT NULL,
    speaker_id TEXT,
    text TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_space_ts ON conversation_events(space_id, ts);

CREATE TABLE IF NOT EXISTS action_items (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    requester TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence_quotes TEXT NOT NULL DEFAULT '[]',
    dedupe_key TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_items_space ON action_items(space_id);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    action_item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    status TEXT NOT NULL,
    session_id TEXT,
    thread_id TEXT,
    meeting_uuid TEXT,
    workspace TEXT,
    summary TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_space_status ON tasks(space_id, status);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    path TEXT NOT NULL,
    filename TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_artifacts_task_hash ON artifacts(task_id, content_hash);
"""


class Store:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.executescript(SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Store.connect() must be awaited before use")
        return self._db

    async def __aenter__(self) -> Store:
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    # -- spaces -------------------------------------------------------------

    async def upsert_space(self, space: Space) -> None:
        await self.db.execute(
            """
            INSERT INTO spaces (id, label, channel_jid, meeting_uuid, meeting_live, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                label=excluded.label,
                channel_jid=COALESCE(excluded.channel_jid, spaces.channel_jid),
                meeting_uuid=COALESCE(excluded.meeting_uuid, spaces.meeting_uuid),
                meeting_live=excluded.meeting_live
            """,
            (
                space.id,
                space.label,
                space.channel_jid,
                space.meeting_uuid,
                int(space.meeting_live),
                space.created_at,
            ),
        )
        await self.db.commit()

    async def get_space(self, space_id: str) -> Space | None:
        async with self.db.execute("SELECT * FROM spaces WHERE id = ?", (space_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return Space(
            id=row["id"],
            label=row["label"],
            channel_jid=row["channel_jid"],
            meeting_uuid=row["meeting_uuid"],
            meeting_live=bool(row["meeting_live"]),
            created_at=row["created_at"],
        )

    async def set_meeting_live(self, space_id: str, live: bool) -> None:
        await self.db.execute(
            "UPDATE spaces SET meeting_live = ? WHERE id = ?", (int(live), space_id)
        )
        await self.db.commit()

    # -- conversation events ------------------------------------------------

    async def add_event(self, event: ConversationEvent) -> None:
        await self.db.execute(
            """
            INSERT OR REPLACE INTO conversation_events
                (id, space_id, source, kind, speaker, speaker_id, text, ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.id,
                event.space_id,
                str(event.source),
                str(event.kind),
                event.speaker,
                event.speaker_id,
                event.text,
                event.ts,
            ),
        )
        await self.db.commit()

    async def recent_events(self, space_id: str, limit: int = 60) -> list[ConversationEvent]:
        async with self.db.execute(
            "SELECT * FROM conversation_events WHERE space_id = ? ORDER BY ts DESC LIMIT ?",
            (space_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [_event_from_row(r) for r in reversed(rows)]

    async def search_events(
        self, space_id: str, query: str, limit: int = 25
    ) -> list[ConversationEvent]:
        async with self.db.execute(
            """
            SELECT * FROM conversation_events
            WHERE space_id = ? AND lower(text) LIKE ?
            ORDER BY ts DESC LIMIT ?
            """,
            (space_id, f"%{query.lower()}%", limit),
        ) as cur:
            rows = await cur.fetchall()
        return [_event_from_row(r) for r in reversed(rows)]

    # -- action items -------------------------------------------------------

    async def add_action_item(self, item: ActionItem) -> None:
        await self.db.execute(
            """
            INSERT OR REPLACE INTO action_items
                (id, space_id, title, brief, requester, confidence,
                 evidence_quotes, dedupe_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.id,
                item.space_id,
                item.title,
                item.brief,
                item.requester,
                item.confidence,
                json.dumps(item.evidence_quotes),
                item.dedupe_key(),
                item.created_at,
            ),
        )
        await self.db.commit()

    async def recent_dedupe_keys(self, space_id: str, since_ms: int) -> set[str]:
        async with self.db.execute(
            "SELECT dedupe_key FROM action_items WHERE space_id = ? AND created_at >= ?",
            (space_id, since_ms),
        ) as cur:
            rows = await cur.fetchall()
        return {r["dedupe_key"] for r in rows if r["dedupe_key"]}

    async def recent_action_item_titles(
        self, space_id: str, since_ms: int, limit: int = 20
    ) -> list[str]:
        """Titles of recent items, newest last, for telling the detector what it already found."""
        async with self.db.execute(
            "SELECT title FROM action_items WHERE space_id = ? AND created_at >= ?"
            " ORDER BY created_at DESC LIMIT ?",
            (space_id, since_ms, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [r["title"] for r in reversed(rows) if r["title"]]

    # -- tasks --------------------------------------------------------------

    async def save_task(self, task: Task) -> None:
        task.updated_at = now_ms()
        await self.db.execute(
            """
            INSERT INTO tasks (id, space_id, action_item_id, title, brief, status, session_id,
                               thread_id, meeting_uuid, workspace, summary, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status=excluded.status,
                session_id=excluded.session_id,
                thread_id=excluded.thread_id,
                meeting_uuid=excluded.meeting_uuid,
                workspace=excluded.workspace,
                summary=excluded.summary,
                updated_at=excluded.updated_at
            """,
            (
                task.id,
                task.space_id,
                task.action_item_id,
                task.title,
                task.brief,
                str(task.status),
                task.session_id,
                task.thread_id,
                task.meeting_uuid,
                task.workspace,
                task.summary,
                task.created_at,
                task.updated_at,
            ),
        )
        await self.db.commit()

    async def get_task(self, task_id: str) -> Task | None:
        async with self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)) as cur:
            row = await cur.fetchone()
        return _task_from_row(row) if row else None

    async def tasks_by_status(self, *statuses: TaskStatus) -> list[Task]:
        placeholders = ",".join("?" for _ in statuses)
        async with self.db.execute(
            f"SELECT * FROM tasks WHERE status IN ({placeholders}) ORDER BY created_at",
            tuple(str(s) for s in statuses),
        ) as cur:
            rows = await cur.fetchall()
        return [_task_from_row(r) for r in rows]

    async def active_task_count(self, space_id: str) -> int:
        async with self.db.execute(
            """
            SELECT COUNT(*) AS n FROM tasks
            WHERE space_id = ? AND status IN (?, ?, ?)
            """,
            (
                space_id,
                str(TaskStatus.PROPOSED),
                str(TaskStatus.RUNNING),
                str(TaskStatus.AWAITING_INPUT),
            ),
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def tasks_for_space(self, space_id: str, limit: int = 50) -> list[Task]:
        async with self.db.execute(
            "SELECT * FROM tasks WHERE space_id = ? ORDER BY created_at DESC LIMIT ?",
            (space_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [_task_from_row(r) for r in rows]

    # -- artifacts ----------------------------------------------------------

    async def add_artifact(self, artifact: Artifact) -> bool:
        """Returns True if newly inserted, False if this content hash was already seen."""
        cursor = await self.db.execute(
            """
            INSERT OR IGNORE INTO artifacts
                (id, task_id, path, filename, content_hash, caption, size, delivered, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                artifact.id,
                artifact.task_id,
                artifact.path,
                artifact.filename,
                artifact.content_hash,
                artifact.caption,
                artifact.size,
                int(artifact.delivered),
                artifact.created_at,
            ),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def artifacts_for_task(self, task_id: str) -> list[Artifact]:
        async with self.db.execute(
            "SELECT * FROM artifacts WHERE task_id = ? ORDER BY created_at", (task_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            Artifact(
                id=r["id"],
                task_id=r["task_id"],
                path=r["path"],
                filename=r["filename"],
                content_hash=r["content_hash"],
                caption=r["caption"],
                size=r["size"],
                delivered=bool(r["delivered"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def mark_artifact_delivered(self, artifact_id: str) -> None:
        await self.db.execute(
            "UPDATE artifacts SET delivered = 1 WHERE id = ?", (artifact_id,)
        )
        await self.db.commit()


def _event_from_row(row: aiosqlite.Row) -> ConversationEvent:
    return ConversationEvent(
        id=row["id"],
        space_id=row["space_id"],
        source=Source(row["source"]),
        kind=EventKind(row["kind"]),
        speaker=row["speaker"],
        speaker_id=row["speaker_id"],
        text=row["text"],
        ts=row["ts"],
    )


def _task_from_row(row: aiosqlite.Row) -> Task:
    return Task(
        id=row["id"],
        space_id=row["space_id"],
        action_item_id=row["action_item_id"],
        title=row["title"],
        brief=row["brief"],
        status=TaskStatus(row["status"]),
        session_id=row["session_id"],
        thread_id=row["thread_id"],
        meeting_uuid=row["meeting_uuid"],
        workspace=row["workspace"],
        summary=row["summary"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
