# SPDX-License-Identifier: GPL-3.0-or-later
"""Local command line (admin, on the Pi): bring-up diagnostics, learning, passive monitoring.

    smartfire ladder                   # stages 0-3 in order, stopping at the first failure
    smartfire diag listen --sweep      # one stage
    smartfire diag learn               # learn the remote (saves the profile, mode 0600)
    smartfire diag replay --transmit   # first transmission (operator-run)
    smartfire monitor --minutes 60     # passive burst log for the coexistence checks
    smartfire diag spi --sim miso_open # rehearse a stage against the simulator with a fault

Exit codes: 0 PASS, 1 FAIL, 2 usage or environment error, 3 NOT RUN (declined/unconfirmed).
Ctrl-C exits 130 outside the guarded command stage. During it, the stage verdict determines the exit code.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from .. import __version__
from ..bus.spi import TransportError
from ..cc1101.registers import ABSOLUTE_MAX_TX_POWER_DBM, PA_TABLE_315, RX_OVERSAMPLE_CHOICES
from ..config import GDO_CANDIDATE_LINES, MAX_SPI_HZ, MIN_SPI_HZ, load_config
from ..radio.errors import RadioError
from ..store import DEFAULT_PROFILE_PATH, load_record
from . import stages
from .report import StageResult, Verdict, display_stage, save_run
from .rig import ALL_FAULTS, HardwareRig, RadioInUseError, Rig, SimRig
from .stages.stage7_command import COMMAND_STEPS

EXIT_PASS, EXIT_FAIL, EXIT_USAGE, EXIT_NOT_RUN, EXIT_INTERRUPTED = 0, 1, 2, 3, 130
EXIT_BY_VERDICT = {Verdict.PASS: EXIT_PASS, Verdict.FAIL: EXIT_FAIL, Verdict.NOT_RUN: EXIT_NOT_RUN}
LADDER = ("platform", "spi", "gdo", "configure")
TRANSMIT_STAGES = ("replay", "command")


def _int_range(lo: int, hi: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        value = int(text)
        if not lo <= value <= hi:
            raise argparse.ArgumentTypeError(f"must be {lo}..{hi}")
        return value

    return parse


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return value


def _add_common(parser: argparse.ArgumentParser) -> None:
    hw = parser.add_argument_group("hardware")
    hw.add_argument("--cs", type=int, choices=(0, 1), default=None, help="SPI chip-select (0 = CE0, pin 24)")
    hw.add_argument("--hz", type=_int_range(MIN_SPI_HZ, MAX_SPI_HZ), default=None, help="bring-up SPI clock")
    hw.add_argument("--fast-hz", type=_int_range(0, MAX_SPI_HZ), default=None, help="spi stage second pass (0 skips)")
    hw.add_argument("--gpiochip", default=None)
    lines = GDO_CANDIDATE_LINES
    hw.add_argument("--gdo0", type=int, choices=lines, default=None, metavar="LINE", help="BCM line for GDO0 (24)")
    hw.add_argument("--gdo2", type=int, choices=lines, default=None, metavar="LINE", help="BCM line for GDO2 (25)")
    radio = parser.add_argument_group("radio (local admin only)")
    radio.add_argument(
        "--freq",
        type=int,
        default=None,
        help="carrier Hz (314.5-315.5 MHz). Replay and command default to the learned frequency.",
    )
    radio.add_argument("--power", type=int, choices=sorted(PA_TABLE_315), default=None, help="TX dBm")
    radio.add_argument("--max-power", type=_int_range(-30, ABSOLUTE_MAX_TX_POWER_DBM), default=None)
    radio.add_argument(
        "--oversample", type=int, choices=RX_OVERSAMPLE_CHOICES, default=None, help="RX samples per chip"
    )
    radio.add_argument("--rx-bw", type=int, default=None, help="RX channel bandwidth in Hz")
    sim = parser.add_argument_group("simulation")
    sim.add_argument(
        "--sim",
        metavar="FAULTS",
        nargs="?",
        const="",
        default=None,
        help="use the simulator; optional comma-separated faults (see `smartfire sim-faults`)",
    )
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_PATH, help="learned profile file")
    parser.add_argument("--no-save-run", action="store_true", help="don't write the JSON run log")


def _frequency(args: argparse.Namespace, stage: str | None, default: int) -> int:
    """Explicit --freq wins; transmit stages default to the frequency recorded by the learn stage."""
    if args.freq is not None:
        return int(args.freq)
    if stage in TRANSMIT_STAGES and args.profile.exists():
        try:
            learned = load_record(args.profile).frequency_hz
        except (OSError, ValueError, KeyError, TypeError):
            learned = None
        if learned is not None:
            return learned
    return default


def _make_rig(args: argparse.Namespace, stage: str | None = None) -> Rig:
    base = load_config()
    settings = replace(
        base.radio,
        frequency_hz=_frequency(args, stage, base.radio.frequency_hz),
        **{
            name: getattr(args, flag)
            for name, flag in {
                "tx_power_dbm": "power",
                "max_tx_power_dbm": "max_power",
                "rx_oversample": "oversample",
                "rx_bandwidth_hz": "rx_bw",
            }.items()
            if getattr(args, flag) is not None
        },
    )
    wiring = replace(
        base.wiring,
        **{
            name: getattr(args, flag)
            for name, flag in {
                "cs": "cs",
                "spi_hz": "hz",
                "fast_hz": "fast_hz",
                "gpiochip": "gpiochip",
                "gdo0_line": "gdo0",
                "gdo2_line": "gdo2",
            }.items()
            if getattr(args, flag) is not None
        },
    )
    config = replace(base, radio=settings, wiring=wiring)
    if args.sim is None:
        return HardwareRig(config)
    return SimRig(config, {fault.strip() for fault in args.sim.split(",") if fault.strip()})


STAGE_RUNNERS: dict[str, Callable[[Rig, argparse.Namespace], StageResult]] = {
    "platform": lambda rig, args: stages.stage_platform(rig),
    "spi": lambda rig, args: stages.stage_spi(rig),
    "gdo": lambda rig, args: stages.stage_gdo(rig),
    "configure": lambda rig, args: stages.stage_configure(rig),
    "listen": lambda rig, args: stages.stage_listen(rig, seconds=args.seconds, sweep=args.sweep),
    "learn": lambda rig, args: stages.stage_learn(rig, seconds=args.seconds, profile_path=args.profile),
    "replay": lambda rig, args: stages.stage_replay(rig, transmit=args.transmit, profile_path=args.profile),
    "command": lambda rig, args: stages.stage_command(
        rig, transmit=args.transmit, step=args.step, profile_path=args.profile
    ),
}


def _emit(result: StageResult, rig: Rig, args: argparse.Namespace) -> None:
    log = None
    try:
        if not rig.is_sim and not args.no_save_run:
            log = save_run(result)
    finally:
        print(result.render())
    if log is not None:
        print(f"run log: {log}")


def _cmd_diag(args: argparse.Namespace) -> int:
    with _make_rig(args, args.stage) as rig:
        result = STAGE_RUNNERS[args.stage](rig, args)
        _emit(result, rig, args)
        return EXIT_BY_VERDICT[result.verdict]


def _cmd_ladder(args: argparse.Namespace) -> int:
    with _make_rig(args) as rig:
        for name in LADDER:
            result = STAGE_RUNNERS[name](rig, args)
            _emit(result, rig, args)
            if not result.ok:
                print(f"\nLadder stopped at {display_stage(result.stage)}: fix the FAIL above, then rerun.")
                return EXIT_BY_VERDICT[result.verdict]
            print()
    print("Ladder stages 0-3 PASSED. Next: `smartfire diag listen --sweep` (have the remote ready).")
    return EXIT_PASS


def _cmd_monitor(args: argparse.Namespace) -> int:
    from .monitor import run_monitor, summarize  # imported here: only this command needs it

    try:
        profile = load_record(args.profile).profile if args.profile.exists() else None
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid profile at {args.profile}: {exc}") from exc
    with _make_rig(args) as rig:
        events = run_monitor(rig.proflame(), args.minutes or rig.cfg.timing.monitor_minutes, args.log, profile)
    print(summarize(events))
    print(f"log: {args.log}")
    return EXIT_PASS


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smartfire", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--version", action="version", version=f"smartfire {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    diag = sub.add_parser("diag", help="run one bring-up stage", formatter_class=argparse.RawTextHelpFormatter)
    diag.add_argument("stage", choices=tuple(STAGE_RUNNERS), help="\n".join(map(display_stage, STAGE_RUNNERS)))
    diag.add_argument("--seconds", type=_positive_float, help="listening time for the listen and learn stages")
    diag.add_argument(
        "--sweep", action="store_true", help="listen stage: sweep the frequency to find the remote's carrier"
    )
    diag.add_argument(
        "--transmit", action="store_true", help="replay and command stages: allow transmission (operator-run)"
    )
    diag.add_argument("--step", choices=COMMAND_STEPS, default="light", help="command stage: which single command")
    _add_common(diag)

    ladder = sub.add_parser(
        "ladder", help="run stages 0-3 (platform, spi, gdo, configure), stopping at the first failure"
    )
    _add_common(ladder)

    monitor = sub.add_parser("monitor", help="passive burst logger (receive only)")
    monitor.add_argument("--minutes", type=_positive_float, default=None)
    default_log = Path.home() / "smartfire-runs" / f"monitor-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    monitor.add_argument("--log", type=Path, default=default_log)
    _add_common(monitor)

    sub.add_parser("sim-faults", help="list faults the simulator can inject")
    return parser


COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "diag": _cmd_diag,
    "ladder": _cmd_ladder,
    "monitor": _cmd_monitor,
}


def main(argv: list[str] | None = None) -> int:
    """Entry point; returns the process exit code."""
    args = _parser().parse_args(argv)
    if args.cmd == "sim-faults":
        print("\n".join(sorted(ALL_FAULTS)))
        return EXIT_PASS
    try:
        return COMMANDS[args.cmd](args)
    except RadioInUseError as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return EXIT_FAIL
    except (TransportError, RadioError) as exc:
        print(f"FAIL  {exc}" + (f"\n      next: {exc.hint}" if exc.hint else ""), file=sys.stderr)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    return EXIT_USAGE
