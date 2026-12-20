# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 0 · platform: self-contained operator diagnostic stage."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from enum import IntFlag
from pathlib import Path

from ..report import Level, StageResult
from ..rig import Rig


class Throttled(IntFlag):
    """Power and thermal flags reported by Raspberry Pi's get_throttled."""

    UNDERVOLTAGE = 1 << 0
    UNDERVOLTAGE_OCCURRED = 1 << 16
    FREQUENCY_CAPPED_OCCURRED = 1 << 17
    THROTTLED_OCCURRED = 1 << 18
    SOFT_TEMPERATURE_LIMIT_OCCURRED = 1 << 19
    OCCURRED = UNDERVOLTAGE_OCCURRED | FREQUENCY_CAPPED_OCCURRED | THROTTLED_OCCURRED | SOFT_TEMPERATURE_LIMIT_OCCURRED


def stage_platform(rig: Rig) -> StageResult:
    """Platform readiness: Python, SPI device nodes and access, Python modules, GPIO chip, power."""
    if rig.is_sim:
        result = StageResult("platform", "Platform (simulation)", confirmation="not applicable in simulation")
        result.add("platform", Level.INFO, "simulation: Linux platform checks not applicable")
        return result
    result = StageResult(
        "platform",
        "Platform",
        confirmation="OS, Python, SPI and GPIO access, and power are ready",
        required=frozenset({"python", "spidev0", "spidev"}),
    )
    _check_python_and_os(result)
    _check_spidev_nodes(result, rig.cfg.wiring.bus)
    _check_modules(result)
    _check_gpiochip(result, rig.cfg.wiring.gpiochip)
    _check_power(result, rig.cfg.timing.power_check_timeout_s)
    return result


def _check_python_and_os(result: StageResult) -> None:
    # Importing this package already requires Python >= 3.11 (StrEnum); report the exact version.
    result.add("python", Level.PASS, f"Python {platform.python_version()}")
    try:
        release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
        result.add("os", Level.INFO, f"{release.get('PRETTY_NAME', '?').strip(chr(34))} on {platform.machine()}")
    except OSError:
        result.add("os", Level.WARN, "cannot read /etc/os-release (not Linux?)")


def _check_spidev_nodes(result: StageResult, bus: int) -> None:
    for cs in (0, 1):
        dev = f"/dev/spidev{bus}.{cs}"
        if not Path(dev).exists():
            result.add(
                f"spidev{cs}",
                Level.FAIL,
                f"{dev} missing",
                cause="SPI not enabled",
                next_step="dtparam=spi=on in /boot/firmware/config.txt (or raspi-config nonint do_spi 0), reboot",
            )
        elif not os.access(dev, os.R_OK | os.W_OK):
            result.add(
                f"spidev{cs}",
                Level.FAIL,
                f"{dev} not accessible",
                cause="user not in the 'spi' group",
                next_step="sudo usermod -aG spi $USER, then log in again",
            )
        else:
            result.add(f"spidev{cs}", Level.PASS, f"{dev} present and accessible")


def _check_modules(result: StageResult) -> None:
    for module, package, required in (("spidev", "python3-spidev", True), ("gpiod", "python3-libgpiod", False)):
        try:
            mod = __import__(module)
        except ImportError:
            result.add(
                module,
                Level.FAIL if required else Level.WARN,
                f"python module {module} missing",
                next_step=f"sudo apt install {package}" + ("" if required else " (needed for the gdo stage)"),
            )
            continue
        api = ""
        if module == "gpiod":
            api = " (libgpiod v2 API)" if hasattr(mod, "request_lines") else " (libgpiod v1 API)"
        result.add(module, Level.PASS, f"python module {module} available{api}")


def _check_gpiochip(result: StageResult, chip: str) -> None:
    if Path(chip).exists() and os.access(chip, os.R_OK | os.W_OK):
        result.add("gpiochip", Level.PASS, f"{chip} present and accessible")
    else:
        result.add("gpiochip", Level.WARN, f"{chip} missing or not accessible", next_step="sudo usermod -aG gpio $USER")


def _check_power(result: StageResult, timeout_s: float) -> None:
    vcgencmd = shutil.which("vcgencmd")
    if not vcgencmd:
        result.add("power", Level.SKIP, "vcgencmd not found; power check skipped")
        return
    try:
        out = subprocess.run(
            [vcgencmd, "get_throttled"], capture_output=True, text=True, check=False, timeout=timeout_s
        ).stdout
    except subprocess.TimeoutExpired:
        result.add(
            "power",
            Level.FAIL,
            f"vcgencmd get_throttled timed out after {timeout_s:g} s",
            next_step="check system load and retry vcgencmd get_throttled before rerunning the platform stage",
        )
        return
    try:
        flags = Throttled(int(out.strip().split("=")[1], 16))
    except (IndexError, ValueError):
        result.add("power", Level.WARN, f"unexpected vcgencmd output {out!r}")
        return
    if flags & Throttled.UNDERVOLTAGE:
        result.add(
            "power",
            Level.FAIL,
            f"under-voltage NOW (throttled=0x{flags:X})",
            cause="weak PSU or cable",
            next_step="use the official 5.1 V 2.5 A supply and a short cable",
        )
    elif flags & Throttled.OCCURRED:
        result.add(
            "power",
            Level.WARN,
            f"under-voltage/throttling occurred since boot (0x{flags:X})",
            next_step="check PSU and cable; recheck under load",
        )
    else:
        result.add("power", Level.PASS, "no under-voltage or throttling (throttled=0x0)")
