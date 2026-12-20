# SPDX-License-Identifier: GPL-3.0-or-later
"""Single definition of the Proflame 2 legacy wire layout.

John Ellinwood's SmartFire README defines the words and symbol codes. Native burst
spacing follows the HACS-Proflame2 SDR measurements (11-12 low chips).
"""

from dataclasses import dataclass

LEVEL_MAX = 6
SERIAL_BYTES = 3
SERIAL_MAX = 0xFFFFFF
NIBBLE_MAX = 0xF
BAND_MIN_HZ = 314_500_000
BAND_MAX_HZ = 315_500_000
DEFAULT_FREQUENCY_HZ = 314_973_000
CHIP_RATE_BPS = 2400
DEFAULT_COPIES = 5
MAX_COPIES = 10
DEFAULT_GAP_CHIPS = 12  # native remote: 11-12 low chips between copies (HACS SDR measurement); upstream sent 18
MAX_GAP_CHIPS = 64
MAX_BURST_BYTES = 255  # a burst must fit one CC1101 fixed-length packet (8-bit PKTLEN)
BYTE_MAX = 0xFF
DATA_BITS = 8
FIRST_WORD_PAD = 1
OTHER_WORD_PAD = 0
WORD_ORDER = ("serial_high", "serial_middle", "serial_low", "cmd1", "cmd2", "err1", "err2")
SERIAL_WORDS = WORD_ORDER[:SERIAL_BYTES]
COMMAND_WORDS = WORD_ORDER[SERIAL_BYTES:]
CHIP_MAP = {"S": (1, 1), "1": (1, 0), "0": (0, 1), "Z": (0, 0)}
CHIPS_PER_SYMBOL = len(CHIP_MAP["S"])
FRAME_OPENING = (*CHIP_MAP["S"], *CHIP_MAP["1"])


@dataclass(frozen=True)
class WordField:
    """A named span of symbols in one protocol word."""

    name: str
    symbols: int


WORD_LAYOUT = (
    WordField("sync", 1),
    WordField("start_guard", 1),
    WordField("data", DATA_BITS),
    WordField("pad", 1),
    WordField("parity", 1),
    WordField("end_guard", 1),
)
WORDS_PER_FRAME = len(WORD_ORDER)


def _word_offsets(layout: tuple[WordField, ...]) -> dict[str, slice]:
    offsets = {}
    start = 0
    for field in layout:
        stop = start + field.symbols
        offsets[field.name] = slice(start, stop)
        start = stop
    return offsets


WORD_OFFSETS = _word_offsets(WORD_LAYOUT)
SYMBOLS_PER_WORD = sum(field.symbols for field in WORD_LAYOUT)
CHIPS_PER_WORD = SYMBOLS_PER_WORD * CHIPS_PER_SYMBOL
CHIPS_PER_FRAME = CHIPS_PER_WORD * WORDS_PER_FRAME
SYMBOLS_AFTER_SYNC = SYMBOLS_PER_WORD - WORD_LAYOUT[0].symbols
END_GUARD_SYMBOL = SYMBOLS_AFTER_SYNC - 1


@dataclass(frozen=True)
class Flag:
    """One boolean command field."""

    name: str
    bit: int

    @property
    def shift(self) -> int:
        """Least significant bit occupied by the field."""
        return self.bit

    @property
    def mask(self) -> int:
        """Unshifted field mask."""
        return 1


@dataclass(frozen=True, kw_only=True)
class _BitSpan:
    """An inclusive span of adjacent command bits."""

    msb: int
    lsb: int

    @property
    def shift(self) -> int:
        """Least significant bit occupied by the field."""
        return self.lsb

    @property
    def mask(self) -> int:
        """Unshifted field mask."""
        return (1 << (self.msb - self.lsb + 1)) - 1


@dataclass(frozen=True)
class Level(_BitSpan):
    """An unsigned command field spanning adjacent bits."""

    name: str


@dataclass(frozen=True)
class Reserved(_BitSpan):
    """A command field that must remain zero."""


CommandField = Flag | Level | Reserved
CMD1: tuple[CommandField, ...] = (
    Flag("cpi", bit=7),
    Level("light", msb=6, lsb=4),
    Reserved(msb=3, lsb=2),
    Flag("thermostat", bit=1),
    Flag("power", bit=0),
)
CMD2: tuple[CommandField, ...] = (
    Flag("front", bit=7),
    Level("fan", msb=6, lsb=4),
    Flag("aux", bit=3),
    Level("flame", msb=2, lsb=0),
)
