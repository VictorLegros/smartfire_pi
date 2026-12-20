# SPDX-License-Identifier: GPL-3.0-or-later
"""Fireplace-oriented Proflame 2 operations over the CC1101 byte driver.

This adapter is the only application layer that builds bursts or chooses chip profiles.
It preserves readback, calibration and transmit policy checks for every send.
"""

from __future__ import annotations

import statistics
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from itertools import pairwise

from ..cc1101.driver import CC1101, TxReport
from ..cc1101.driver import RxReport as RxReport
from ..cc1101.registers import BITS_PER_BYTE
from ..config import Config, RadioConfig
from ..proflame2.codec import Frame as Frame
from ..proflame2.codec import burst_chips, bytes_to_bits, chips_to_bytes
from ..proflame2.decoder import (
    DecodedFrame,
    ScanStats,
    chip_sample_positions,
    group_bursts,
    samples_to_chips,
    scan_frames,
)
from ..proflame2.layout import (
    CHIP_RATE_BPS,
    CHIPS_PER_FRAME,
    DEFAULT_COPIES,
    DEFAULT_GAP_CHIPS,
    MAX_BURST_BYTES,
    MAX_COPIES,
    MAX_GAP_CHIPS,
)
from ..proflame2.policy import encode_for_transmit
from ..proflame2.remote import RemoteProfile
from ..proflame2.state import Features, FireplaceState
from .errors import RadioError, diagnose_chip_errors
from .tuning import rx_profile, tx_profile


class ProfileReadbackError(RadioError):
    """A profile did not read back identically."""


MIN_TX_COPIES = 3
MIN_TX_GAP_CHIPS = 8
MAX_TX_GAP_CHIPS = 40


@dataclass(frozen=True)
class TxTiming:
    """The effective timing for one bounded TX burst."""

    copies: int
    gap_chips: int
    note: str = ""


def tx_burst_timing(copies: int | None, gap_chips: int | None) -> TxTiming:
    """Resolve learned timing within the copy, gap and packet limits."""
    if copies is None or gap_chips is None:
        reason = "learned burst timing is missing"
    elif not (MIN_TX_COPIES <= copies <= MAX_COPIES and MIN_TX_GAP_CHIPS <= gap_chips <= MAX_TX_GAP_CHIPS):
        reason = f"learned burst timing is out of range ({copies} copies, {gap_chips}-chip gaps)"
    elif max(copies, DEFAULT_COPIES) * (CHIPS_PER_FRAME + gap_chips) > MAX_BURST_BYTES * BITS_PER_BYTE:
        reason = f"learned burst timing exceeds {MAX_BURST_BYTES} bytes"
    else:
        return TxTiming(max(copies, DEFAULT_COPIES), gap_chips)
    return TxTiming(DEFAULT_COPIES, DEFAULT_GAP_CHIPS, reason)


def peak_rssi(report: RxReport, default: float) -> float:
    """Find the peak received signal, or use the configured empty-capture value."""
    return max((dbm for _, dbm in report.rssi), default=default)


def rssi_transmissions(report: RxReport, rise_db: float, gap_s: float) -> list[tuple[float, float]]:
    """Return the first and last hot sample times of each above-floor RSSI group."""
    if not report.rssi:
        return []
    threshold = statistics.median(dbm for _, dbm in report.rssi) + rise_db
    windows: list[tuple[float, float]] = []
    for timestamp, dbm in report.rssi:
        if dbm < threshold:
            continue
        if not windows or timestamp - windows[-1][1] > gap_s:
            windows.append((timestamp, timestamp))
        else:
            windows[-1] = (windows[-1][0], timestamp)
    return windows


def rssi_transmission_count(report: RxReport, rise_db: float, gap_s: float) -> int:
    """Count above-floor RSSI groups independently of decoding."""
    return len(rssi_transmissions(report, rise_db, gap_s))


def _scan_capture(
    report: RxReport, oversample: int, total: ScanStats
) -> Iterator[tuple[list[int], list[DecodedFrame]]]:
    for segment in report.segments():
        samples = bytes_to_bits(segment)
        frames, stats = scan_frames(samples_to_chips(samples, oversample))
        total.sync_candidates += stats.sync_candidates
        total.frames += stats.frames
        total.failures.update(stats.failures)
        yield samples, frames


def decode_capture(report: RxReport, oversample: int) -> tuple[list[list[DecodedFrame]], ScanStats]:
    """Decode overflow-free segments and combine their scan statistics."""
    total = ScanStats()
    bursts = [burst for _, frames in _scan_capture(report, oversample, total) for burst in group_bursts(frames)]
    return bursts, total


@dataclass(frozen=True)
class SampleFrame:
    """A decoded frame positioned in the captured RX samples."""

    frame: Frame
    start_sample: int


def decode_sample_bursts(report: RxReport, oversample: int) -> tuple[list[list[SampleFrame]], ScanStats]:
    """Group decoded frames by sample spacing within each overflow-free segment."""
    total = ScanStats()
    bursts: list[list[SampleFrame]] = []
    sample_offset = 0
    max_spacing = (CHIPS_PER_FRAME + MAX_GAP_CHIPS) * oversample
    for samples, frames in _scan_capture(report, oversample, total):
        positions = chip_sample_positions(samples, oversample, [frame.start_chip for frame in frames])
        burst: list[SampleFrame] = []
        for decoded, position in zip(frames, positions, strict=True):
            start = sample_offset + position
            if not burst or start - burst[-1].start_sample > max_spacing:
                burst = []
                bursts.append(burst)
            burst.append(SampleFrame(decoded.frame, start))
        sample_offset += len(samples)
    return bursts, total


@dataclass(frozen=True)
class BurstTiming:
    """Measured copy spacing and inferred native copy count for a learned remote."""

    observed_copies: list[int]
    inferred_copies: int
    rssi_copies: int | None = None
    spacing_chips: float | None = None
    spread_chips: float | None = None
    gap_chips: int | None = None
    rssi_estimate_rejected: bool = False


def measure_burst_timing(
    bursts: list[list[SampleFrame]], oversample: int, report: RxReport, transmissions: list[tuple[float, float]]
) -> BurstTiming:
    """Measure timing from bursts filtered to the learned serial by the caller."""
    observed = [len(burst) for burst in bursts]
    spacings = [
        right.start_sample - left.start_sample
        for burst in bursts
        for left, right in pairwise(burst)
        if left.frame == right.frame
        and right.start_sample - left.start_sample <= (CHIPS_PER_FRAME + MAX_GAP_CHIPS) * oversample
    ]
    most_observed = max(observed, default=0)
    fallback = max(DEFAULT_COPIES, most_observed)
    if not spacings:
        return BurstTiming(observed, fallback)

    spacing = statistics.median(spacings) / oversample
    spacing_s = spacing / CHIP_RATE_BPS
    estimates, leading_floor = _rssi_copy_estimates(bursts, oversample, report, transmissions, spacing_s)
    rssi_copies = round(statistics.median(estimates)) if estimates else None
    rejected = rssi_copies is not None and rssi_copies > most_observed + 1
    inferred = fallback if rssi_copies is None or rejected else max(most_observed, leading_floor, rssi_copies)
    return BurstTiming(
        observed_copies=observed,
        inferred_copies=inferred,
        rssi_copies=rssi_copies,
        spacing_chips=spacing,
        spread_chips=(max(spacings) - min(spacings)) / oversample,
        gap_chips=round(spacing) - CHIPS_PER_FRAME,
        rssi_estimate_rejected=rejected,
    )


def _rssi_copy_estimates(
    bursts: list[list[SampleFrame]],
    oversample: int,
    report: RxReport,
    transmissions: list[tuple[float, float]],
    spacing_s: float,
) -> tuple[list[int], int]:
    """Match complete RSSI windows to decoded frames on the continuous RX timebase."""
    if not report.rssi or (report.overflows and not report.gap_offsets):
        return [], 0
    complete = [
        (start, end)
        for start, end in transmissions
        if report.rssi[0][0] < start < end < report.rssi[-1][0] and end - start > spacing_s / 2
    ]
    # Overflow gaps discard an unknown duration. Only the prefix aligns to the RSSI clock.
    continuous_bytes = report.gap_offsets[0] if report.gap_offsets else len(report.data)
    starts = [start for start, _ in complete]
    sample_rate = CHIP_RATE_BPS * oversample
    matched: set[int] = set()
    leading_floor = 0
    for burst in bursts:
        if burst[-1].start_sample >= continuous_bytes * BITS_PER_BYTE:
            continue
        first = burst[0].start_sample / sample_rate
        last = burst[-1].start_sample / sample_rate
        for frame in burst:
            timestamp = frame.start_sample / sample_rate
            index = bisect_right(starts, timestamp) - 1
            if index < 0:
                continue
            start, end = complete[index]
            if timestamp > end:
                continue
            matched.add(index)
            if first - start >= spacing_s / 2 and 0 <= end - last <= 1.5 * spacing_s:
                leading_floor = max(leading_floor, len(burst) + 1)
    return [round((complete[index][1] - starts[index]) / spacing_s) for index in matched], leading_floor


def decode_window(samples: list[int], oversample: int) -> list[list[DecodedFrame]]:
    """Decode a passive monitor window into bursts."""
    return group_bursts(scan_frames(samples_to_chips(samples, oversample))[0])


class ProflameRadio:
    """A configured fireplace radio; send takes a state and listen returns a capture."""

    def __init__(
        self,
        driver_factory: Callable[[], CC1101],
        config: Config,
        *,
        profile: RemoteProfile | None = None,
        features: Features | None = None,
        copies: int | None = DEFAULT_COPIES,
        gap_chips: int | None = DEFAULT_GAP_CHIPS,
    ) -> None:
        self._driver_factory = driver_factory
        self._chip: CC1101 | None = None
        self.config = config
        self.profile = profile
        self.features = features or Features()
        self.copies = copies
        self.gap_chips = gap_chips

    @property
    def _driver(self) -> CC1101:
        if self._chip is None:
            self._chip = self._driver_factory()
        return self._chip

    def send(
        self,
        state: FireplaceState,
        *,
        allow_on_with_flame_zero: bool = False,
        before_key: Callable[[float], None] | None = None,
        before_strobe: Callable[[], None] | None = None,
    ) -> TxReport:
        """Validate and send one bounded burst with verified profile readback and calibration."""
        if self.profile is None:
            raise ValueError("a learned remote profile is required to send")
        frame = encode_for_transmit(
            state, self.profile, self.features, allow_on_with_flame_zero=allow_on_with_flame_zero
        )
        timing = tx_burst_timing(self.copies, self.gap_chips)
        payload = chips_to_bytes(burst_chips(frame, timing.copies, timing.gap_chips))
        profile = tx_profile(self.config.radio)
        with diagnose_chip_errors():
            self._driver.reset()
            if self._driver.configure(*profile):
                raise ProfileReadbackError("TX profile readback differs; not transmitting")
            return self._driver.transmit(payload, CHIP_RATE_BPS, before_key=before_key, before_strobe=before_strobe)

    def prepare_receive(self) -> None:
        """Reset and configure before an operator starts a capture."""
        profile = rx_profile(self.config.radio)
        with diagnose_chip_errors():
            self._driver.reset()
            if self._driver.configure(*profile):
                raise ProfileReadbackError(
                    "RX profile readback differs; not listening", hint="rerun the ladder (spi, gdo, configure)"
                )

    def listen(
        self,
        seconds: float,
        *,
        settings: RadioConfig | None = None,
        stop_on_rssi: Callable[[float, float], bool] | None = None,
    ) -> RxReport:
        """Configure a receive profile and listen for the requested interval."""
        profile = rx_profile(settings or self.config.radio)
        with diagnose_chip_errors():
            if self._driver.configure(*profile):
                raise ProfileReadbackError(
                    "RX profile readback differs; not listening", hint="rerun the ladder (spi, gdo, configure)"
                )
        return self.capture(seconds, stop_on_rssi=stop_on_rssi)

    def listen_for_transmission(
        self,
        wait_s: float,
        *,
        settings: RadioConfig,
        floor_dbm: float,
        checkpoint: Callable[[], None] | None = None,
    ) -> RxReport:
        """Wait for one RSSI event, then receive through the end of the burst."""
        threshold = floor_dbm + self.config.thresholds.rise_pass_db
        gap = self.config.timing.rssi_event_gap_s
        tail = MAX_BURST_BYTES * BITS_PER_BYTE / CHIP_RATE_BPS + gap
        first: float | None = None
        last = 0.0

        def stop(elapsed: float, dbm: float) -> bool:
            nonlocal first, last
            if checkpoint is not None:
                checkpoint()
            if first is None:
                if elapsed >= wait_s:
                    return True
                if dbm >= threshold:
                    first = last = elapsed
                return False
            if dbm >= threshold:
                last = elapsed
            return elapsed - last > gap or elapsed - first >= tail

        return self.listen(wait_s + tail, settings=settings, stop_on_rssi=stop)

    def capture(
        self,
        seconds: float,
        *,
        on_data: Callable[[bytes], None] | None = None,
        on_gap: Callable[[], None] | None = None,
        rssi_every_s: float | None = None,
        stop_on_rssi: Callable[[float, float], bool] | None = None,
    ) -> RxReport:
        """Capture using the prepared profile, preserving overflow boundaries."""
        with diagnose_chip_errors():
            report = self._driver.receive(
                seconds, on_data=on_data, on_gap=on_gap, rssi_every_s=rssi_every_s, stop_on_rssi=stop_on_rssi
            )
        if not report.stopped_cleanly:
            raise RadioError(
                "radio IDLE could not be confirmed after listening", hint="rerun the ladder (spi, gdo, configure)"
            )
        return report

    def start_session(self) -> None:
        """Reset the chip before a multi-frequency receive session."""
        with diagnose_chip_errors():
            self._driver.reset()

    def stop(self) -> None:
        """Confirm IDLE after a receive session."""
        with diagnose_chip_errors():
            self._driver.idle()

    def at_frequency(self, frequency_hz: int, bandwidth_hz: int) -> RadioConfig:
        """Create bounded receive settings for one sweep observation."""
        return replace(self.config.radio, frequency_hz=frequency_hz, rx_bandwidth_hz=bandwidth_hz)


def samples_from_bytes(data: bytes) -> list[int]:
    """Expand captured envelope bytes for a passive monitor window."""
    return bytes_to_bits(data)
