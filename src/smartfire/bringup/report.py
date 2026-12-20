# SPDX-License-Identifier: GPL-3.0-or-later
"""Structured diagnostic results: PASS/WARN/FAIL/SKIP/INFO with evidence, likely cause, next step.

A stage PASSES only when every one of its required (confirming) checks passed: a stage that was
declined or cut short is NOT RUN, never PASS ("diagnose on observed state, never on the absence of
an error").
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path

_STAGE_NUMBERS = {"platform": 0, "spi": 1, "gdo": 2, "configure": 3, "listen": 4, "learn": 5, "replay": 6, "command": 7}


def display_stage(stage: str) -> str:
    """Format a canonical stage ID for the operator."""
    number = _STAGE_NUMBERS.get(stage)
    return stage if number is None else f"Stage {number} · {stage}"


class Level(StrEnum):
    """Observation severity in a stage report."""

    PASS = "PASS"
    WARN = "WARN"
    FAIL = "FAIL"
    SKIP = "SKIP"
    INFO = "INFO"


class Verdict(StrEnum):
    """Overall stage disposition, including missing confirmation."""

    PASS = "PASS"
    FAIL = "FAIL"
    NOT_RUN = "NOT RUN"


@dataclass
class Check:
    """One observation with its interpretation."""

    name: str
    level: Level
    message: str
    evidence: dict[str, object] = field(default_factory=dict)
    cause: str = ""
    next_step: str = ""


@dataclass
class StageResult:
    """All checks of one stage; ``required`` names the checks that confirm the stage."""

    stage: str
    title: str
    confirmation: str = ""  # what PASS positively establishes
    required: frozenset[str] = frozenset()
    checks: list[Check] = field(default_factory=list)

    def add(
        self,
        name: str,
        level: Level,
        message: str,
        *,
        cause: str = "",
        next_step: str = "",
        evidence: Mapping[str, object] | None = None,
    ) -> Check:
        """Append one diagnosed observation and return the stored check."""
        check = Check(name, level, message, dict(evidence or {}), cause, next_step)
        self.checks.append(check)
        return check

    @property
    def missing(self) -> frozenset[str]:
        """Required checks that did not PASS."""
        passed = {check.name for check in self.checks if check.level is Level.PASS}
        return self.required - passed

    @property
    def verdict(self) -> Verdict:
        """Require every confirming check to pass and propagate any failure."""
        if any(check.level is Level.FAIL for check in self.checks):
            return Verdict.FAIL
        return Verdict.NOT_RUN if self.missing else Verdict.PASS

    @property
    def ok(self) -> bool:
        """Report whether the required positive confirmation was observed."""
        return self.verdict is Verdict.PASS

    def failed(self, name: str) -> bool:
        """True if a check called ``name`` FAILed."""
        return any(check.name == name and check.level is Level.FAIL for check in self.checks)

    def render(self) -> str:
        """Human-readable report, one line per check, then the verdict."""
        stage = display_stage(self.stage)
        lines = [f"== {stage}: {self.title} =="]
        for check in self.checks:
            lines.append(f"{check.level.value:<5} {check.message}")
            if check.cause:
                lines.append(f"      likely cause: {check.cause}")
            if check.next_step:
                lines.append(f"      next: {check.next_step}")
        tail = {
            Verdict.PASS: f": {self.confirmation}" if self.confirmation else "",
            Verdict.NOT_RUN: f" (not confirmed: {', '.join(sorted(self.missing))})",
            Verdict.FAIL: "",
        }[self.verdict]
        lines.append(f"{stage} RESULT: {self.verdict.value}{tail}")
        return "\n".join(lines)


def save_run(result: StageResult, run_dir: Path | None = None) -> Path:
    """Write the result as JSON under ``run_dir`` (default ~/smartfire-runs), private to the user."""
    run_dir = run_dir or Path.home() / "smartfire-runs"
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = run_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{result.stage.lower()}.json"
    payload = {
        "stage": result.stage,
        "title": result.title,
        "verdict": result.verdict.value,
        "time": time.time(),
        "checks": [asdict(check) | {"level": check.level.value} for check in result.checks],
    }
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh, indent=2, default=str)
    return path
