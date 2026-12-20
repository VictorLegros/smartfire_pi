# SPDX-License-Identifier: GPL-3.0-or-later
"""Learn a remote profile (serial + ECC constants) from captured frames, with consistency gates.

One frame determines C/D in closed form, so the gates are about confidence, not ambiguity: every
frame must agree on the serial and the constants, and the capture must span enough distinct commands
that a single corrupted-but-parity-valid frame can't define the profile.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

from .codec import Frame
from .ecc import derive_cd
from .remote import RemoteProfile


class LearningGates(Protocol):
    """Capture confidence thresholds supplied by the caller, independent of application configuration."""

    @property
    def learn_min_frames(self) -> int:
        """Minimum number of agreeing frames."""
        ...

    @property
    def learn_min_distinct_cmd1(self) -> int:
        """Minimum number of distinct first command words."""
        ...

    @property
    def learn_min_distinct_cmd2(self) -> int:
        """Minimum number of distinct second command words."""
        ...


@dataclass
class LearnResult:
    """Learned identity, consistency problems and capture confidence evidence."""

    profile: RemoteProfile | None
    frames_used: int = 0
    distinct_cmd1: int = 0
    distinct_cmd2: int = 0
    problems: list[str] = field(default_factory=list)
    other_serials: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Report whether the required positive confirmation was observed."""
        return self.profile is not None and not self.problems


def learn_profile(frames: Sequence[Frame], gates: LearningGates) -> LearnResult:
    """Infer a remote profile and apply frame diversity and ECC consistency gates."""
    if not frames:
        return LearnResult(None, problems=["no valid frames captured"])
    serials = Counter(frame.serial for frame in frames)
    selected_serial, _count = serials.most_common(1)[0]
    others = {f"{serial:06X}": count for serial, count in serials.items() if serial != selected_serial}
    mine = [frame for frame in frames if frame.serial == selected_serial]
    cd1 = Counter(derive_cd(frame.cmd1, frame.err1) for frame in mine)
    cd2 = Counter(derive_cd(frame.cmd2, frame.err2) for frame in mine)
    result = LearnResult(
        None,
        frames_used=len(mine),
        distinct_cmd1=len({frame.cmd1 for frame in mine}),
        distinct_cmd2=len({frame.cmd2 for frame in mine}),
        other_serials=others,
    )
    if len(cd1) > 1 or len(cd2) > 1:
        result.problems.append(f"inconsistent ECC constants across frames: word1 {dict(cd1)}, word2 {dict(cd2)}")
    if result.frames_used < gates.learn_min_frames:
        result.problems.append(f"only {result.frames_used} frames (need {gates.learn_min_frames})")
    if result.distinct_cmd1 < gates.learn_min_distinct_cmd1:
        result.problems.append(
            f"only {result.distinct_cmd1} distinct cmd1 values (need {gates.learn_min_distinct_cmd1}): "
            "press buttons that change light, power or pilot"
        )
    if result.distinct_cmd2 < gates.learn_min_distinct_cmd2:
        result.problems.append(
            f"only {result.distinct_cmd2} distinct cmd2 values (need {gates.learn_min_distinct_cmd2}): "
            "press buttons that change flame, fan, front or aux"
        )
    if not result.problems:
        (c1, d1), (c2, d2) = cd1.most_common(1)[0][0], cd2.most_common(1)[0][0]
        result.profile = RemoteProfile(selected_serial, c1, d1, c2, d2)
    return result
