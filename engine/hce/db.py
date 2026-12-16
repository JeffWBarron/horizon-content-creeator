"""SQLite ledger: every asset, clip, render, post, metric and world snapshot the engine touches."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets(
  id INTEGER PRIMARY KEY, path TEXT, fingerprint TEXT UNIQUE, game_id TEXT, kind TEXT,
  duration REAL, width INTEGER, height INTEGER, transcript_path TEXT, status TEXT,
  created_at TEXT);
CREATE TABLE IF NOT EXISTS clips(
  id INTEGER PRIMARY KEY, asset_id INTEGER, start REAL, end REAL, peak REAL, score REAL,
  reasons TEXT, transcript TEXT, pillar TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS renders(
  id INTEGER PRIMARY KEY, clip_id INTEGER, preset TEXT, path TEXT, thumb_path TEXT,
  duration REAL, hook TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY, render_id INTEGER, game_id TEXT, pillar TEXT, platform TEXT,
  caption TEXT, hashtags TEXT, title TEXT, first_comment TEXT, scheduled_at TEXT,
  publisher TEXT, remote_id TEXT, status TEXT, error TEXT, notified_at TEXT, created_at TEXT,
  updated_at TEXT);
CREATE TABLE IF NOT EXISTS metrics(
  id INTEGER PRIMARY KEY, platform TEXT, account TEXT, ref TEXT, post_id INTEGER,
  posted_at TEXT, likes INTEGER, comments INTEGER, views INTEGER, followers INTEGER,
  hashtags TEXT, caption TEXT, is_video INTEGER, fetched_at TEXT, UNIQUE(platform, ref));
CREATE TABLE IF NOT EXISTS world_stats(
  id INTEGER PRIMARY KEY, game_id TEXT, captured_at TEXT, title TEXT, stats TEXT, image TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, kind TEXT, status TEXT, payload TEXT, result TEXT, error TEXT,
  created_at TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS posts_status ON posts(status);
CREATE INDEX IF NOT EXISTS posts_platform_time ON posts(platform, scheduled_at);
"""

# columns added after the first release: (table, column, type)
MIGRATIONS = [("posts", "notified_at", "TEXT")]

POST_STATUSES = ("pending_approval", "approved", "ready", "draft", "scheduled", "published", "rejected", "failed")


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._lock = threading.RLock()
        with self.connect() as con:
            con.executescript(SCHEMA)
            for table, column, kind in MIGRATIONS:
                cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
                if column not in cols:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            con = sqlite3.connect(self.path, timeout=30)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA journal_mode=WAL")
            try:
                yield con
                con.commit()
            finally:
                con.close()

    # generic helpers -----------------------------------------------------
    def insert(self, table: str, **values: Any) -> int:
        values = {k: _encode(v) for k, v in values.items()}
        if table not in ("metrics", "world_stats"):
            values.setdefault("created_at", utcnow())
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self.connect() as con:
            cur = con.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values()))
            return int(cur.lastrowid)

    def update(self, table: str, row_id: Any, **values: Any) -> None:
        if table in ("posts", "jobs"):
            values.setdefault("updated_at", utcnow())
        sets = ", ".join(f"{k} = ?" for k in values)
        with self.connect() as con:
            con.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*(_encode(v) for v in values.values()), row_id))

    def get(self, table: str, row_id: Any) -> Optional[dict]:
        with self.connect() as con:
            row = con.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
        return _decode(row) if row else None

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self.connect() as con:
            return [_decode(r) for r in con.execute(sql, tuple(params)).fetchall()]

    # domain helpers ------------------------------------------------------
    def asset_by_fingerprint(self, fingerprint: str) -> Optional[dict]:
        rows = self.query("SELECT * FROM assets WHERE fingerprint = ?", (fingerprint,))
        return rows[0] if rows else None

    def posts(self, status: Optional[str] = None, limit: int = 200) -> list[dict]:
        if status:
            return self.query(
                "SELECT * FROM posts WHERE status = ? ORDER BY scheduled_at LIMIT ?", (status, limit)
            )
        return self.query("SELECT * FROM posts ORDER BY id DESC LIMIT ?", (limit,))

    def post_detail(self, post_id: int) -> Optional[dict]:
        rows = self.query(
            """SELECT p.*, r.path AS media_path, r.thumb_path, r.hook, r.duration AS media_duration
               FROM posts p LEFT JOIN renders r ON r.id = p.render_id WHERE p.id = ?""",
            (post_id,),
        )
        return rows[0] if rows else None

    def taken_slots(self, platform: str) -> list[str]:
        rows = self.query(
            "SELECT scheduled_at FROM posts WHERE platform = ? AND status NOT IN ('rejected','failed')"
            " AND scheduled_at IS NOT NULL",
            (platform,),
        )
        return [r["scheduled_at"] for r in rows]

    def recent_hooks(self, game_id: str, limit: int = 12) -> list[str]:
        rows = self.query(
            """SELECT DISTINCT r.hook FROM renders r JOIN clips c ON c.id = r.clip_id
               JOIN assets a ON a.id = c.asset_id WHERE a.game_id = ? AND r.hook IS NOT NULL
               ORDER BY r.id DESC LIMIT ?""",
            (game_id, limit),
        )
        return [r["hook"] for r in rows]

    def upsert_metric(self, **values: Any) -> None:
        values = {k: _encode(v) for k, v in values.items()}
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        updates = ", ".join(f"{k} = excluded.{k}" for k in values if k not in ("platform", "ref", "post_id"))
        with self.connect() as con:
            con.execute(
                f"INSERT INTO metrics ({cols}) VALUES ({marks}) ON CONFLICT(platform, ref) DO UPDATE SET {updates}",
                tuple(values.values()),
            )


def _encode(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, bool):
        return int(value)
    return value


JSON_COLUMNS = {"reasons", "hashtags", "stats", "payload", "result"}


def _decode(row: sqlite3.Row) -> dict:
    out = dict(row)
    for key in JSON_COLUMNS & out.keys():
        if isinstance(out[key], str) and out[key][:1] in "[{":
            try:
                out[key] = json.loads(out[key])
            except json.JSONDecodeError:
                pass
    return out
