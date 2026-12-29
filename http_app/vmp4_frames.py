"""Bounded handoff between a forward HEVC encoder and HTTP range readers."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class Vmp4FramesFiller:
    digest: str
    output_mode: str
    start_frame: int = 0
    ahead_frames: int = 60
    max_bytes: int = 128 * 1024 * 1024
    max_frames: int = 2048
    idle_seconds: float = 30.0
    state: str = "running"
    reason: str = ""
    started_at: float = field(default_factory=time.time)
    first_frame_at: float = 0.0
    last_hit_at: float = 0.0
    stop_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    cursor: int = field(init=False)
    buffered_bytes: int = field(init=False, default=0)
    _frames: dict[int, bytes] = field(default_factory=dict, init=False, repr=False)
    _readers: dict[object, tuple[int, float]] = field(default_factory=dict, init=False, repr=False)
    _changed: threading.Condition = field(default_factory=threading.Condition, init=False, repr=False)
    _last_read: float = field(default_factory=time.monotonic, init=False)
    _requested: int = field(init=False)

    def __post_init__(self) -> None:
        self.cursor = self._requested = self.start_frame

    def available(self) -> range:
        """A snapshot of indices only. Responses must never pin the whole buffer."""
        with self._changed:
            return range(self.cursor - len(self._frames), self.cursor)

    def peek(self, index: int) -> bytes | None:
        # Header/tail probes do not move the encoder or extend its lifetime.
        with self._changed:
            return self._frames.get(index)

    def follows_playback(self, index: int) -> bool:
        with self._changed:
            return self._requested <= index <= self._requested + 1

    def reserve(self, reader: object, index: int) -> bool:
        """Pin a range's opening sample before the producer can evict it."""
        with self._changed:
            if self.stop_event.is_set() or index < self.cursor - len(self._frames):
                return False
            now = time.monotonic()
            self._last_read = now
            self.last_hit_at = time.time()
            self._readers[reader] = (index, now)
            self._requested = max(self._requested, index)
            self._changed.notify_all()
            return True

    def read(self, reader: object, index: int, timeout: float, count: int = 1) -> bytes | None:
        if not self.reserve(reader, index):
            return None
        with self._changed:
            deadline = time.monotonic() + timeout
            while self.state == "running" and not self.stop_event.is_set():
                if index < self.cursor - len(self._frames) or self.cursor >= index + count:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)
            return self._frames.get(index)

    def release_reader(self, reader: object) -> None:
        with self._changed:
            self._readers.pop(reader, None)
            self._changed.notify_all()

    def publish(self, payload: bytes) -> bool:
        """Apply backpressure before evicting a frame an active reader still needs."""
        size = len(payload)
        if size > self.max_bytes:
            raise ValueError(f"VMP4 sample exceeds frame buffer: {size} > {self.max_bytes}")
        with self._changed:
            while not self.stop_event.is_set():
                now = time.monotonic()
                remaining = self._last_read + self.idle_seconds - now
                if remaining <= 0:
                    self.reason = "idle"
                    self.stop_event.set()
                    return False
                oldest = self._requested
                # An abandoned sibling connection must not block an active
                # range until its per-frame wait expires.
                for reader, (index, touched) in list(self._readers.items()):
                    lifetime = touched + min(10.0, self.idle_seconds) - now
                    if lifetime <= 0:
                        del self._readers[reader]
                    else:
                        oldest = min(oldest, index)
                        remaining = min(remaining, lifetime)
                while self._frames and (
                    self.buffered_bytes + size > self.max_bytes or len(self._frames) >= self.max_frames
                ):
                    first = self.cursor - len(self._frames)
                    if first >= oldest:
                        break
                    self.buffered_bytes -= len(self._frames.pop(first))
                if (self.cursor <= self._requested + self.ahead_frames
                        and self.buffered_bytes + size <= self.max_bytes
                        and len(self._frames) < self.max_frames):
                    self._frames[self.cursor] = payload
                    self.buffered_bytes += size
                    self.cursor += 1
                    if not self.first_frame_at:
                        self.first_frame_at = time.time()
                    self._changed.notify_all()
                    return True
                self._changed.wait(remaining)
            return False

    def stop(self) -> None:
        with self._changed:
            self.stop_event.set()
            self._frames.clear()
            self._readers.clear()
            self.buffered_bytes = 0
            self._changed.notify_all()

    def finish(self) -> None:
        """Wake readers after the encoder and its GPU resources have been released."""
        with self._changed:
            self.done_event.set()
            self._changed.notify_all()

    def wait_until_idle(self) -> None:
        # Keep a short title's tail available for the player's next range.
        with self._changed:
            while not self.stop_event.is_set():
                remaining = self._last_read + self.idle_seconds - time.monotonic()
                if remaining <= 0:
                    self.reason = "idle"
                    self.stop_event.set()
                    break
                self._changed.wait(remaining)
