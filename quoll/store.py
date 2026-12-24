"""Keeps traffic and AI runs on disk, so closing Quoll or a crash doesn't lose them."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path

from .models import Flow, Request, Response

MIN_FREE = 300_000_000      # stop saving before the disk is really full


class Store:
    """One SQLite file, used by one Quoll at a time. Blocking: call it from a worker thread."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None

    @property
    def is_open(self) -> bool:
        return self._db is not None

    def open(self):
        """Raises sqlite3.Error when the file is damaged or another Quoll is using it."""
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))      # it holds cookies and tokens
        db = sqlite3.connect(self.path, timeout=1, isolation_level=None, check_same_thread=False)
        try:
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN EXCLUSIVE")
            db.execute("CREATE TABLE IF NOT EXISTS flows (id INTEGER PRIMARY KEY, meta TEXT, request BLOB, response BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT)")
            db.execute("COMMIT")
        except BaseException:
            db.close()
            raise
        self._db = db

    def close(self):
        with self._lock:
            if self._db:
                self._db.close()
                self._db = None

    def delete(self):
        self.close()
        for end in ("", "-wal", "-shm", "-journal"):
            Path(str(self.path) + end).unlink(missing_ok=True)

    def set_aside(self):
        """Keep a damaged file for the user, and make room for a new one."""
        self.close()
        for end in ("", "-wal"):
            old = Path(str(self.path) + end)
            if old.exists():
                os.replace(old, str(self.path) + ".damaged" + end)

    def read(self):
        """(flows, state)"""
        state = {k: json.loads(v) for k, v in self._db.execute("SELECT name, value FROM state")}
        return [_load(*row) for row in self._db.execute("SELECT id, meta, request, response FROM flows ORDER BY id")], state

    def write(self, wipe: bool, gone: list[int], rows: list[tuple], state: dict):
        with self._lock:
            if not self._db:
                return
            if rows and shutil.disk_usage(self.path.parent).free < MIN_FREE + sum(len(r[2]) + len(r[3] or b"") for r in rows):
                raise OSError("your disk is almost full")
            db = self._db
            db.execute("BEGIN")
            try:
                if wipe:
                    db.execute("DELETE FROM flows")
                db.executemany("DELETE FROM flows WHERE id = ?", [(i,) for i in gone])
                db.executemany("INSERT OR REPLACE INTO flows VALUES (?, ?, ?, ?)", rows)
                db.executemany("INSERT OR REPLACE INTO state VALUES (?, ?)", state.items())
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            if wipe:
                try:      # hand the space back; it needs some room to work, so it may fail
                    db.execute("VACUUM")
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass


def dump(f: Flow) -> tuple:
    q, r = f.request, f.response
    meta = {k: getattr(f, k) for k in ("created", "client", "state", "error", "tags", "notes", "duration_ms", "source")}
    if q:
        meta["request"] = [q.method, q.scheme, q.host, q.port, q.path, q.http_version, q.headers]
    if r:
        meta["response"] = [r.status_code, r.http_version, r.reason, r.headers]
    return f.id, json.dumps(meta), (q.body or b"") if q else b"", (r.body or b"") if r else None


def _load(fid: int, meta: str, request: bytes, response: bytes | None) -> Flow:
    m = json.loads(meta)
    q, r = m.pop("request", None), m.pop("response", None)
    f = Flow(id=fid, **m)
    if q:
        f.request = Request(*q[:6], [tuple(h) for h in q[6]], request)
    if r:
        f.response = Response(*r[:3], [tuple(h) for h in r[3]], response or b"")
    if f.state in ("pending", "intercepted") or f.state == "forwarded" and not r and not f.notes:
        f.state, f.error = "error", "Quoll was closed before the answer came"
    return f
