"""Load input only. No device drivers, network discovery or recordings."""

import asyncio
import math
import random
import threading
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from ..clock import Clock
from ..contracts import PhysiologicalLoadSample
from ..errors import Refusal


class CognitiveStateProvider(Protocol):
    def start(self, callback=None): ...
    def samples(self) -> AsyncIterator[PhysiologicalLoadSample]: ...
    def latest(self) -> PhysiologicalLoadSample | None: ...
    def stop(self): ...


class Manual:
    kind = "manual"
    clock_type = "local_monotonic"

    def __init__(self, clock=None, value=0.25, stream="simulator"):
        self.clock = clock or Clock()
        self.value = value
        self.stream = stream
        self.active = False
        self.history = deque(maxlen=1200)
        self.lock = threading.RLock()
        self.start()

    def start(self, callback=None):
        with self.lock:
            self.epoch = uuid4()
            self.seq = 0
            self.history.clear()
            self.callback = callback
            self.active = True
            self.connected = True
            self.next_save = -1
            self.current = None
            return self

    def stop(self):
        with self.lock:
            self.active = False
            self.callback = None
            self.current = None
            self.history.clear()

    @property
    def identity(self):
        return self.kind, self.stream, self.epoch

    def _emit(
        self,
        load,
        source,
        end,
        *,
        quality=1.0,
        window=0,
        channels=(),
        theta=None,
        alpha=None,
        calibration=None,
    ):
        with self.lock:
            if not self.active or not self.connected:
                return None
            self.seq += 1
            now = self.clock.mono()
            sample = PhysiologicalLoadSample(
                provider=self.kind,
                stream_id=self.stream,
                epoch=self.epoch,
                seq=self.seq,
                clock=self.clock_type,
                source_time_s=source,
                received_at=self.clock.utc(),
                received_mono_s=now,
                window_end_mono_s=end,
                window_ms=window,
                load=load,
                quality=quality,
                feature="normalized" if theta is None else "frontal_theta_alpha",
                channels=list(channels),
                theta_power=theta,
                alpha_power=alpha,
                calibration_id=calibration,
            )
            if end is not None and 0 <= now - end <= 2 and quality >= 0.60:
                # Deliver every spike synchronously, before replacing the latest-value slot.
                if self.callback:
                    self.callback(sample)
                self.current = sample
                if now >= self.next_save:
                    self.history.append(sample)
                    self.next_save = now + 0.05
            return sample

    def latest(self):
        with self.lock:
            if (
                self.connected
                and self.current
                and self.clock.mono() - self.current.window_end_mono_s <= 2
            ):
                return self.current
            return None

    def set(self, value):
        if not 0 <= value <= 1:
            raise Refusal("invalid_load")
        self.value = value
        return self.tick()

    def tick(self):
        t = self.clock.mono()
        return self._emit(self.value, t, t)

    async def samples(self):
        epoch = self.epoch
        while self.active and epoch == self.epoch:
            if value := self.tick():
                yield value
            await asyncio.sleep(0.05)


class Synthetic(Manual):
    kind = "synthetic"

    def __init__(self, *args, seed=42, **kwargs):
        self.random = random.Random(seed)
        self.noise = 0.0
        self.recovery = None
        super().__init__(*args, **kwargs)

    def ramp(self, target, seconds):
        if not (0 <= target <= 1 and seconds > 0):
            raise Refusal("invalid_ramp")
        self.recovery = (self.clock.mono(), self.value, target, seconds)

    def set(self, value):
        self.recovery = None
        return super().set(value)

    def tick(self):
        t = self.clock.mono()
        if self.recovery:
            start, initial, target, duration = self.recovery
            f = min(1.0, (t - start) / duration)
            self.value = initial + (target - initial) * f
            if f >= 1:
                self.recovery = None
        load = self.value + self.random.uniform(-self.noise, self.noise)
        return self._emit(min(1.0, max(0.0, load)), t, t)


@dataclass(frozen=True)
class Calibration:
    name: str
    low: float
    high: float
    epsilon: float = 1e-12

    def normalize(self, theta, alpha):
        if (
            not all(math.isfinite(v) for v in (self.low, self.high, self.epsilon, theta, alpha))
            or self.epsilon <= 0
            or self.high - self.low < 1e-8
            or min(theta, alpha) < 0
            or theta + alpha == 0
        ):
            raise Refusal("invalid_calibration")
        feature = math.log(theta + self.epsilon) - math.log(alpha + self.epsilon)
        return min(1.0, max(0.0, (feature - self.low) / (self.high - self.low)))


class Adapter(Manual):
    """Passive bridge for already windowed driver features. Never synthesize a device heartbeat."""

    def tick(self):
        raise Refusal("device_input_required")

    def set(self, value):
        raise Refusal("device_input_required")

    def push(
        self,
        source,
        *,
        load=None,
        quality=1.0,
        theta=None,
        alpha=None,
        calibration=None,
        window=0,
        channels=(),
        **mapping,
    ):
        end = self.map_time(source, **mapping)
        if end is None or end < 0 or not math.isfinite(end):
            return None
        if theta is not None or alpha is not None:
            if calibration is None or not channels or not window or theta is None or alpha is None:
                return None
            try:
                load = calibration.normalize(theta, alpha)
            except Refusal:
                return None
        if load is None:
            return None
        return self._emit(
            load,
            source,
            end,
            quality=quality,
            window=window,
            channels=channels,
            theta=theta,
            alpha=alpha,
            calibration=calibration.name if calibration else None,
        )

    async def samples(self):
        seq = 0
        epoch = self.epoch
        while self.active and epoch == self.epoch:
            current = self.latest()
            if current and current.seq > seq:
                yield current
                seq = current.seq
            await asyncio.sleep(0.05)


class LSLAdapter(Adapter):
    kind = "lsl"
    clock_type = "lsl_local"

    def map_time(self, source, *, local_lsl_now, correction=0.0, already_corrected=False):
        return (
            self.clock.mono() + (source - local_lsl_now) + (0 if already_corrected else correction)
        )


class BrainFlowAdapter(Adapter):
    kind = "brainflow"
    clock_type = "unix"

    def __init__(
        self,
        *args,
        board_id=0,
        preset="default",
        sampling_rate=250,
        timestamp_origin="device",
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        if timestamp_origin not in ("device", "host") or sampling_rate <= 0:
            raise Refusal("board_settings")
        self.board_id = board_id
        self.preset = preset
        self.sampling_rate = sampling_rate
        self.timestamp_origin = timestamp_origin
        self.offset = None

    def map_time(self, source, *, filter_delay=0.0):
        offset = self.clock.utc().timestamp() - self.clock.mono()
        previous = self.offset
        self.offset = offset
        if filter_delay < 0 or (previous is not None and abs(offset - previous) > 0.2):
            return None
        return source - offset - filter_delay
