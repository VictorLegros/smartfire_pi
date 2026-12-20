# SPDX-License-Identifier: GPL-3.0-or-later
"""Producers of characterization artifacts. Each function exercises behavior through today's public
interfaces and returns plain JSON-able data. After a refactor, only the imports and call sites in
this file may change; the golden JSON files may not (unless a behavior change is deliberate and
reviewed)."""

from __future__ import annotations

import base64
import hashlib
import itertools
import random
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from smartfire.bringup import stages
from smartfire.bringup.rig import SimRig
from smartfire.bringup.stages.stage7_adjustment import ADJUSTMENTS
from smartfire.cc1101.driver import CC1101, CalibrationError
from smartfire.cc1101.registers import BURST, FIFO, FSCAL1_LOCK_FAILED, READ, Reg
from smartfire.config import Config, RadioConfig, Timing
from smartfire.proflame2.codec import Frame, burst_chips, bytes_to_bits, chips_to_bytes
from smartfire.proflame2.decoder import samples_to_chips, scan_frames
from smartfire.proflame2.remote import RemoteProfile
from smartfire.proflame2.state import FireplaceState
from smartfire.radio.tuning import rx_profile, tx_profile
from smartfire.simulation.cc1101 import SimulatedCC1101
from smartfire.store import load_record, save_record

README_PROFILE = RemoteProfile(0x257A02, 0xD, 0x0, 0x0, 0x7)
SYNTH_PROFILE = RemoteProfile(0xA1B2C3, 0x3, 0x5, 0x9, 0xC)

SETTINGS_CASES = {
    "default": {},
    "freq_315060": {"frequency_hz": 315_060_000},
    "power_minus30": {"tx_power_dbm": -30},
    "power_0": {"tx_power_dbm": 0},
    "oversample_1": {"rx_oversample": 1},
    "oversample_8": {"rx_oversample": 8},
    "bw_58k": {"rx_bandwidth_hz": 58_000},
    "bw_max": {"rx_bandwidth_hz": 812_500},
}


def register_maps() -> dict[str, object]:
    out: dict[str, object] = {}
    for name, kwargs in SETTINGS_CASES.items():
        settings = RadioConfig(**kwargs)
        for kind, builder in (("tx", tx_profile), ("rx", rx_profile)):
            regs, patable = builder(settings)
            out[f"{name}/{kind}"] = {
                "regs": {f"0x{int(r):02X}": f"0x{v:02X}" for r, v in sorted(regs.items())},
                "patable": patable.hex(),
            }
    return out


def _all_states():
    for power, flame, light, fan, front, aux, cpi in itertools.product(
        (False, True), range(7), range(7), range(7), (False, True), (False, True), (False, True)
    ):
        yield FireplaceState(power, flame, light, fan, front, aux, cpi)


def protocol_digests() -> dict[str, object]:
    out: dict[str, object] = {}
    for label, profile in (("readme", README_PROFILE), ("synthetic", SYNTH_PROFILE)):
        frames, air = hashlib.sha256(), hashlib.sha256()
        count = 0
        for state in _all_states():
            frame = Frame.encode(state, profile)
            frames.update(bytes(frame.words()))
            air.update(chips_to_bytes(burst_chips(frame)))
            count += 1
        out[label] = {"states": count, "frames_sha256": frames.hexdigest(), "bursts_sha256": air.hexdigest()}
    return out


def _is_poll(tx: tuple[int, ...]) -> bool:
    """Status-register reads and RX FIFO reads: their count depends on timing, not on behavior."""
    header = tx[0]
    status_read = header & (READ | BURST) == (READ | BURST) and 0x30 <= header & 0x3F <= 0x3D
    fifo_read = header == (FIFO | READ | BURST)
    return status_read or fifo_read


def _normalize(trace) -> list[str]:
    """Keep the original transcript comparable across polling and pre-calibration readback changes."""
    out: list[str] = []
    fifo_write = FIFO | BURST
    pending = bytearray()
    sentinel_written = False
    for entry in trace:
        sentinel_readback = sentinel_written and entry.tx == (Reg.FSCAL1 | READ, 0)
        sentinel_written = entry.tx == (Reg.FSCAL1, FSCAL1_LOCK_FAILED)
        if _is_poll(entry.tx) or sentinel_readback:
            continue
        if entry.tx[0] == fifo_write:
            pending += bytes(entry.tx[1:])
            continue
        if pending:
            out.append(f"fifo:{pending.hex()}")
            pending = bytearray()
        out.append(":".join(f"{b:02x}" for b in entry.tx))
    if pending:
        out.append(f"fifo:{pending.hex()}")
    return out


def _driver(faults=()):
    sim = SimulatedCC1101(faults=set(faults))
    radio = CC1101(sim, timing=Timing(), clock=sim.clock, sleep=sim.clock.sleep, trace_len=100_000)
    return sim, radio


def spi_transcripts() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    settings = RadioConfig()

    sim, radio = _driver()
    radio.reset()
    radio.identity()
    out["reset_identity"] = _normalize(radio.trace)

    sim, radio = _driver()
    radio.configure(*tx_profile(settings))
    radio.calibrate()
    radio.set_gdo(0, 0x2F)
    out["configure_tx_calibrate_gdo"] = _normalize(radio.trace)

    sim, radio = _driver()
    radio.configure(*tx_profile(settings))
    radio.trace.clear()
    radio.transmit(chips_to_bytes(burst_chips(Frame.encode(FireplaceState(light=3), SYNTH_PROFILE))), 2400)
    out["transmit_burst"] = _normalize(radio.trace)

    sim, radio = _driver({"no_lock"})
    radio.configure(*tx_profile(settings))
    radio.trace.clear()
    try:
        radio.transmit(bytes(122), 2400)
    except CalibrationError:
        pass
    out["transmit_refused_no_lock"] = _normalize(radio.trace)

    sim, radio = _driver()
    radio.configure(*rx_profile(settings))
    radio.trace.clear()
    sim.schedule_rx(bytes(range(200)))
    radio.receive(0.2)
    out["receive"] = _normalize(radio.trace)
    return out


def _capture_bytes(seed: int, jitter: bool) -> bytes:
    rng = random.Random(seed)
    chips: list[int] = [0] * 600
    for state in (FireplaceState(light=2), FireplaceState(light=2, fan=3), FireplaceState(power=True, flame=2)):
        chips += burst_chips(Frame.encode(state, SYNTH_PROFILE)) + [0] * 1200
    samples: list[int] = []
    run_value, run_len = chips[0], 0
    for chip in [*chips, 1 - chips[-1]]:
        if chip == run_value:
            run_len += 1
            continue
        length = run_len * 4 + (rng.choice((-1, 0, 1)) if jitter else 0)
        samples += [run_value] * max(1, length)
        run_value, run_len = chip, 1
    return chips_to_bytes(samples)


def decode_cases() -> dict[str, object]:
    out: dict[str, object] = {}
    for name, seed, jitter in (("clean", 1, False), ("jittered", 2, True)):
        data = _capture_bytes(seed, jitter)
        frames, stats = scan_frames(samples_to_chips(bytes_to_bits(data), 4))
        out[name] = {
            "capture_b64": base64.b64encode(data).decode(),
            "oversample": 4,
            "frames": [f.frame.hex() for f in frames],
            "starts": [f.start_chip for f in frames],
            "sync_candidates": stats.sync_candidates,
            "failures": dict(stats.failures),
        }
    return out


REPORT_CASES: list[tuple[str, tuple[str, ...], str]] = [
    ("platform", (), ""),
    ("spi", (), ""),
    ("gdo", (), ""),
    ("configure", (), ""),
    *[
        ("spi", (f,), "")
        for f in ("absent", "miso_open", "miso_low", "mosi_low", "mosi_high", "no_xtal", "noisy_fast", "ce_wrong")
    ],
    *[("gdo", (f,), "") for f in ("gdo0_open", "gdo_swapped", "gdo0_on_gpio23", "no_xtal")],
    ("configure", ("no_lock",), ""),
    ("configure", ("absent",), ""),
    ("listen", (), "few"),
    ("listen", (), "sweep"),
    ("learn", (), ""),
    ("replay", (), "transmit"),
    ("command", (), "light"),
    ("command", (), "flame"),
    ("command", (), "off"),
    ("command", (), "light-up-uncertain"),
    *[("command", (), step) for step in ADJUSTMENTS],
]


def _run(stage: str, faults: tuple[str, ...], mode: str, profile: Path) -> str:
    rig = SimRig(Config(), set(faults))
    if stage in ("replay", "command"):
        stages.stage_learn(rig, seconds=20, profile_path=profile)
        rig.chip.transmitted.clear()
    if mode == "off":
        record = load_record(profile)
        record.last_state = replace(record.last_state, power=True)
        save_record(record, profile)
    if mode == "light-up-uncertain":
        rig.answers["adjust_effect"] = "?"
    step = "light-up" if mode == "light-up-uncertain" else mode
    runner = {
        "platform": lambda: stages.stage_platform(rig),
        "spi": lambda: stages.stage_spi(rig),
        "gdo": lambda: stages.stage_gdo(rig),
        "configure": lambda: stages.stage_configure(rig),
        "listen": lambda: stages.stage_listen(rig, seconds=1 if mode == "few" else 4, sweep=mode == "sweep", dwell_s=1.0),
        "learn": lambda: stages.stage_learn(rig, profile_path=profile),
        "replay": lambda: stages.stage_replay(rig, transmit=True, profile_path=profile),
        "command": lambda: stages.stage_command(rig, transmit=True, step=step, profile_path=profile),
    }[stage]
    with (
        patch("sys.stdin", Mock(isatty=Mock(return_value=True))),
        patch.object(rig, "prompt", wraps=rig.prompt) as prompts,
        patch.object(rig, "announce", wraps=rig.announce) as announcements,
    ):
        report = runner().render()
    baseline = [call.args[1].strip() for call in announcements.call_args_list if call.args[0] == "adjust_baseline"]
    prompt_keys = {"confirm_tx", "adjust_confirm"}
    if stage == "learn":
        prompt_keys.add("press_buttons")
    if mode == "off":
        prompt_keys.add("off_confirm")
    if mode == "light-up-uncertain":
        prompt_keys.add("adjust_effect")
    confirmation = [call.args[1].strip() for call in prompts.call_args_list if call.args[0] in prompt_keys]
    return "\n".join([*baseline, *confirmation, report]).replace(str(profile), "<profile>")


def stage_reports() -> dict[str, str]:
    out: dict[str, str] = {}
    for stage, faults, mode in REPORT_CASES:
        key = "/".join(filter(None, (stage, ",".join(faults), mode)))
        with tempfile.TemporaryDirectory() as tmp:
            out[key] = _run(stage, faults, mode, Path(tmp) / "profile.json")
    return out
