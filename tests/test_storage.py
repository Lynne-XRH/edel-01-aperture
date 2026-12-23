import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from regulator.errors import Refusal
from regulator.storage.blobs import Blobs
from regulator.storage.database import MIB, Database
from regulator.storage.merkle import BLOCK

ROOT = Path(__file__).resolve().parents[1]


def test_real_objects(tmp_path):
    metrics = []
    for size in [64, 1024]:
        output = subprocess.check_output(
            [
                sys.executable,
                str(ROOT / "tests/measure_blob.py"),
                str(tmp_path / str(size)),
                str(size),
            ],
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
        item = json.loads(output)
        print("A02", item)
        metrics.append(item)
        assert item["max_blocks"] == 2
        assert item["rss_mib"] <= 384
    assert abs(metrics[1]["rss_mib"] - metrics[0]["rss_mib"]) <= 64


def recursive(parts):
    if not parts:
        return hashlib.sha256(b"").digest()
    if len(parts) == 1:
        return hashlib.sha256(b"\x00" + parts[0]).digest()
    k = 1
    while 2 * k < len(parts):
        k *= 2
    return hashlib.sha256(b"\x01" + recursive(parts[:k]) + recursive(parts[k:])).digest()


@pytest.mark.parametrize(
    "size",
    [
        0,
        1,
        1023,
        BLOCK,
        BLOCK + 10,
        2 * BLOCK,
        2 * BLOCK + 29,
        5 * BLOCK,
        7 * BLOCK + 73,
        13 * BLOCK + 1,
    ],
)
def test_tree(tmp_path, size):
    data = (b"abcde" * (size // 5 + 1))[:size]
    with Database(tmp_path) as db:
        s = Blobs(db)
        ref = s.put("visible", (data[i : i + 7907] for i in range(0, size, 7907)))
        assert ref.sha256 == hashlib.sha256(data).hexdigest()
        assert (
            ref.merkle_root == recursive([data[j : j + BLOCK] for j in range(0, size, BLOCK)]).hex()
        )
        before = db.used
        assert s.put("visible", [data]) == ref
        assert db.used == before
        for i in range(0, size, BLOCK):
            lo = max(0, i - 1)
            hi = min(i + 1, size)
            assert s.read("visible", ref, lo, hi) == data[lo:hi]
        for lo, hi in [(-1, 1), (0, 0), (0, 65537), (size, size + 1)]:
            with pytest.raises(Refusal, match="range"):
                s.read("visible", ref, lo, hi)
        with pytest.raises(Refusal, match="reference"):
            s.read("vault", ref, 0, 1) if size else s.require("vault", ref)


@pytest.mark.parametrize("which,offset", [(0, BLOCK + 123), (1, 3 * 32), (1, -1)])
def test_bad_byte_or_proof_quarantines(tmp_path, which, offset):
    with Database(tmp_path) as db:
        s = Blobs(db)
        ref = s.put("vault", [b"x" * (2 * BLOCK + 1)])
        target = s.paths("vault", ref.sha256)[which]
        with target.open("r+b") as f:
            if offset < 0:
                offset += target.stat().st_size
            f.seek(offset)
            b = f.read(1)[0]
            f.seek(offset)
            f.write(bytes([b ^ 1]))
        with pytest.raises(Refusal, match="corrupt"):
            s.read("vault", ref, BLOCK - 1, BLOCK + 2)
        with pytest.raises(Refusal, match="corrupt"):
            s.read("vault", ref, 2 * BLOCK, 2 * BLOCK + 1)


@pytest.mark.parametrize("phase", ["staging", "renamed", "committed"])
def test_process_death(tmp_path, phase):
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os,sys
from regulator.storage.database import Database
from regulator.storage.blobs import Blobs
db=Database(sys.argv[1])
s=Blobs(db)
with s.writer("vault") as w:
    w.write(b"example")
    if sys.argv[2]=="staging": os._exit(77)
    with db.write() as c:
        w.publish(c)
        if sys.argv[2]=="renamed": os._exit(77)
    os._exit(77)
""",
            str(tmp_path),
            phase,
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert process.returncode == 77
    with Database(tmp_path) as db:
        s = Blobs(db)
        assert not list((tmp_path / "stage").iterdir())
        assert len(list((tmp_path / "vault").iterdir())) == (2 if phase == "committed" else 0)
        if phase == "committed":
            name = hashlib.sha256(b"example").hexdigest()
            s.paths("vault", name)[0].unlink()
    with Database(tmp_path) as db:
        s = Blobs(db)
        if phase == "committed":
            assert s.record("vault", name)["bad"] == 1
        s.collect()
        assert db.used == 0


def test_quota_and_writer_lock(tmp_path):
    with Database(tmp_path, quota=MIB) as db:
        s = Blobs(db)
        with pytest.raises(Refusal, match="storage_limit"):
            s.put("vault", [b"x" * MIB])
        assert not list((tmp_path / "stage").iterdir())
        assert db.pending == 0
        with pytest.raises(Refusal, match="in_use"):
            Database(tmp_path)


def test_migration_from_first_schema_and_newer_refused(tmp_path):
    import sqlite3

    from regulator.storage.database import MIGRATIONS

    conn = sqlite3.connect(tmp_path / "core.sqlite")
    conn.executescript(
        MIGRATIONS[0] + "PRAGMA user_version=1; INSERT INTO topics(scope) VALUES('keep');"
    )
    conn.close()
    with Database(tmp_path) as db:
        assert db.conn.execute("SELECT scope FROM topics").fetchone()[0] == "keep"
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.conn.execute("SELECT count(*) FROM cards").fetchone()[0] == 0
        db.conn.execute("PRAGMA user_version=9999")
    with pytest.raises(Refusal, match="newer_database"):
        Database(tmp_path)


def test_reopen_after_process_exit_preserves_only_complete_revision(tmp_path):
    from uuid import UUID

    from regulator.folding import Branch
    from regulator.library import Library

    b = Branch(UUID(int=42), "engineering", "project", "source", "branch")
    script = """
from regulator.library import Library
from regulator.storage.database import Database
from regulator.folding import Branch
from uuid import UUID
import os,sys
b=Branch(UUID(int=42),"engineering","project","source","branch")
db=Database(sys.argv[1])
lib=Library(db)
e=lib.fold.register(b)
lib.import_stream(b,e,1,[b"Conclusion: committed."],confirmed=True)
def interrupted():
    yield b"unpublished"*8192
    os._exit(78)
lib.import_stream(b,e,2,interrupted(),confirmed=True)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    assert proc.returncode == 78
    with Database(tmp_path) as db:
        lib = Library(db)
        heads = lib.heads(b)
        assert len(heads) == 1 and heads[0][1]["revision"] == 1
        assert "committed" in heads[0][1]["pyramid"]
        assert not list((tmp_path / "stage").iterdir())
        db.quota = 1
        with pytest.raises(Refusal, match="storage_limit"):
            lib.import_stream(b, UUID(int=0), 3, [b"not enough room"])
        assert lib.heads(b)[0][1]["revision"] == 1
        assert lib.clear_originals(b.profile) == 1
