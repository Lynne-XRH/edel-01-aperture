"""Synchronous priority path. No storage, model or worker waits while scoring a sample."""

import math
import threading
from dataclasses import dataclass

from ..clock import Clock
from ..errors import Refusal
from ..folding import Latest

BUDGET = {1: (0, 1, 1), 2: (1, 2, 1), 3: (1, 3, 1), 4: (2, 4, 2), 5: (3, 5, 3)}


@dataclass(frozen=True)
class Decision:
    policy_seq: int
    baseline: int
    level: int
    target: int
    lod: int
    chunk_cap: int
    branch_cap: int
    raw: float | None
    p: float
    e: float
    q: float
    penalty: int
    ceiling: int
    locked: bool
    reasons: tuple[str, ...]
    trial: bool
    offer: bool


def pressure(b, e, p, ceiling=5, trial=False, *, rising=False):
    q = round(0.60 * e + 0.40 * p, 12)
    k = sum(q >= x for x in ((0.30, 0.50, 0.70) if rising else (0.35, 0.55, 0.75)))
    return q, k, min(ceiling, 5, max(1, b + int(trial) - k))


class Controller:
    def __init__(self, clock=None):
        self.clock = clock or Clock()
        self.lock = threading.RLock()
        self.channel = Latest()
        self.domain = None
        self.base = self.level = 1
        self.e = 0.0
        self.status = "converged"
        self.partial = self.red = False
        self.identity = None
        self.last_seq = -1
        self.last_time = self.last_end = None
        self.p = self.raw = None
        self.seq = self.generation = 0
        self.emergency = False
        self.calm_since = self.rise_since = None
        self.hold_until = self.trial_until = 0.0
        self.trial_limit = 5
        self.comfort = []
        self.declined = False
        self.current = None
        self.tick()

    def bind(self, provider):
        with self.lock:
            self.identity = provider.identity if provider else None
            self.last_time = self.raw = self.p = self.calm_since = self.rise_since = (
                self.last_end
            ) = None
            self.last_seq = -1
            self.trial_until = 0.0
            self.generation += 1
            return self.tick()

    def configure(self, domain, baseline, entropy, *, status="converged", partial=False, red=False):
        with self.lock:
            if baseline not in BUDGET or not 0 <= entropy <= 1:
                raise Refusal("invalid_policy_input")
            if domain != self.domain:
                self.domain = domain
                self.level = 1
                self.rise_since = None
                self.comfort.clear()
                self.trial_until = 0.0
                self.generation += 1
            self.base, self.e = baseline, entropy
            self.status, self.partial, self.red = status, partial, red
            return self.tick()

    def collapse(self):
        with self.lock:
            self.hold_until = self.clock.mono() + 60
            self.comfort.clear()
            self.generation += 1
            return self._decide(self.clock.mono(), urgent=True)

    def sample(self, s):
        with self.lock:
            now = self.clock.mono()
            end = s.window_end_mono_s
            if (
                (s.provider, s.stream_id, s.epoch) != self.identity
                or s.seq <= self.last_seq
                or s.quality < 0.6
                or end is None
                or not 0 <= now - end <= 2
                or not 0 <= now - s.received_mono_s <= 2
                or (self.last_end is not None and end < self.last_end)
            ):
                return self._decide(now)
            fresh = self.last_end is not None and now - self.last_end <= 2
            if not fresh:
                self.calm_since = self.rise_since = None
            peak = s.load >= 0.85
            if peak:
                if not self.emergency:
                    self.generation += 1
                self.emergency = True
            if self.emergency:
                if s.load >= 0.65:
                    self.calm_since = None
                elif self.calm_since is None:
                    self.calm_since = now
                elif now - self.calm_since >= 5:
                    self.emergency = False
                    self.calm_since = None
                    self.rise_since = None
            if not fresh:
                self.p = s.load
            else:
                weight = -math.expm1(-(now - self.last_time) / 2)
                self.p += weight * (s.load - self.p)
            self.raw, self.last_time, self.last_end, self.last_seq = s.load, now, end, s.seq
            return self._decide(now, urgent=peak)

    def tick(self):
        with self.lock:
            return self._decide(self.clock.mono())

    def trial(self, accept=True):
        with self.lock:
            d = self.tick()
            if not accept:
                self.declined = True
                self.trial_until = 0
            elif not d.trial and self._low(d.p, d.q, d.ceiling) and self.level < 5:
                self.trial_until = self.clock.mono() + 60
                self.trial_limit = self.level + 1
                self.rise_since = None
            self.comfort.clear()
            return self.tick()

    def reviewed(self, rating, baseline, fingerprint):
        with self.lock:
            if rating == "COMFORTABLE":
                self.base = min(self.base, baseline)
                if fingerprint not in self.comfort:
                    self.comfort = (self.comfort + [fingerprint])[-3:]
            else:
                self.base = baseline
                self.comfort.clear()
                if rating == "EXPANDED":
                    return self.trial()
            return self.tick()

    def _low(self, p, q, ceiling):
        return self.status == "converged" and ceiling == 5 and p < 0.4 and q < 0.3

    def _decide(self, now, urgent=False):
        reasons = []
        ceiling = 5
        locked = self.emergency or now < self.hold_until
        missing = False
        if self.identity is None:
            reasons.append("assumed")
            p = 0.35
            ceiling = 3
        elif self.last_end is None or now - self.last_end > 2:
            reasons.append("stale")
            p = max(0.5, self.p or 0)
            ceiling = 2
            missing = True
            self.calm_since = None
        else:
            p = self.p
        if self.status in ("withdrawn", "draft", "missing", "corrupt"):
            reasons.append("no_result")
            ceiling = 1
        if self.emergency:
            reasons.append("spike")
        if now < self.hold_until:
            reasons.append("manual_hold")
        if locked:
            ceiling = 1
        if max(self.raw or 0, p) >= 0.7:
            reasons.append("high_load")
            ceiling = min(ceiling, 2)
        if self.e >= 0.8:
            reasons.append("high_entropy")
            ceiling = min(ceiling, 2)
        if self.red or self.status == "disputed":
            reasons.append("dispute_or_risk")
            ceiling = min(ceiling, 2)
        if self.partial or self.status == "provisional":
            reasons.append("provisional")
            ceiling = min(ceiling, 3)
        low = self._low(p, pressure(self.base, self.e, p)[0], ceiling)
        if not low:
            self.trial_until = 0
        trial = now < self.trial_until
        if trial:
            ceiling = min(ceiling, self.trial_limit)
        q, k, target = pressure(self.base, self.e, p, ceiling, trial)
        rising = pressure(self.base, self.e, p, ceiling, trial, rising=True)[2]
        old = self.current
        if old and target < old.target:
            self.rise_since = None
        if target < self.level:
            self.level = target
            self.rise_since = None
        elif rising <= self.level or missing or locked:
            self.rise_since = None
        elif self.rise_since is None:
            self.rise_since = now
        elif now - self.rise_since >= 10:
            self.level += 1
            self.rise_since = now if self.level < rising else None
        if k:
            reasons.append("pressure")
        if self.level < target:
            reasons.append("slow_recovery")
        self.seq += 1
        self.current = Decision(
            self.seq,
            self.base,
            self.level,
            target,
            *BUDGET[self.level],
            self.raw,
            p,
            self.e,
            q,
            k,
            ceiling,
            locked,
            tuple(reasons),
            trial,
            low and len(self.comfort) >= 3 and not self.declined and self.level < 5,
        )
        self.channel.push(self.current, urgent=urgent or bool(old and self.level < old.level))
        return self.current
