"""Private immutable blobs. Only the server-side reader may resolve a physical ref."""

import os
from uuid import uuid4

from ..contracts import ArtifactRef
from ..errors import Refusal
from .merkle import BLOCK, WIDTH, Builder, inclusion, index_size, leaf

AREAS = ("vault", "visible")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cost(size):
    return size + 64 * ((size + BLOCK - 1) // BLOCK)


class Writer:
    def __init__(self, store, area, mime):
        self.store = store
        self.db = store.db
        self.area = area
        self.mime = mime
        name = self.db.root / "stage" / uuid4().hex
        self.temp = (name, name.with_suffix(".idx"))
        self.stream = name.open("xb")
        self.index = self.temp[1].open("xb")
        self.tree = Builder(self.index)
        self.ref = None
        self.held = 0
        self.published = False

    def write(self, data):
        if self.ref:
            raise Refusal("sealed", 409)
        view = memoryview(data).cast("B")
        for pos in range(0, len(view), BLOCK):
            part = view[pos : pos + BLOCK]
            with self.db.lock:
                extra = cost(self.tree.size + len(part)) - self.held
                self.db.check(extra)
                self.held += extra
                self.db.pending += extra
            self.tree.update(part)
            self.stream.write(part)

    def seal(self):
        if self.ref:
            return self.ref
        root = self.tree.finish()
        for f in (self.stream, self.index):
            f.flush()
            os.fsync(f.fileno())
            f.close()
        self.ref = ArtifactRef(
            kind="artifact_ref",
            sha256=self.tree.whole.hexdigest(),
            merkle_root=root,
            size_bytes=self.tree.size,
            mime_type=self.mime,
            chunk_bytes=BLOCK,
            scheme="sha256-rfc9162-v1",
        )
        return self.ref

    def publish(self, c):
        ref = self.seal()
        if not c.in_transaction:
            raise RuntimeError("publication requires a transaction")
        row = self.store.record(self.area, ref.sha256)
        if row:
            self.store.require(self.area, ref)
        else:
            dest = self.store.paths(self.area, ref.sha256)
            for tmp, final in zip(self.temp, dest, strict=True):
                os.replace(tmp, final)
            sync_dir(dest[0].parent)
            c.execute(
                "INSERT INTO blobs(area,hash,size,root) VALUES(?,?,?,?)",
                (self.area, ref.sha256, ref.size_bytes, ref.merkle_root),
            )
            self.published = True
        return ref

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stream.close()
        self.index.close()
        with self.db.lock:
            self.db.pending -= self.held
            for p in self.temp:
                p.unlink(missing_ok=True)
            if self.published:
                if self.store.record(self.area, self.ref.sha256):
                    self.db.used += self.held
                else:
                    for p in self.store.paths(self.area, self.ref.sha256):
                        p.unlink(missing_ok=True)


class Blobs:
    def __init__(self, db):
        self.db = db
        for sub in (*AREAS, "stage"):
            (db.root / sub).mkdir(exist_ok=True, mode=0o700)
        self.recover()

    def writer(self, area, mime="application/octet-stream"):
        if area not in AREAS:
            raise Refusal("unknown_area")
        return Writer(self, area, mime)

    def put(self, area, parts, mime="application/octet-stream"):
        with self.writer(area, mime) as w:
            for part in parts:
                w.write(part)
            ref = w.seal()
            with self.db.write() as c:
                w.publish(c)
            return ref

    def paths(self, area, sha):
        if area not in AREAS or len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise Refusal("invalid_reference")
        path = self.db.root / area / sha
        return path, path.with_suffix(".idx")

    def record(self, area, sha):
        return self.db.conn.execute(
            "SELECT * FROM blobs WHERE area=? AND hash=?", (area, sha)
        ).fetchone()

    def require(self, area, ref):
        row = self.record(area, ref.sha256)
        if not row or (row["size"], row["root"]) != (ref.size_bytes, ref.merkle_root):
            raise Refusal("unknown_reference", 403)
        if row["bad"]:
            raise Refusal("corrupt_object", 500)

    def recover(self):
        with self.db.write(cleanup=True) as c:
            for p in (self.db.root / "stage").iterdir():
                if p.is_file():
                    p.unlink()
            for area in AREAS:
                for p in (self.db.root / area).iterdir():
                    if p.is_file() and not self.record(area, p.stem):
                        p.unlink()
            for row in c.execute("SELECT * FROM blobs"):
                raw, idx = self.paths(row["area"], row["hash"])
                if not (
                    raw.is_file()
                    and idx.is_file()
                    and raw.stat().st_size == row["size"]
                    and idx.stat().st_size == index_size(row["size"])
                ):
                    c.execute(
                        "UPDATE blobs SET bad=1 WHERE area=? AND hash=?", (row["area"], row["hash"])
                    )

    def collect(self):
        """Only run after a publishing transaction. Readers hold the same short lease."""
        with self.db.lock:
            for area, col in (("vault", "raw_hash"), ("visible", "visible_hash")):
                rows = self.db.conn.execute(
                    f"""SELECT hash,size FROM blobs b WHERE area=? AND
                    NOT EXISTS(SELECT 1 FROM artifacts a WHERE a.{col}=b.hash)""",
                    (area,),
                ).fetchall()
                if not rows:
                    continue
                with self.db.write(cleanup=True) as c:
                    c.executemany(
                        "DELETE FROM blobs WHERE area=? AND hash=?",
                        [(area, r["hash"]) for r in rows],
                    )
                for row in rows:
                    for p in self.paths(area, row["hash"]):
                        p.unlink(missing_ok=True)
                    self.db.used -= cost(row["size"])

    def read(self, area, ref, start, end, *, stats=None):
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= ref.size_bytes
            or end - start > 65536
        ):
            raise Refusal("invalid_range", 416)
        with self.db.lock:
            self.require(area, ref)
            try:
                return self._checked(area, ref, start, end, stats)
            except (OSError, ValueError, EOFError):
                with self.db.write(cleanup=True) as c:
                    c.execute("UPDATE blobs SET bad=1 WHERE area=? AND hash=?", (area, ref.sha256))
                raise Refusal("corrupt_object", 500) from None

    def _checked(self, area, ref, start, end, stats):
        path, index = self.paths(area, ref.sha256)
        n = (ref.size_bytes + BLOCK - 1) // BLOCK
        root = bytes.fromhex(ref.merkle_root)
        out = []
        with path.open("rb", buffering=0) as data, index.open("rb", buffering=0) as ids:
            if os.fstat(data.fileno()).st_size != ref.size_bytes or os.fstat(
                ids.fileno()
            ).st_size != index_size(ref.size_bytes):
                raise ValueError("length")

            def load(pos):
                value = os.pread(ids.fileno(), WIDTH, WIDTH * pos)
                if len(value) != WIDTH:
                    raise EOFError
                if stats is not None:
                    stats["proof_bytes"] = stats.get("proof_bytes", 0) + WIDTH
                return value

            if load(2 * n - 2) != root:
                raise ValueError("root")
            for i in range(start // BLOCK, (end - 1) // BLOCK + 1):
                offset = i * BLOCK
                data.seek(offset)
                view = memoryview(bytearray(min(BLOCK, ref.size_bytes - offset)))
                if data.readinto(view) != len(view):
                    raise EOFError
                if stats is not None:
                    stats["blocks"] = stats.get("blocks", 0) + 1
                    stats["read_bytes"] = stats.get("read_bytes", 0) + len(view)
                if inclusion(leaf(view), i, n, load) != root:
                    raise ValueError("proof")
                out.append(view[max(0, start - offset) : min(len(view), end - offset)])
        # Copy only the permitted bytes after both proofs have succeeded.
        return b"".join(out)
