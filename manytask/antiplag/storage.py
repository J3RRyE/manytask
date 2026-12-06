"""Персистентные записи антиплагиата и атомарная очередь в SQLite."""

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .delivery.base import Source


SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, automatic_day TEXT
);
CREATE TABLE IF NOT EXISTS scripts (
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS templates (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued', error TEXT, summary TEXT,
    created TEXT NOT NULL, finished TEXT
);
CREATE INDEX IF NOT EXISTS jobs_source ON jobs(kind, target, created);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created);
CREATE TABLE IF NOT EXISTS local_sessions (id TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS moss_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1), accounts TEXT NOT NULL
);
"""

ScriptSnapshot = dict[str, dict[str, str]]


@dataclass(frozen=True)
class QueueJob:
    id: str
    kind: str
    target: str
    payload: dict[str, Any]
    status: str
    error: str | None
    summary: dict[str, Any] | None
    created: str
    finished: str | None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def interval_due(timestamp: datetime, last_sync: str | None, minutes: int) -> bool:
    return last_sync is None or timestamp - datetime.fromisoformat(last_sync) >= timedelta(minutes=minutes)


def queue_job(row: sqlite3.Row) -> QueueJob:
    data = dict(row)
    data["payload"] = json.loads(data["payload"])
    data["summary"] = json.loads(data["summary"]) if data["summary"] else None
    return QueueJob(**data)


def read_scripts(db: sqlite3.Connection) -> ScriptSnapshot:
    snapshot: ScriptSnapshot = {"function": {}, "preset": {}, "filter": {}, "type": {}}
    for row in db.execute("SELECT * FROM scripts"):
        snapshot[row["kind"]][row["name"]] = row["code"]
    return snapshot


class Storage:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.db = self.root / "antiplag.db"
        os.close(os.open(self.db, os.O_CREAT | os.O_WRONLY, 0o600))
        with self.connect() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.db, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def source_dir(self, source: Source) -> Path:
        return self.root / "sources" / source.id

    def sources(self) -> list[Source]:
        with self.connect() as db:
            return [Source(**json.loads(row[0])) for row in db.execute("SELECT payload FROM sources ORDER BY rowid")]

    def source(self, source_id: str) -> Source:
        with self.connect() as db:
            row = db.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            raise LookupError("Источник не найден")
        return Source(**json.loads(row[0]))

    def save_source(self, source: Source, *, queue_refresh: bool = True) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO sources(id,payload) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                (source.id, encode(asdict(source))),
            )
            if not queue_refresh:
                return
            queued = db.execute(
                "SELECT 1 FROM jobs WHERE kind='sync' AND target=? AND status='queued'", (source.id,)
            ).fetchone()
            if not queued:
                self._enqueue(db, "sync", source.id, {})

    def sync(self, source_id: str) -> str:
        self.source(source_id)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._sync_if_idle(db, source_id)

    def schedule(self, timestamp: datetime) -> None:
        """Поставить обновления по расписанию каждого источника."""
        day = timestamp.date().isoformat()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT s.id,s.payload,s.automatic_day,(
                    SELECT created FROM jobs WHERE kind='sync' AND target=s.id ORDER BY created DESC LIMIT 1
                ) AS last_sync,(
                    SELECT created FROM jobs WHERE kind='sync' AND target=s.id AND status!='failed'
                    ORDER BY created DESC LIMIT 1
                ) AS last_daily_sync FROM sources s"""
            )
            for row in rows:
                source = Source(**json.loads(row["payload"]))
                if source.kind not in {"gitlab", "ftp"} or source.refresh_minutes == 0:
                    continue
                if source.refresh_minutes is None:
                    cutoff = timestamp.replace(hour=5, minute=0, second=0, microsecond=0)
                    if timestamp >= cutoff and row["automatic_day"] != day:
                        if row["last_daily_sync"] is None or datetime.fromisoformat(row["last_daily_sync"]) < cutoff:
                            self._sync_if_idle(db, source.id)
                        db.execute("UPDATE sources SET automatic_day=? WHERE id=?", (day, source.id))
                elif interval_due(timestamp, row["last_sync"], source.refresh_minutes):
                    self._sync_if_idle(db, source.id)

    def _sync_if_idle(self, db: sqlite3.Connection, source_id: str) -> str:
        busy = db.execute(
            "SELECT id FROM jobs WHERE kind='sync' AND target=? AND status IN ('queued','running')",
            (source_id,),
        ).fetchone()
        return busy["id"] if busy else self._enqueue(db, "sync", source_id, {})

    def enqueue_run(self, payload: dict[str, Any]) -> str:
        with self.connect() as db:
            return self._enqueue(db, "run", "", payload)

    def enqueue_export(self, source_id: str, task: str, other_tasks: tuple[str, ...] = ()) -> str:
        self.source(source_id)
        with self.connect() as db:
            return self._enqueue(db, "export", source_id, {"task": task, "other_tasks": other_tasks})

    def _enqueue(self, db: sqlite3.Connection, kind: str, target: str, payload: dict[str, Any]) -> str:
        job_id = uuid4().hex
        db.execute(
            "INSERT INTO jobs(id,kind,target,payload,created) VALUES(?,?,?,?,?)",
            (job_id, kind, target, encode(payload), now()),
        )
        return job_id

    def job(self, job_id: str) -> QueueJob:
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise LookupError("Задача очереди не найдена")
        return queue_job(row)

    def jobs(self, kind: str, *, target: str | None = None, limit: int = 100) -> list[QueueJob]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE kind=? AND (? IS NULL OR target=?) ORDER BY created DESC LIMIT ?",
                (kind, target, target, limit),
            )
            return [queue_job(row) for row in rows]

    def claim(self) -> QueueJob | None:
        with self.connect() as db:
            row = db.execute(
                """UPDATE jobs SET status='running' WHERE id = (
                    SELECT id FROM jobs WHERE status='queued' ORDER BY created,id LIMIT 1
                ) RETURNING *"""
            ).fetchone()
        return queue_job(row) if row else None

    def finish(self, job_id: str, *, summary: dict[str, Any] | None = None, error: str | None = None) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET status=?, error=?, summary=?, finished=? WHERE id=? AND status='running'",
                ("failed" if error else "done", error, encode(summary) if summary is not None else None, now(), job_id),
            )

    def fail_interrupted(self) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE jobs SET status='failed', error=?, finished=? WHERE status='running'",
                ("Воркер был остановлен. Повторите запуск.", now()),
            )

    def scripts(self, kind: str) -> list[dict[str, str]]:
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM scripts WHERE kind=? ORDER BY title", (kind,))]

    def save_script(
        self, kind: str, name: str, title: str, code: str, *, validate: Callable[[ScriptSnapshot], None] | None = None
    ) -> None:
        with self.connect() as db:
            if validate is not None:
                db.execute("BEGIN IMMEDIATE")
                proposed = read_scripts(db)
                proposed[kind][name] = code
                validate(proposed)
            row = db.execute(
                """INSERT INTO scripts(name,kind,title,code) VALUES(?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET title=excluded.title,code=excluded.code
                WHERE scripts.kind=excluded.kind RETURNING name""",
                (name, kind, title, code),
            ).fetchone()
            if not row:
                raise ValueError("Это имя уже занято скриптом другого типа")

    def delete_script(self, kind: str, name: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM scripts WHERE kind=? AND name=?", (kind, name))

    def script_snapshot(self) -> ScriptSnapshot:
        with self.connect() as db:
            return read_scripts(db)

    def templates(self) -> dict[str, Any]:
        with self.connect() as db:
            return {row[0]: json.loads(row[1]) for row in db.execute("SELECT id,payload FROM templates ORDER BY rowid")}

    def load_moss_accounts(self) -> tuple[int, ...] | None:
        with self.connect() as db:
            row = db.execute("SELECT accounts FROM moss_settings WHERE id = 1").fetchone()
        return tuple(json.loads(row["accounts"])) if row is not None else None

    def save_moss_accounts(self, accounts: tuple[int, ...]) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO moss_settings(id,accounts) VALUES(1,?) "
                "ON CONFLICT(id) DO UPDATE SET accounts=excluded.accounts",
                (encode(accounts),),
            )

    def save_template(self, key: str, payload: dict[str, Any]) -> None:
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO templates VALUES(?,?)", (key, encode(payload)))

    def delete_template(self, key: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM templates WHERE id=?", (key,))

    def add_session(self, key: str, expires: int) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM local_sessions WHERE expires <= ?", (int(datetime.now().timestamp()),))
            db.execute("INSERT INTO local_sessions VALUES(?,?)", (key, expires))

    def valid_session(self, key: str, timestamp: int) -> bool:
        with self.connect() as db:
            return (
                db.execute("SELECT 1 FROM local_sessions WHERE id=? AND expires>?", (key, timestamp)).fetchone()
                is not None
            )

    def revoke_session(self, key: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM local_sessions WHERE id=?", (key,))
