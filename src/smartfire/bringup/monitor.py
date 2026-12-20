# SPDX-License-Identifier: GPL-3.0-or-later
"""Passive burst logger (receive only) for the coexistence checks (spec section 7A, C1/C3).

Logs time, copy count, window peak RSSI, merged repeat count, decoded state, and profile match.
Remote identities are never written to the log (secrets); only a match flag.
"""

from __future__ import annotations

import itertools
import json
import os
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Timing
from ..proflame2.layout import CHIP_RATE_BPS, CHIPS_PER_FRAME, MAX_GAP_CHIPS
from ..proflame2.remote import RemoteProfile
from ..radio.proflame_radio import Frame, ProflameRadio, RxReport, decode_sample_bursts

SUMMARY_MAX_INTERVALS = 40
SAMPLES_PER_BYTE = 8


@dataclass
class BurstEvent:
    """One burst heard: wall-clock time, copies, the frame, and whether it's our remote."""

    t: float
    copies: int
    frame: Frame
    matches_profile: bool | None
    peak_rssi_dbm: float | None = None
    merged: int = 0

    def to_json(self) -> dict[str, Any]:
        """Serialize the report without exposing the learned remote identity."""
        try:
            state = self.frame.state().describe()
        except ValueError:
            state = f"undecodable cmd1=0x{self.frame.cmd1:02X} cmd2=0x{self.frame.cmd2:02X}"
        return {
            "t": round(self.t, 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.t)),
            "copies": self.copies,
            "state": state,
            "matches_profile": self.matches_profile,
            "peak_rssi_dbm": self.peak_rssi_dbm,
            "merged": self.merged,
        }


@dataclass
class BurstMonitor:
    """Feed raw RX bytes; reports each burst once (windowed decode with overlap and de-duplication)."""

    oversample: int
    profile: RemoteProfile | None = None
    on_burst: Callable[[BurstEvent], None] | None = None
    now: Callable[[], float] = time.time
    events: list[BurstEvent] = field(default_factory=list)
    timing: Timing = field(default_factory=Timing)
    _data: bytearray = field(default_factory=bytearray, init=False, repr=False)
    _sample_offset: int = field(default=0, init=False, repr=False)
    _recent: dict[Frame, tuple[BurstEvent, int]] = field(default_factory=dict, init=False, repr=False)
    _rssi: deque[tuple[float, float]] = field(default_factory=deque, init=False, repr=False)
    _next_log: int = field(default=0, init=False, repr=False)

    def reset(self) -> None:
        """Drop buffered samples (call after an RX overflow gap: never decode across it)."""
        self._decode()
        # An identical frame after the gap is no longer a continuation of the same decoded burst.
        self._sample_offset += len(self._data) * SAMPLES_PER_BYTE + (
            (CHIPS_PER_FRAME + MAX_GAP_CHIPS) * self.oversample
        )
        self._data.clear()
        self._rssi.clear()

    def observe_rssi(self, timestamp: float, dbm: float) -> bool:
        """Keep RSSI for the sliding decode window and continue receiving."""
        self._rssi.append((timestamp, dbm))
        return False

    def feed(self, data: bytes) -> None:
        """Accumulate received data and decode complete windows."""
        self._data.extend(data)
        rate = CHIP_RATE_BPS * self.oversample
        if len(self._data) * SAMPLES_PER_BYTE < self.timing.monitor_window_s * rate:
            return
        self._decode()
        keep = int(self.timing.monitor_keep_s * rate / SAMPLES_PER_BYTE)
        discard = len(self._data) - keep
        self._sample_offset += discard * SAMPLES_PER_BYTE
        del self._data[:discard]
        self._trim_rssi(self.timing.monitor_keep_s)

    def finish(self) -> None:
        """Decode the final partial window and log any groups still pending."""
        self._decode()
        self._flush(float("inf"))

    def _trim_rssi(self, seconds: float) -> None:
        if self._rssi:
            cutoff = self._rssi[-1][0] - seconds
            while self._rssi and self._rssi[0][0] < cutoff:
                self._rssi.popleft()

    def _decode(self) -> None:
        timestamp = self.now()
        cutoff = timestamp - self.timing.monitor_dedup_s
        max_spacing = (CHIPS_PER_FRAME + MAX_GAP_CHIPS) * self.oversample
        self._recent = {
            frame: (event, last)
            for frame, (event, last) in self._recent.items()
            if event.t > cutoff or last + max_spacing >= self._sample_offset
        }
        span = len(self._data) * SAMPLES_PER_BYTE / (CHIP_RATE_BPS * self.oversample)
        self._trim_rssi(span)
        peak = max((dbm for _, dbm in self._rssi), default=None)
        bursts, _ = decode_sample_bursts(RxReport(data=self._data), self.oversample)
        for burst in bursts:
            frame = burst[0].frame
            first = self._sample_offset + burst[0].start_sample
            end = self._sample_offset + burst[-1].start_sample
            previous = self._recent.get(frame)
            if previous is not None and first <= previous[1] + max_spacing:
                # The same physical burst reappeared in an overlapping window.
                event, last = previous
                if event.t > cutoff and event.merged == 0:
                    event.copies += sum(self._sample_offset + copy.start_sample > last for copy in burst)
                end = max(last, end)
            elif previous is not None and previous[0].t > cutoff:
                event = previous[0]
                event.merged += 1
                if peak is not None and (event.peak_rssi_dbm is None or peak > event.peak_rssi_dbm):
                    event.peak_rssi_dbm = peak
            else:
                match = None if self.profile is None else frame.ecc_matches(self.profile)
                event = BurstEvent(timestamp, len(burst), frame, match, peak)
                self.events.append(event)
            self._recent[frame] = (event, end)
        self._flush(cutoff)

    def _flush(self, through: float) -> None:
        # Write a single JSONL entry once later repeats can no longer change its count.
        while self._next_log < len(self.events) and self.events[self._next_log].t <= through:
            if self.on_burst is not None:
                self.on_burst(self.events[self._next_log])
            self._next_log += 1


def summarize(events: list[BurstEvent]) -> str:
    """Counts and inter-burst intervals (periodic re-broadcasts show up as regular intervals)."""
    if not events:
        return "no bursts heard"
    parts = [f"{len(events)} bursts"]
    gaps = [round(following.t - previous.t, 1) for previous, following in itertools.pairwise(events)]
    if gaps:
        more = " ..." if len(gaps) > SUMMARY_MAX_INTERVALS else ""
        parts.append(f"intervals between bursts (s): {gaps[:SUMMARY_MAX_INTERVALS]}{more}")
    unmatched = sum(1 for event in events if event.matches_profile is False)
    if unmatched:
        parts.append(f"{unmatched} bursts from other remotes")
    return "; ".join(parts)


def run_monitor(
    radio: ProflameRadio, minutes: float, log_path: Path, profile: RemoteProfile | None
) -> list[BurstEvent]:
    """Receive for ``minutes`` (Ctrl-C stops early), printing and logging each burst."""
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log:

        def on_burst(event: BurstEvent) -> None:
            line = event.to_json()
            print(
                f"{line['iso']}  copies={line['copies']}  merged={line['merged']}  "
                f"peak_rssi_dbm={line['peak_rssi_dbm']}  match={line['matches_profile']}  {line['state']}",
                flush=True,
            )
            log.write(json.dumps(line) + "\n")
            log.flush()

        monitor = BurstMonitor(radio.config.radio.rx_oversample, profile, on_burst, timing=radio.config.timing)
        radio.prepare_receive()
        try:
            radio.capture(
                minutes * 60,
                on_data=monitor.feed,
                on_gap=monitor.reset,
                rssi_every_s=radio.config.timing.monitor_rssi_every_s,
                stop_on_rssi=monitor.observe_rssi,
            )
        except KeyboardInterrupt:
            print("\nstopped")
        finally:
            monitor.finish()
    return monitor.events
