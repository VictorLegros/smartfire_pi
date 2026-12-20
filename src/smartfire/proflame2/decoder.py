# SPDX-License-Identifier: GPL-3.0-or-later
"""Decode received samples into Proflame 2 frames, with per-word verdicts and scan statistics.

Raw RX data is the OOK envelope sampled at ``oversample`` x the chip rate. Runs of equal samples are
converted to chip counts by rounding, then frames are located by their opening chips ``1110``
(sync 11 + start guard 10) and checked word by word. Statistics on near-misses support the learn stage
decision tree ("signal present but no valid frames").
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from .codec import Frame, decode_at
from .layout import CHIPS_PER_FRAME, FRAME_OPENING, MAX_GAP_CHIPS


def runs(bits: Sequence[int]) -> list[tuple[int, int]]:
    """Run-length encode: [(value, length), ...]."""
    out: list[tuple[int, int]] = []
    for bit in bits:
        if out and out[-1][0] == bit:
            out[-1] = (bit, out[-1][1] + 1)
        else:
            out.append((bit, 1))
    return out


def samples_to_chips(samples: Sequence[int], oversample: int) -> list[int]:
    """Convert oversampled envelope bits to chips: a run of L samples becomes floor(L/N + 1/2) chips (>= 1).

    Half-up rounding gives symmetric thresholds (Python's round() is banker's rounding: 1.5 -> 2 but 2.5 -> 2).
    """
    if oversample == 1:
        return list(samples)
    chips: list[int] = []
    for value, length in runs(samples):
        chips.extend([value] * _run_chip_count(length, oversample))
    return chips


def _run_chip_count(length: int, oversample: int) -> int:
    return max(1, int(length / oversample + 0.5))


def chip_sample_positions(samples: Sequence[int], oversample: int, chips: Sequence[int]) -> list[int]:
    """Map sorted chip indices back to samples using the decoder's run conversion."""
    if oversample == 1 or not chips:
        return list(chips)
    positions: list[int] = []
    sample_start = chip_start = 0
    for _, length in runs(samples):
        count = _run_chip_count(length, oversample)
        while chips[len(positions)] < chip_start + count:
            # The first chip starts at the measured edge. Subdivide longer runs for interior chips.
            offset = chips[len(positions)] - chip_start
            positions.append(sample_start + offset * length // count)
            if len(positions) == len(chips):
                return positions
        chip_start += count
        sample_start += length
    raise ValueError("chip index is outside the sample stream")


@dataclass(frozen=True)
class DecodedFrame:
    """One structurally valid frame and its position in a chip stream."""

    frame: Frame
    start_chip: int
    truncated_end: bool  # final (low) chip of the frame was missing; harmless


@dataclass
class ScanStats:
    """Frame scan counts and first structural rejection reasons."""

    sync_candidates: int = 0
    frames: int = 0
    failures: Counter[str] = field(default_factory=Counter)

    def summary(self) -> str:
        """Summarize valid frames, candidates and structural rejection counts."""
        fails = ", ".join(f"{reason}={count}" for reason, count in self.failures.most_common()) or "none"
        return f"{self.sync_candidates} sync candidates, {self.frames} valid frames; rejections: {fails}"


def scan_frames(chips: Sequence[int]) -> tuple[list[DecodedFrame], ScanStats]:
    """All structurally valid frames (sync, guards, Manchester, padding, parity), plus scan statistics."""
    stats = ScanStats()
    found: list[DecodedFrame] = []
    i, chip_count = 0, len(chips)
    while i + CHIPS_PER_FRAME - 1 <= chip_count:
        if tuple(chips[i : i + len(FRAME_OPENING)]) == FRAME_OPENING:
            stats.sync_candidates += 1
            frame, reason, truncated = decode_at(chips, i)
            if frame is not None:
                stats.frames += 1
                found.append(DecodedFrame(frame, i, truncated))
                i += CHIPS_PER_FRAME
                continue
            stats.failures[reason] += 1
        i += 1
    return found, stats


def find_frames(chips: Sequence[int]) -> list[DecodedFrame]:
    """All structurally valid frames in a chip stream."""
    return scan_frames(chips)[0]


def group_bursts(frames: Sequence[DecodedFrame], max_gap_chips: int = MAX_GAP_CHIPS) -> list[list[DecodedFrame]]:
    """Group consecutive frames whose spacing fits within one burst."""
    bursts: list[list[DecodedFrame]] = []
    for df in frames:
        if bursts and df.start_chip - bursts[-1][-1].start_chip <= CHIPS_PER_FRAME + max_gap_chips:
            bursts[-1].append(df)
        else:
            bursts.append([df])
    return bursts
