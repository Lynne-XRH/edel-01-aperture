"""Single local writer. File publication precedes the referencing SQLite transaction."""

import fcntl
import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from ..errors import Refusal

MIB = 1024**2
HOME = Path.home() / "Library/Application Support/CognitiveRegulator"

MIGRATIONS = (
    """
CREATE TABLE topics(
 scope TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
 baseline TEXT NOT NULL DEFAULT '{}', warnings INTEGER NOT NULL DEFAULT 0,
 activity TEXT NOT NULL DEFAULT '{}');
CREATE TABLE branches(
 scope TEXT NOT NULL REFERENCES topics, name TEXT NOT NULL,
 epoch TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT -1, event TEXT,
 digest TEXT, snapshot TEXT, artifact TEXT, PRIMARY KEY(scope,name));
CREATE UNIQUE INDEX active_artifact ON branches(artifact);
CREATE TABLE blobs(
 area TEXT, hash TEXT, size INTEGER NOT NULL, root TEXT NOT NULL,
 bad INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(area,hash));
CREATE TABLE artifacts(
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, revision INTEGER NOT NULL,
 raw_hash TEXT, visible_hash TEXT, expires REAL NOT NULL,
 pyramid TEXT NOT NULL, report TEXT NOT NULL, envelope TEXT NOT NULL, features TEXT NOT NULL);
CREATE INDEX raw_users ON artifacts(raw_hash);
CREATE INDEX visible_users ON artifacts(visible_hash);
CREATE TABLE nodes(
 artifact TEXT REFERENCES artifacts ON DELETE CASCADE, layer INTEGER,
 pos INTEGER, id TEXT, data TEXT, PRIMARY KEY(artifact,layer,pos),
 UNIQUE(artifact,layer,id));
""",
    """
CREATE TABLE configs(id TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE cards(
 profile TEXT, domain TEXT, config TEXT NOT NULL REFERENCES configs,
 version INTEGER NOT NULL, days INTEGER NOT NULL, card TEXT NOT NULL,
 PRIMARY KEY(profile,domain));
CREATE TABLE feedback(
 id TEXT PRIMARY KEY, exposure TEXT UNIQUE NOT NULL, profile TEXT, domain TEXT,
 fingerprint TEXT, at REAL NOT NULL, request TEXT NOT NULL, result TEXT NOT NULL,
 log TEXT NOT NULL);
CREATE INDEX recent ON feedback(profile,domain,fingerprint,at);
CREATE TABLE history(
 profile TEXT, domain TEXT, day TEXT, reviews INTEGER, checkpoint TEXT,
 PRIMARY KEY(profile,domain,day));
CREATE TABLE glossary(domain TEXT PRIMARY KEY, version INTEGER, words TEXT);
""",
)


class Database:
    def __init__(self, root: Path = HOME, *, quota=2048 * MIB, reserve=1024 * MIB):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.quota, self.reserve = quota, reserve
        self.lock = threading.RLock()
        self._file = (self.root / ".lock").open("a+b")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._file.close()
            raise Refusal("in_use", 409) from None
        self.conn = sqlite3.connect(
            self.root / "core.sqlite", isolation_level=None, check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row
        self.pending = 0
        try:
            self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            PRAGMA wal_autocheckpoint=512;
            PRAGMA journal_size_limit=4194304;
            PRAGMA foreign_keys=ON;
            PRAGMA secure_delete=ON;
            """)
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise Refusal("newer_database", 409)
            for i, sql in enumerate(MIGRATIONS[version:], version + 1):
                self.conn.executescript(
                    f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={i}; COMMIT;"
                )
            self.used = self.conn.execute(
                "SELECT COALESCE(SUM(size+64*((size+1048575)/1048576)),0) FROM blobs"
            ).fetchone()[0]
        except BaseException:
            self.close()
            raise

    def check(self, extra=0):
        meta = sum(os.stat(p).st_size for p in self.root.glob("core.sqlite*"))
        if (
            meta + self.used + self.pending + extra > self.quota
            or shutil.disk_usage(self.root).free < self.reserve + extra
        ):
            raise Refusal("storage_limit", 507)

    @contextmanager
    def write(self, *, cleanup=False):
        with self.lock:
            if not cleanup:
                self.check()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.commit()
            except BaseException as exc:
                self.conn.rollback()
                if (
                    isinstance(exc, sqlite3.OperationalError)
                    and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
                ):
                    raise Refusal("storage_limit", 507) from None
                raise

    def close(self):
        with self.lock:
            self.conn.close()
            self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
