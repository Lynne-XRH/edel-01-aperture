"""One isolated local workspace. Demo time never touches the personal database."""

import threading
import time
from collections import deque
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from ..clock import Clock
from ..contracts import CognitiveEnvelope, DomainPlasticityState, Feedback
from ..disclosure import Reader
from ..engines.remote import Remote
from ..errors import Refusal
from ..folding import Branch, Latest
from ..library import Library
from ..providers import Synthetic
from ..storage.blobs import BLOCK, index_size
from ..storage.database import Database
from .theater import Theater

DEMO = UUID(int=1)
PERSONAL = UUID(int=2)
EXAMPLE = """<think>模拟草稿：先全部开放？证据不足，撤回此想法。</think>
结论：建议先向 5% 的用户开放新版本。
前提：低峰期的响应时间已达到目标。
证据：灰度组 95% 的请求在 180 毫秒内完成。
证据：连续三轮小流量回放均通过。
风险：当前样本没有覆盖晚高峰。
反例：上次高峰期的延迟曾翻倍。"""


class DemoClock(Clock):
    """UTC with an independent fixed epoch, plus real elapsed time and explicit jumps."""

    def __init__(self):
        self.origin = time.monotonic()
        self.offset = 0.0

    def mono(self):
        return time.monotonic() - self.origin + self.offset

    def utc(self):
        return datetime(2026, 1, 1, 9, tzinfo=UTC) + timedelta(seconds=self.mono())

    def advance(self, seconds):
        if seconds < 0:
            raise Refusal("invalid_jump")
        self.offset += seconds


def step_record(state):
    return {
        "at": state.as_of.isoformat(),
        "d": state.card.difficulty,
        "s": state.card.stability,
        "r": state.retrievability,
        "base": state.baseline_level,
        "reviews": state.review_count,
    }


class Workspace:
    def __init__(self, root, *, demo, clock=None):
        self.demo = demo
        self.cycle = 0
        self.clock = clock or (DemoClock() if demo else Clock())
        # A disposable playback workspace has no nested theater or running clock.
        self.theater = Theater(self) if demo and clock is None else None
        self.db = Database(root)
        self.lib = Library(self.db, self.clock)
        self.reader = Reader(self.lib, DEMO if demo else PERSONAL)
        self.provider = Synthetic(self.clock, seed=20261223)
        self.remote = Remote(self.reader)
        self.changes = deque(maxlen=80)
        self.change_domain = None
        self.history_lock = threading.Lock()
        self.metrics = None
        self.busy = threading.Lock()
        self.state = {"focused": False}

    def record(self, d=None):
        d = d or self.reader.control.current
        coords = (d.baseline, d.level)
        with self.history_lock:
            domain = self.reader.control.domain
            if domain != self.change_domain:
                self.changes.clear()
                self.change_domain = domain
            if not self.changes or self.changes[-1][1:] != coords:
                self.changes.append((round(self.clock.mono(), 2), *coords))

    def sample(self, s):
        decision = self.reader.control.sample(s)
        self.record(decision)
        return decision

    def seed(self):
        if self.demo:
            self.train("systems", 2)
            self.submit("systems", "rollout", "review", EXAMPLE, confidence=0.94)
            self.reader.select("systems", "rollout")
            self.run_for(110)
        else:
            with self.db.lock:
                last = self.db.conn.execute(
                    "SELECT scope FROM artifacts WHERE scope LIKE ? ORDER BY rowid DESC LIMIT 1",
                    (str(PERSONAL) + "/%",),
                ).fetchone()
                if last:
                    _, domain, topic = last[0].split("/")
                    self.reader.select(domain, topic)

    def submit(
        self, domain, topic, source, text, *, confidence=None, branch="main", mime="text/plain"
    ):
        b = Branch(self.reader.profile, domain, topic, source, branch)
        epoch = self.lib.fold.register(b)
        with self.db.lock:
            seq = (
                self.db.conn.execute(
                    "SELECT seq FROM branches WHERE scope=? AND name=?", (b.scope, b.name)
                ).fetchone()[0]
                + 1
            )
        parts = [text.encode()] if isinstance(text, str) else text
        return self.lib.import_stream(
            b, epoch, seq, parts, mime=mime, confirmed=True, confidence=confidence
        )

    def run_for(self, seconds):
        if not self.demo:
            raise Refusal("demo_only", 403)
        for _ in range(seconds):
            self.clock.advance(1)
            self.provider.tick()
        self.reader.maintain()

    def train(self, domain, count):
        if not self.demo:
            raise Refusal("demo_only", 403)
        for _ in range(count):
            self.clock.advance(86400)
            self.provider.tick()
            day = self.clock.utc().date().isoformat()
            self.submit(domain, "training", "trainer", f"结论：完成 {day} 的示例阅读。")
            view = self.reader.select(domain, "training")
            self.reader.feedback(
                Feedback(
                    feedback_id=uuid4(),
                    exposure_id=UUID(view["sources"][0]["exposure_id"]),
                    state_version=view["state_version"],
                    rating="EXPANDED",
                )
            )
            self.record()

    def jump(self, days):
        if not self.demo or days not in (1, 7, 30):
            raise Refusal("demo_only", 403)
        self.clock.advance(days * 86400)
        self.reader.control.tick()
        self.provider.tick()
        self.reader.maintain()
        self.record()

    def preset(self, name):
        if not self.demo:
            raise Refusal("demo_only", 403)
        if not self.busy.acquire(blocking=False):
            raise Refusal("busy", 429)
        try:
            domain = "systems"
            if name == "expert":
                if self.reader.control.current.locked or not self.provider.connected:
                    raise Refusal("collapsed", 409)
                self.train(domain, 7)
                self.submit(domain, "rollout", "review", EXAMPLE, confidence=0.94)
                self.reader.select(domain, "rollout")
                self.run_for(110)
            elif name == "oscillation":
                # Feed real incomplete drafts while preserving a committed, readable snapshot.
                self.submit(
                    domain,
                    name,
                    "writer",
                    "<think>比较过四种设计，废弃三种。</think>"
                    "结论：先保留离线索引。前提：需要断网查询。证据：查询耗时为 40 毫秒。",
                    confidence=0.9,
                )
                for i in range(24):
                    self.submit(domain, name, "writer", f"<think>未定方案 {i}，重新检查</think>")
                self.reader.select(domain, name)
            elif name == "dispute":
                self.submit(
                    domain,
                    name,
                    "alpha",
                    "结论：批准上线。前提：低峰期验收已通过。证据：测试延迟达标。",
                    confidence=0.91,
                )
                self.submit(
                    domain,
                    name,
                    "beta",
                    "结论：暂缓上线。前提：必须通过高峰测试。证据：压力测试存在超时。",
                    confidence=0.76,
                )
                self.reader.select(domain, name)
            elif name == "pointer":
                self._pointer(domain, name)
            else:
                raise Refusal("unknown_preset")
            self.record()
        finally:
            self.busy.release()

    def _pointer(self, domain, topic):
        def blocks():
            for n in range(64):
                yield bytes([n]) * BLOCK

        aid = self.submit(domain, topic, "cas", blocks(), mime="application/octet-stream")
        self.reader.select(domain, topic)
        row = self.lib.row(self.reader.branch.scope, aid)
        env = CognitiveEnvelope.model_validate_json(row["envelope"])
        ref = env.payload
        storage = self.lib.blobs
        stats = {}
        # Verify a boundary locally, without returning any bytes to the browser.
        storage.read("vault", ref, BLOCK - 32768, BLOCK + 32768, stats=stats)
        slot = Latest()
        references = 0
        total = 0
        for seq in range(16384):
            slot.push((seq, ref))
            references += 1
            total += ref.size_bytes
        last, _ = slot.take(self.clock.mono())
        kept = int(last[0] == references - 1)
        path, idx = storage.paths("vault", ref.sha256)
        self.metrics = {
            "artifact_id": str(aid),
            "logical": total,
            "physical": path.stat().st_size,
            "index": idx.stat().st_size,
            "expected_index": index_size(ref.size_bytes),
            "allocated": (path.stat().st_blocks + idx.stat().st_blocks) * 512,
            "read": stats["read_bytes"],
            "proof": stats["proof_bytes"],
            "slice": 65536,
            "folded": references - kept,
            "references": references,
            "sha256": ref.sha256,
        }

    def charts(self):
        reader = self.reader
        b = reader.branch
        if not b:
            return {"history": [], "forecast": [], "steps": [], "today": False}
        with self.db.lock:
            args = (str(reader.profile), b.domain)
            rows = self.db.conn.execute(
                """SELECT checkpoint FROM history WHERE profile=? AND domain=?
                ORDER BY day DESC LIMIT 30""",
                args,
            ).fetchall()
            history = [
                step_record(DomainPlasticityState.model_validate_json(row[0]))
                for row in reversed(rows)
            ]
            curve = reader.memory.curve(reader.profile, b.domain)
            now = curve[0]
            self.record()
            with self.history_lock:
                steps = list(self.changes)
            return {
                "history": history,
                "forecast": [step_record(s) for s in curve],
                "steps": steps,
                "today": bool(
                    now.card.last_review and (now.as_of - now.card.last_review).days == 0
                ),
                "due": now.card.due.isoformat(),
            }

    def snapshot(self):
        with self.db.lock:
            r = self.reader
            b = r.branch
            data = {
                "profile": "demo" if self.demo else "local",
                "focused": self.state["focused"],
                "connected": self.provider.connected,
                "at": self.clock.utc().isoformat(),
                "domain": b.domain if b else None,
                "topic": b.topic if b else None,
                "revision": r.version,
                "warnings": r.delta.warnings if r.delta else 0,
                "original": bool(
                    b
                    and self.db.conn.execute(
                        "SELECT 1 FROM artifacts WHERE scope=? AND raw_hash IS NOT NULL LIMIT 1",
                        (b.scope,),
                    ).fetchone()
                ),
                "policy": asdict(r.control.current),
                "remote": self.remote.status(),
                "metrics": None,
                "signal": [round(v.load, 3) for v in list(self.provider.history)[-90:]],
            }
            if b and b.topic == "pointer" and self.metrics:
                try:
                    if self.lib.row(b.scope, self.metrics["artifact_id"])["raw_hash"]:
                        data["metrics"] = self.metrics
                except Refusal:
                    pass
            return data
