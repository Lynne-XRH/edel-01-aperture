"""Request-driven synthetic stream, isolated even from the ordinary demo archive."""

import hashlib
import tempfile
import threading
import time
from collections import deque
from contextlib import ExitStack
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from ..clock import VirtualClock
from ..contracts import LodPyramid, Record
from ..errors import Refusal
from . import playbill

DOMAIN = "orders"
TOPIC = "cutover"


class TheaterAction(Record):
    action: Literal["start", "step", "spike", "recover", "evidence", "stop"]
    run: UUID
    tick: Annotated[int, Field(ge=1, lt=playbill.TICKS)] | None = None


def _grams(text):
    # Detect draft-only substrings, including a truncated or repeated leak.
    return {text[i : i + 6] for i in range(len(text) - 5)}


class Audit:
    """Compare the known synthetic input with the stored view and projected text."""

    def __init__(self):
        self.chars = self.noise = self.flips = self.conflicts = 0
        self.directions = {}
        self.visible = {}
        self.private = set()
        self.public = set()
        self.disputed = False
        self.condition = None

    def observe(self, ws, source, raw, aid):
        before, _, rest = raw.partition("<think>")
        draft, _, after = rest.partition("</think>")
        visible = before + "\n" + after
        self.chars += len(raw)
        self.noise += len(raw) - len(before) - len(after)
        direction = draft.split("｜", 1)[0]
        self.flips += int(self.directions.get(source, direction) != direction)
        self.directions[source] = direction
        self.private.update(_grams(draft))
        self.public.update(_grams(visible))
        # For a pure draft Fold must keep the prior artifact, byte for byte.
        if visible.strip():
            self.visible[source] = (aid, hashlib.sha256(visible.encode()).hexdigest())
        if source not in self.visible or self.visible[source][0] != aid:
            raise Refusal("theater_boundary", 500)
        bindings = []
        for _, row, _ in ws.lib.heads(ws.reader.branch):
            pyramid = LodPyramid.model_validate_json(row["pyramid"])
            owner = pyramid.mark.source_ids[0]
            if self.visible.get(owner) != (pyramid.artifact_id, row["visible_hash"]):
                raise Refusal("theater_boundary", 500)
            if playbill.CONDITION in visible or self.condition is not None:
                bindings.append(
                    pyramid.conditions_complete
                    and any(
                        playbill.CONDITION in text and ws.lib.visible_range(row, span) == text
                        for text, span in zip(
                            pyramid.conditions, pyramid.condition_spans, strict=True
                        )
                    )
                )
        if bindings:
            self.condition = all(bindings)

    def leaked(self, text):
        """Count the union of private matches, never count a shared public phrase."""
        hits = set()
        for start in range(len(text) - 5):
            word = text[start : start + 6]
            if word in self.private and word not in self.public:
                hits.update(range(start, start + 6))
        return len(hits)

    def stats(self, view):
        conflict = "conflict" in view["entropy"]["flags"]
        self.conflicts += int(conflict and not self.disputed)
        self.disputed = conflict
        screen = "\n".join([view["advisory"], *(i["text"] for i in view["items"])])
        return {
            "chars": self.chars,
            "noise_chars": self.noise,
            "flips": self.flips,
            "branches": view["branch_count"],
            "conflicts": self.conflicts,
            "condition": self.condition,
            "condition_visible": playbill.CONDITION in screen,
            "units": len(view["items"]),
            "leaked": self.leaked(screen),
        }


class Play:
    def __init__(self, run):
        from .workspace import Workspace

        self.run = run
        self.tick = -1
        self.audit = Audit()
        self.source = ""
        self.spike_ms = None
        self.last_peak = None
        self.history = deque(maxlen=7)
        with ExitStack() as resources:
            root = resources.enter_context(tempfile.TemporaryDirectory(prefix="regulator-play-"))
            ws = self.ws = Workspace(root, demo=True, clock=VirtualClock())
            resources.callback(ws.db.close)
            resources.callback(ws.reader.close)
            ws.provider.start(ws.sample)
            resources.callback(ws.provider.stop)
            ws.reader.control.bind(ws.provider)
            ws.provider.tick()
            # Earn a real domain baseline, without writing to either user-facing profile.
            ws.train(DOMAIN, 7)
            self.resources = resources.pop_all()

    def close(self):
        self.resources.close()

    def peak(self):
        self.last_peak = self.ws.clock.mono()
        start = time.perf_counter_ns()
        self.ws.provider.set(0.92)
        self.spike_ms = (time.perf_counter_ns() - start) / 1e6

    def record_level(self):
        level = self.ws.reader.control.current.level
        if not self.history or level != self.history[-1]:
            self.history.append(level)

    def advance(self, seconds):
        # Feed fresh samples, including every intermediate second of fast recovery.
        for _ in range(round(seconds * 2)):
            self.ws.clock.advance(0.5)
            hold = self.last_peak is not None and self.ws.clock.mono() - self.last_peak < 1
            self.ws.provider.set(0.92 if hold else 0.25)
            self.record_level()

    def step(self, tick):
        if tick != self.tick + 1 or tick >= playbill.TICKS:
            raise Refusal("theater_sequence", 409)
        ws = self.ws
        if tick:
            self.advance(4 if tick >= 45 else 0.5)
        if tick == 40:
            self.peak()
        source, raw = playbill.cue(tick)
        body = raw.encode()
        aid = ws.submit(
            DOMAIN,
            TOPIC,
            source,
            (body[i : i + 128] for i in range(0, len(body), 128)),
            confidence=0.94 if source == "Agent-A" else 0.89,
        )
        if not tick:
            ws.reader.select(DOMAIN, TOPIC)
            ws.run_for(110)
        self.audit.observe(ws, source, raw, aid)
        self.tick, self.source = tick, source
        return self.frame(raw)

    def frame(self, raw=""):
        ws = self.ws
        view = ws.reader.view()
        policy = view["policy"]
        # Keep the real projection. No grading, cursor or LOD 4 capabilities leave this workspace.
        sources = view.pop("sources")
        self.record_level()
        control = ws.reader.control
        now = ws.clock.mono()
        unlock = control.calm_since
        rise = control.rise_since
        return {
            "run": self.run,
            "tick": self.tick,
            "act": 1 + sum(self.tick >= i for i in (12, 26, 40)),
            "ticks": playbill.TICKS,
            "source": self.source,
            "raw": raw,
            "view": view,
            "stats": self.audit.stats(view),
            "has_evidence": not policy["locked"] and bool(sources and "3" in sources[0]["nodes"]),
            "recovery": {
                "scale": 8 if self.tick >= 45 else 1,
                "unlock_in": max(0, 5 - (now - unlock)) if unlock is not None else None,
                "rise_in": max(0, 10 - (now - rise)) if rise is not None else None,
                "peak_ms": self.spike_ms,
                "levels": list(self.history),
            },
        }

    def evidence(self):
        reader = self.ws.reader
        view = reader.view()
        if view["policy"]["locked"]:
            raise Refusal("collapsed", 403)
        source = view["sources"][0]
        node = source["nodes"].get("3")
        if not node:
            raise Refusal("unreachable", 403)
        page = reader.expand(
            UUID(source["artifact_id"]), UUID(node), expected_revision=source["revision"]
        )
        if any(self.audit.leaked(i["text"]) for i in page["items"]):
            raise Refusal("theater_boundary", 500)
        excerpts = {k: page[k] for k in ("items", "mark", "layer", "advisory", "revision")}
        excerpts["stats"] = self.audit.stats({**view, **excerpts})
        return excerpts


class Theater:
    """At most one run per demo. There is no timer, socket or server-side play task."""

    def __init__(self, owner):
        self.owner = owner
        self.lock = threading.RLock()
        self.current = None
        self.retired = deque(maxlen=32)

    def close(self):
        with self.lock:
            if self.current:
                self.retired.append(self.current.run)
                self.current.close()
                self.current = None

    def dispatch(self, command, cycle):
        with self.lock:
            if cycle != self.owner.cycle:
                raise Refusal("profile_changed", 409)
            kind, run = command.action, command.run
            if (kind == "step") != (command.tick is not None):
                raise Refusal("theater_sequence", 409)
            play = self.current
            if kind == "stop":
                if play and play.run != run:
                    raise Refusal("theater_expired", 409)
                if play:
                    self.close()
                elif run not in self.retired:
                    self.retired.append(run)
                return {"stopped": True}
            if kind == "start":
                if run in self.retired or play and play.run == run:
                    raise Refusal("theater_expired", 409)
                self.close()
                try:
                    self.current = Play(run)
                    return self.current.step(0)
                except BaseException:
                    self.close()
                    raise
            if not play or play.run != run:
                raise Refusal("theater_expired", 409)
            if kind == "step":
                return play.step(command.tick)
            if kind == "evidence":
                return play.evidence()
            if kind == "spike":
                play.peak()
            elif kind == "recover":
                play.advance(46)
            return play.frame()
