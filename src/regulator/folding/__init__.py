"""Fold replaceable branch snapshots. The reader acknowledges a version, not a send."""

import hashlib
import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from uuid import UUID, uuid4

from ..errors import Refusal
from .conditions import compare_conditions

RED = 1
WITHDRAWN = 2
CONFLICT = 4


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def key(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        raise Refusal("invalid_key")
    return name


@dataclass(frozen=True)
class Branch:
    profile: UUID
    domain: str
    topic: str
    source: str
    branch: str

    @property
    def scope(self):
        return f"{UUID(str(self.profile))}/{key(self.domain)}/{key(self.topic)}"

    @property
    def name(self):
        return key(self.source) + "/" + key(self.branch)


@dataclass(frozen=True)
class Snapshot:
    """No body text here. Meaning covers premises, evidence, source and uncertainty."""

    meaning: str
    status: str = "converged"
    risk: str = "amber"
    stance: int = 0
    lead: str = ""
    condition_hash: str = ""

    def __post_init__(self):
        if (
            not re.fullmatch("[a-f0-9]{64}", self.meaning)
            or self.status not in ("draft", "withdrawn", "provisional", "converged", "disputed")
            or self.risk not in ("green", "amber", "red")
            or self.stance not in (-1, 0, 1)
            or (bool(self.lead) != bool(self.condition_hash))
            or (self.lead and not re.fullmatch("[a-f0-9]{64}", self.lead))
            or (self.condition_hash and not re.fullmatch("[a-f0-9]{64}", self.condition_hash))
        ):
            raise Refusal("invalid_snapshot")

    def record(self):
        # Preserve v0.1 event identity for producers without condition metadata.
        data = asdict(self)
        if not self.lead:
            del data["lead"], data["condition_hash"]
        return data

    @property
    def signature(self):
        return digest(self.record())


@dataclass(frozen=True)
class Delta:
    revision: int
    added: tuple
    changed: tuple
    removed: tuple
    warnings: int

    @property
    def empty(self):
        return not (self.added or self.changed or self.removed or self.warnings)


class Fold:
    def __init__(self, db):
        self.db = db

    def register(self, b, *, rotate=False):
        with self.db.write() as c:
            if not c.execute("SELECT 1 FROM topics WHERE scope=?", (b.scope,)).fetchone():
                if c.execute("SELECT COUNT(*) FROM topics").fetchone()[0] >= 64:
                    raise Refusal("topic_limit", 429)
                c.execute("INSERT INTO topics(scope) VALUES(?)", (b.scope,))
            row = c.execute(
                "SELECT epoch FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
            ).fetchone()
            epoch = uuid4()
            if row:
                if not rotate:
                    return UUID(row["epoch"])
                c.execute(
                    "UPDATE branches SET epoch=?,seq=-1,event=NULL WHERE scope=? AND name=?",
                    (str(epoch), b.scope, b.name),
                )
            else:
                if (
                    c.execute("SELECT COUNT(*) FROM branches WHERE scope=?", (b.scope,)).fetchone()[
                        0
                    ]
                    >= 8
                ):
                    raise Refusal("branch_limit", 429)
                c.execute(
                    "INSERT INTO branches(scope,name,epoch) VALUES(?,?,?)",
                    (b.scope, b.name, str(epoch)),
                )
            return epoch

    @staticmethod
    def _activity(row, t):
        return {k: v for k, v in json.loads(row["activity"]).items() if 0 <= int(t) - int(k) < 10}

    def pressure(self, b, now):
        with self.db.lock:
            row = self.db.conn.execute(
                "SELECT activity FROM topics WHERE scope=?", (b.scope,)
            ).fetchone()
            bins = self._activity(row, now) if row else {}
            return tuple(sum(v[i] for v in bins.values()) for i in (0, 1))

    def apply(self, b, epoch, seq, snapshot, *, now=None, artifact=None, event=None, commit=None):
        """Bind the new artifact and replace the head in the same transaction."""
        if type(seq) is not int or not 0 <= seq < 2**53:
            raise Refusal("bad_sequence")
        now = time.time() if now is None else now
        sig = event or snapshot.signature
        with self.db.write() as c:
            branch = c.execute(
                "SELECT * FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
            ).fetchone()
            if not branch or branch["epoch"] != str(epoch):
                raise Refusal("stale_epoch", 409)
            topic = c.execute("SELECT * FROM topics WHERE scope=?", (b.scope,)).fetchone()
            if seq <= branch["seq"]:
                if seq == branch["seq"] and sig == branch["event"]:
                    return topic["revision"]
                raise Refusal("stale_sequence" if seq < branch["seq"] else "sequence_conflict", 409)
            rev = topic["revision"] + 1
            warnings = topic["warnings"] | (RED if snapshot.risk == "red" else 0)
            bins = self._activity(topic, now)
            recent = bins.setdefault(str(int(now)), [0, 0])
            old = json.loads(branch["snapshot"]) if branch["snapshot"] else None
            if old and old["stance"] * snapshot.stance == -1:
                recent[0] += 1
            if snapshot.status == "draft":
                recent[1] += 1
            elif snapshot.status == "converged":
                for pair in bins.values():
                    pair[1] = 0
            keep = bool(old and snapshot.status == "draft" and old["status"] != "draft")
            if keep:
                c.execute(
                    "UPDATE branches SET seq=?,event=? WHERE scope=? AND name=?",
                    (seq, sig, b.scope, b.name),
                )
            else:
                if snapshot.status == "withdrawn":
                    warnings |= WITHDRAWN
                if commit:
                    commit(c, rev, branch["artifact"])
                c.execute(
                    """UPDATE branches SET seq=?,event=?,digest=?,snapshot=?,artifact=?
                WHERE scope=? AND name=?""",
                    (
                        seq,
                        sig,
                        snapshot.signature,
                        json.dumps(snapshot.record()),
                        artifact,
                        b.scope,
                        b.name,
                    ),
                )
            if self._disputed(c, b.scope):
                warnings |= CONFLICT
            c.execute(
                "UPDATE topics SET revision=?,warnings=?,activity=? WHERE scope=?",
                (rev, warnings, json.dumps(bins), b.scope),
            )
            return rev

    @staticmethod
    def _disputed(c, scope):
        stances = set()
        groups = {}
        for row in c.execute(
            "SELECT snapshot,artifact FROM branches WHERE scope=? AND snapshot IS NOT NULL",
            (scope,),
        ):
            info = json.loads(row[0])
            if info["status"] == "disputed":
                return True
            if info["status"] in ("converged", "provisional"):
                stances.add(info["stance"])
                if info.get("lead"):
                    groups.setdefault(info["lead"], {})[info["condition_hash"]] = row[1]
        if {-1, 1} <= stances:
            return True

        # Only matching decisions with distinct condition digests require text.
        # The immutable projected excerpts stay in the artifact, not the control record.
        for versions in groups.values():
            if len(versions) < 2:
                continue
            previous = []
            for expected, artifact in versions.items():
                row = c.execute(
                    "SELECT pyramid FROM artifacts WHERE id=? AND scope=?", (artifact, scope)
                ).fetchone()
                if not row:
                    raise Refusal("unreachable", 409)
                conditions = tuple(json.loads(row[0]).get("conditions", ()))
                if digest(conditions) != expected:
                    raise Refusal("corrupt_conditions", 500)
                if any(compare_conditions(prior, conditions) == "conflict" for prior in previous):
                    return True
                previous.append(conditions)
        return False

    def disputed(self, b):
        with self.db.lock:
            return self._disputed(self.db.conn, b.scope)

    @staticmethod
    def _state(c, b):
        return {
            r["name"]: r["digest"]
            for r in c.execute("SELECT * FROM branches WHERE scope=?", (b.scope,))
            if r["snapshot"] and json.loads(r["snapshot"])["status"] not in ("withdrawn", "draft")
        }

    def diff(self, b):
        with self.db.lock:
            c = self.db.conn
            row = c.execute("SELECT * FROM topics WHERE scope=?", (b.scope,)).fetchone()
            if not row:
                raise Refusal("resync", 409)
            old = json.loads(row["baseline"])
            new = self._state(c, b)
            return Delta(
                row["revision"],
                tuple(sorted(new.keys() - old.keys())),
                tuple(sorted(k for k in old.keys() & new.keys() if old[k] != new[k])),
                tuple(sorted(old.keys() - new.keys())),
                row["warnings"],
            )

    def ack(self, b, revision):
        with self.db.write() as c:
            result = c.execute(
                "UPDATE topics SET baseline=?,warnings=0 WHERE scope=? AND revision=?",
                (json.dumps(self._state(c, b)), b.scope, revision),
            )
            if not result.rowcount:
                raise Refusal("stale_ack", 409)


class Latest:
    """Single replaceable slot with a separate sticky protection signal."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = None
        self.urgent = False
        self.last = -float("inf")

    def push(self, value, *, urgent=False):
        with self.lock:
            self.pending = value
            self.urgent |= urgent

    def take(self, now, *, focused=False):
        with self.lock:
            if self.pending is None or (not self.urgent and (focused or now - self.last < 0.25)):
                return None
            result = (self.pending, self.urgent)
            self.pending = None
            self.urgent = False
            self.last = now
            return result
