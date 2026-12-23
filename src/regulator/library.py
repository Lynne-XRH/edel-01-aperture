"""Commit the sealed data, projection and branch switch atomically."""

import json
import threading
from dataclasses import asdict
from uuid import UUID, uuid4

from .clock import Clock
from .contracts import ArtifactRef, CognitiveEnvelope, Evidence, Inline, LodPyramid
from .contracts.wire import envelope
from .engines.entropy import Features, meter
from .engines.offline import decision_key, distill, windows
from .errors import Refusal
from .folding import Fold, Snapshot, digest, key
from .ingest import Decoder, chunks
from .storage.blobs import Blobs


class ArchivedEvidence(Evidence):
    """Small, published excerpts may outlive the original. Never serialized as a control record."""

    excerpt: str
    checksum: str

    def verified(self):
        if len(self.excerpt.encode()) > 1024 or digest(self.excerpt) != self.checksum:
            raise Refusal("corrupt_excerpt", 500)
        return self.excerpt


class Library:
    def __init__(self, db, clock=None):
        self.db = db
        self.clock = clock or Clock()
        self.blobs = Blobs(db)
        self.fold = Fold(db)
        self.slots = threading.BoundedSemaphore(2)
        self.occupied = set()
        self.sweep()
        self.blobs.collect()

    def glossary(self, domain, words=None):
        key(domain)
        if words is not None:
            if len(words) > 4096 or any(not isinstance(w, str) or len(w) > 64 for w in words):
                raise Refusal("glossary_limit")
            with self.db.write() as c:
                c.execute(
                    """INSERT INTO glossary VALUES(?,1,?) ON CONFLICT(domain) DO UPDATE
                    SET version=version+1,words=excluded.words""",
                    (domain, json.dumps(sorted(set(words)))),
                )
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT * FROM glossary WHERE domain=?", (domain,)
            ).fetchone()
            return (row["version"], json.loads(row["words"])) if row else (0, [])

    def import_stream(
        self, b, epoch, seq, parts, *, mime="text/plain", confirmed=False, confidence=None
    ):
        """Trusted adapter selects b/epoch, never the content. Streaming API may backpressure."""
        name = (b.scope, b.name)
        with self.db.lock:
            if name in self.occupied or not self.slots.acquire(blocking=False):
                raise Refusal("busy", 429)
            self.occupied.add(name)
        try:
            return self._ingest(b, epoch, seq, parts, mime, confirmed, confidence)
        except OSError:
            raise Refusal("unavailable_storage", 507) from None
        finally:
            with self.db.lock:
                self.occupied.remove(name)
                self.slots.release()

    def _ingest(self, b, epoch, seq, parts, mime, confirmed, confidence):
        if type(confirmed) is not bool or (
            confidence is not None
            and (type(confidence) not in (float, int) or not 0 <= confidence <= 1)
        ):
            raise Refusal("invalid_attestation")
        if mime not in (
            "text/plain",
            "application/json",
            "application/x-ndjson",
            "application/octet-stream",
            "image/png",
            "video/mp4",
            "audio/wav",
        ):
            raise Refusal("unsupported_media", 415)
        aid = uuid4()
        with (
            self.blobs.writer("vault", mime) as raw,
            self.blobs.writer("visible", "text/plain") as visible,
        ):
            pending = bytearray()

            def emit(chunk):
                pending.extend(chunk)
                if len(pending) >= 65536:
                    visible.write(pending)
                    pending.clear()

            decoder = Decoder(mime, b.branch, emit)
            for part in chunks(parts):
                raw.write(part)
                decoder.feed(part)
            decoder.finish()
            if pending:
                visible.write(pending)
            original = raw.seal()
            view = visible.seal()
            slices, coverage = windows(visible.temp[0], view.size_bytes)
            reading = distill(
                slices,
                coverage,
                aid,
                original,
                b.source,
                confirmed=confirmed,
                confidence=confidence,
                opaque=decoder.opaque,
            )
            reading.verify(view.size_bytes)
            pyramid = reading.pyramid
            mark = pyramid.mark
            # Do not turn an edited salutation, a new UUID or a moved byte span into a net change.
            if decoder.opaque or coverage < 1:
                meaning = original.sha256 if decoder.opaque else view.sha256
            else:
                short_view = slices[0][1].encode()
                meaning = [
                    [(c.role, " ".join(c.text.split())) for c in pyramid.lod1],
                    [
                        (
                            e.relation,
                            " ".join(short_view[e.span.start : e.span.end].decode().split()),
                        )
                        for e in reading.proofs
                    ],
                ]
            signature = digest(
                [meaning, mark.model_dump(), mime, pyramid.conditions, pyramid.advisory]
            )
            lead = pyramid.lod1[0]
            snap = Snapshot(
                signature,
                mark.status,
                mark.risk,
                reading.stance,
                lead=digest(decision_key(pyramid)) if lead.role == "conclusion" else "",
                condition_hash=digest(pyramid.conditions) if lead.role == "conclusion" else "",
            )
            event = digest([original.sha256, mime, confirmed, confidence])
            now = self.clock.utc()

            def commit(c, rev, prior):
                p = pyramid.model_copy(update={"revision": rev})
                # The raw stream never goes into an inline envelope.
                short = (
                    p.lod0.text
                    if mark.status in ("draft", "withdrawn") or p.superseded
                    else (slices[0][1] if 0 < view.size_bytes <= 1024 else "")
                )
                env = envelope(
                    short,
                    original if decoder.opaque else view,
                    version="0.1",
                    event_id=uuid4(),
                    artifact_id=aid,
                    domain_id=b.domain,
                    topic_id=b.topic,
                    source_id=b.source,
                    branch_id=b.branch,
                    epoch=epoch,
                    seq=seq,
                    revision=rev,
                    committed_at=now,
                    mark=mark,
                )
                raw.publish(c)
                if view.size_bytes:
                    visible.publish(c)
                version, known = self.glossary(b.domain)
                report = meter([reading.features], aid, rev, now, known=known, version=version)
                if prior:
                    c.execute("DELETE FROM artifacts WHERE id=?", (prior,))
                c.execute(
                    "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(aid),
                        b.scope,
                        rev,
                        original.sha256,
                        view.sha256 if view.size_bytes else None,
                        now.timestamp() + 86400,
                        p.model_dump_json(),
                        report.model_dump_json(),
                        env.model_dump_json(),
                        json.dumps(asdict(reading.features)),
                    ),
                )
                c.executemany(
                    "INSERT INTO nodes VALUES(?,?,?,?,?)",
                    [
                        (str(aid), 2, i, str(n.claim.node_id), n.model_dump_json())
                        for i, n in enumerate(reading.dag)
                    ]
                    + [
                        (str(aid), 3, i, str(n.node_id), n.model_dump_json())
                        for i, n in enumerate(reading.proofs)
                    ],
                )

            with self.db.lock:
                self.fold.apply(
                    b,
                    epoch,
                    seq,
                    snap,
                    now=now.timestamp(),
                    artifact=str(aid),
                    event=event,
                    commit=commit,
                )
                active = self.db.conn.execute(
                    "SELECT artifact FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
                ).fetchone()[0]
        with self.db.lock:
            self.blobs.collect()
        return UUID(active) if active else None

    def withdraw(self, b, epoch, seq):
        def drop(c, rev, previous):
            c.execute("DELETE FROM artifacts WHERE id=?", (previous,))

        with self.db.lock:
            rev = self.fold.apply(
                b,
                epoch,
                seq,
                Snapshot(digest("withdrawn"), "withdrawn", "red"),
                now=self.clock.utc().timestamp(),
                commit=drop,
            )
            self.blobs.collect()
            return rev

    def sweep(self):
        with self.db.lock:
            self._purge("expires<=?", (self.clock.utc().timestamp(),))

    def clear_originals(self, profile, artifact=None):
        with self.db.lock:
            scope = str(UUID(str(profile))) + "/%"
            if artifact is None:
                return self._purge("scope LIKE ?", (scope,))
            return self._purge("scope LIKE ? AND id=?", (scope, str(artifact)))

    def _purge(self, where, params):
        c = self.db.conn
        expired = c.execute(
            f"SELECT id FROM artifacts WHERE raw_hash IS NOT NULL AND {where}", params
        ).fetchall()
        if expired:
            for entry in expired:
                row = c.execute("SELECT * FROM artifacts WHERE id=?", (entry["id"],)).fetchone()
                p = LodPyramid.model_validate_json(row["pyramid"]).model_copy(update={"lod4": None})
                archived = []
                try:
                    for n in c.execute(
                        "SELECT pos,data FROM nodes WHERE artifact=? AND layer=3", (entry["id"],)
                    ).fetchall():
                        evidence = Evidence.model_validate_json(n["data"])
                        excerpt = self.visible_range(row, evidence.span)
                        record = ArchivedEvidence(
                            **evidence.model_dump(), excerpt=excerpt, checksum=digest(excerpt)
                        )
                        archived.append((record.model_dump_json(), entry["id"], n["pos"]))
                except Refusal:
                    # A damaged view must never prevent revoking or deleting an original.
                    archived.clear()
                    p = p.model_copy(update={"lod3": None, "lod2": None})
                env = CognitiveEnvelope.model_validate_json(row["envelope"])
                env = env.model_copy(update={"payload": Inline(kind="inline", text=p.lod0.text)})
                with self.db.write(cleanup=True) as c:
                    if not p.lod2:
                        c.execute("DELETE FROM nodes WHERE artifact=? AND layer=2", (entry["id"],))
                    if not p.lod3:
                        c.execute("DELETE FROM nodes WHERE artifact=? AND layer=3", (entry["id"],))
                    c.executemany(
                        "UPDATE nodes SET data=? WHERE artifact=? AND layer=3 AND pos=?", archived
                    )
                    c.execute(
                        "UPDATE artifacts SET raw_hash=NULL,visible_hash=NULL,pyramid=?,envelope=? WHERE id=?",
                        (p.model_dump_json(), env.model_dump_json(), row["id"]),
                    )
            self.blobs.collect()
        return len(expired)

    def row(self, scope, aid, revision=None):
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT * FROM artifacts WHERE id=? AND scope=?", (str(aid), scope)
            ).fetchone()
            if not row:
                raise Refusal("gone", 410)
            if revision is not None and row["revision"] != revision:
                raise Refusal("wrong_version", 409)
            if row["raw_hash"] and row["expires"] <= self.clock.utc().timestamp():
                self.sweep()
                return self.row(scope, aid, revision)
            for area, col in (("visible", "visible_hash"), ("vault", "raw_hash")):
                if row[col]:
                    record = self.blobs.record(area, row[col])
                    if not record or record["bad"]:
                        raise Refusal("corrupt_object", 500)
            return row

    def reference_allowed(self, scope, aid, ref):
        with self.db.lock:
            row = self.row(scope, aid)
            stored = CognitiveEnvelope.model_validate_json(row["envelope"])
            return stored.payload == ref and ref.sha256 in (row["visible_hash"], row["raw_hash"])

    def visible_range(self, row, span):
        if str(span.view_id) != row["id"] or not row["visible_hash"]:
            raise Refusal("foreign_span", 403)
        with self.db.lock:
            obj = self.blobs.record("visible", row["visible_hash"])
            ref = ArtifactRef(
                kind="artifact_ref",
                sha256=row["visible_hash"],
                size_bytes=obj["size"],
                merkle_root=obj["root"],
                mime_type="text/plain",
                chunk_bytes=1048576,
                scheme="sha256-rfc9162-v1",
            )
            try:
                return self.blobs.read("visible", ref, span.start, span.end).decode()
            except UnicodeError:
                raise Refusal("split_character", 416) from None

    def heads(self, b):
        with self.db.lock:
            rows = self.db.conn.execute(
                """SELECT name,artifact,digest FROM branches
              WHERE scope=? AND artifact IS NOT NULL ORDER BY name""",
                (b.scope,),
            ).fetchall()
            return [(r["name"], self.row(b.scope, r["artifact"]), r["digest"]) for r in rows]

    def report(self, b):
        with self.db.lock:
            rows = self.heads(b)
            if not rows:
                raise Refusal("empty", 410)
            distinct = {}
            for _, row, _ in rows:
                f = Features(**json.loads(row["features"]))
                if f.claims or "opaque" in f.flags:
                    distinct[row["visible_hash"] or row["id"]] = f
            f, d = self.fold.pressure(b, self.clock.utc().timestamp())
            ver, known = self.glossary(b.domain)
            return meter(
                list(distinct.values()),
                UUID(rows[0][1]["id"]),
                self.fold.diff(b).revision,
                self.clock.utc(),
                known=known,
                version=ver,
                flips=f,
                drafts=d,
                conflict=self.fold.disputed(b),
            )
