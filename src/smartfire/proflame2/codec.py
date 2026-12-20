# SPDX-License-Identifier: GPL-3.0-or-later
"""Proflame 2 legacy frame: command bytes, ECC, words, Manchester-variant chips, bursts.

Layout (SmartFire README): 7 words of 13 symbols. Each word is
``S 1 d7..d0 pad parity 1``: sync S, start guard 1, 8 data bits (MSB first), a padding bit (1 for
word 1, else 0), even parity over data + pad, end guard 1. Words: serial[23:16], serial[15:8],
serial[7:0], cmd1, cmd2, err1, err2. Symbols map to chips: S -> 11, 1 -> 10, 0 -> 01 (gap -> 00).
One frame is 91 symbols = 182 chips at 2400 chips/s; a burst repeats the frame (5 copies on the
native remote) separated by low chips.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .layout import (
    BYTE_MAX,
    CHIP_MAP,
    CHIPS_PER_SYMBOL,
    CHIPS_PER_WORD,
    CMD1,
    CMD2,
    COMMAND_WORDS,
    DATA_BITS,
    DEFAULT_COPIES,
    DEFAULT_GAP_CHIPS,
    FIRST_WORD_PAD,
    MAX_BURST_BYTES,
    MAX_COPIES,
    MAX_GAP_CHIPS,
    NIBBLE_MAX,
    OTHER_WORD_PAD,
    SERIAL_BYTES,
    SERIAL_MAX,
    SERIAL_WORDS,
    WORD_LAYOUT,
    WORD_OFFSETS,
    WORD_ORDER,
    WORDS_PER_FRAME,
    CommandField,
    Flag,
    Reserved,
)
from .remote import RemoteProfile
from .state import FireplaceState


def parity_bit(value: int) -> int:
    """Even-parity bit: 1 if ``value`` has an odd number of set bits."""
    return value.bit_count() & 1


def _pack_fields(state: FireplaceState, fields: tuple[CommandField, ...]) -> int:
    return sum(int(getattr(state, field.name)) << field.shift for field in fields if not isinstance(field, Reserved))


def _unpack_fields(value: int, fields: tuple[CommandField, ...]) -> dict[str, Any]:
    unpacked: dict[str, Any] = {}
    for field in fields:
        decoded = (value >> field.shift) & field.mask
        if isinstance(field, Reserved):
            if decoded:
                raise ValueError(f"cmd1 0x{value:02X} has reserved bits {field.msb}..{field.lsb} set")
            continue
        unpacked[field.name] = bool(decoded) if isinstance(field, Flag) else decoded
    return unpacked


def pack_cmd1(state: FireplaceState) -> int:
    """Pack the pilot, light, thermostat and power fields."""
    return _pack_fields(state, CMD1)


def pack_cmd2(state: FireplaceState) -> int:
    """Pack the front, fan, auxiliary and flame fields."""
    return _pack_fields(state, CMD2)


def unpack_state(cmd1: int, cmd2: int) -> FireplaceState:
    """Decode both command tables, rejecting reserved fields and unsupported levels."""
    return FireplaceState(**(_unpack_fields(cmd1, CMD1) | _unpack_fields(cmd2, CMD2)))


def ecc_byte(cmd: int, constant_c: int, constant_d: int) -> int:
    """Apply the legacy error-detection algebra to the command's two nibbles."""
    high, low = (cmd >> 4) & NIBBLE_MAX, cmd & NIBBLE_MAX
    check_high = (constant_c ^ (high << 1) ^ high ^ (low << 1)) & NIBBLE_MAX
    check_low = (constant_d ^ high ^ low) & NIBBLE_MAX
    return (check_high << 4) | check_low


def derive_cd(cmd: int, err: int) -> tuple[int, int]:
    """Recover both per-remote constants by inverting the error-detection algebra."""
    high, low = (cmd >> 4) & NIBBLE_MAX, cmd & NIBBLE_MAX
    check_high, check_low = (err >> 4) & NIBBLE_MAX, err & NIBBLE_MAX
    return ((check_high ^ (high << 1) ^ high ^ (low << 1)) & NIBBLE_MAX, (check_low ^ high ^ low) & NIBBLE_MAX)


@dataclass(frozen=True)
class Frame:
    """One legacy frame's seven data bytes. ``repr`` is redacted (serial + ECC reveal the profile)."""

    serial: int
    cmd1: int
    cmd2: int
    err1: int
    err2: int

    def __post_init__(self) -> None:
        if not 0 <= self.serial <= SERIAL_MAX:
            raise ValueError("serial must fit in 24 bits")
        for name in ("cmd1", "cmd2", "err1", "err2"):
            if not 0 <= getattr(self, name) <= BYTE_MAX:
                raise ValueError(f"{name} must be one byte")

    def __repr__(self) -> str:
        return f"Frame(serial=…{self.serial & 0xFF:02X}, cmd1=0x{self.cmd1:02X}, cmd2=0x{self.cmd2:02X})"

    @classmethod
    def encode(cls, state: FireplaceState, profile: RemoteProfile) -> Frame:
        """Encode a state for a remote. No policy checks: use policy.encode_for_transmit to send."""
        c1, c2 = pack_cmd1(state), pack_cmd2(state)
        return cls(profile.serial, c1, c2, ecc_byte(c1, profile.c1, profile.d1), ecc_byte(c2, profile.c2, profile.d2))

    def words(self) -> tuple[int, ...]:
        """The seven data bytes in on-air order."""
        serial_high, serial_middle, serial_low = self.serial.to_bytes(SERIAL_BYTES, "big")
        values = {"serial_high": serial_high, "serial_middle": serial_middle, "serial_low": serial_low}
        values.update({name: getattr(self, name) for name in WORD_ORDER if not name.startswith("serial_")})
        return tuple(values[name] for name in WORD_ORDER)

    def ecc_matches(self, profile: RemoteProfile) -> bool:
        """True if this frame belongs to ``profile`` (serial and both error bytes agree)."""
        return (
            self.serial == profile.serial
            and self.err1 == ecc_byte(self.cmd1, profile.c1, profile.d1)
            and self.err2 == ecc_byte(self.cmd2, profile.c2, profile.d2)
        )

    def state(self) -> FireplaceState:
        """Decoded fireplace state; raises ValueError for invalid field values."""
        return unpack_state(self.cmd1, self.cmd2)

    def hex(self) -> str:
        """Hex of the seven bytes. Contains the secret serial: for local diagnostics only."""
        return "".join(f"{word:02x}" for word in self.words())


def word_symbols(data: int, pad: int) -> str:
    """13 symbols for one word, as a string over {S, 0, 1}."""
    if not 0 <= data <= BYTE_MAX or pad not in (0, 1):
        raise ValueError("data must be one byte and pad 0 or 1")
    values = {
        "sync": "S",
        "start_guard": "1",
        "data": format(data, f"0{DATA_BITS}b"),
        "pad": str(pad),
        "parity": str(parity_bit((data << 1) | pad)),
        "end_guard": "1",
    }
    return "".join(values[field.name] for field in WORD_LAYOUT)


def frame_chips(frame: Frame) -> list[int]:
    """The frame's 182 chips (Manchester variant)."""
    symbols = "".join(
        word_symbols(word, FIRST_WORD_PAD if i == 0 else OTHER_WORD_PAD) for i, word in enumerate(frame.words())
    )
    return [chip for sym in symbols for chip in CHIP_MAP[sym]]


def burst_chips(frame: Frame, copies: int = DEFAULT_COPIES, gap_chips: int = DEFAULT_GAP_CHIPS) -> list[int]:
    """``copies`` frames, each followed by ``gap_chips`` low chips; must fit one CC1101 packet."""
    if not 1 <= copies <= MAX_COPIES or not 0 <= gap_chips <= MAX_GAP_CHIPS:
        raise ValueError(f"copies must be 1..{MAX_COPIES} and gap_chips 0..{MAX_GAP_CHIPS}")
    chips = (frame_chips(frame) + [0] * gap_chips) * copies
    if (len(chips) + 7) // 8 > MAX_BURST_BYTES:
        raise ValueError(f"burst of {copies} copies with {gap_chips}-chip gaps exceeds {MAX_BURST_BYTES} bytes")
    return chips


def chips_to_bytes(chips: Sequence[int]) -> bytes:
    """Pack chips MSB-first (the CC1101 sends the MSB of each FIFO byte first), zero-padding the end."""
    out = bytearray()
    for i in range(0, len(chips), 8):
        byte = 0
        for j, chip in enumerate(chips[i : i + 8]):
            byte |= (chip & 1) << (7 - j)
        out.append(byte)
    return bytes(out)


def bytes_to_bits(data: bytes) -> list[int]:
    """Unpack bytes MSB-first into bits (inverse of chips_to_bytes)."""
    return [(byte >> (7 - j)) & 1 for byte in data for j in range(8)]


def _word_data(symbols: str, word_index: int) -> tuple[int, str]:
    values = {field.name: symbols[WORD_OFFSETS[field.name]] for field in WORD_LAYOUT}
    if values["start_guard"] != "1" or values["end_guard"] != "1":
        return 0, "bad_guard"
    data, pad, parity = int(values["data"], 2), int(values["pad"]), int(values["parity"])
    if pad != (FIRST_WORD_PAD if word_index == 0 else OTHER_WORD_PAD):
        return 0, "bad_pad"
    if parity_bit((data << 1) | pad) != parity:
        return 0, "bad_parity"
    return data, ""


def _decode_word(chips: Sequence[int], word_index: int) -> tuple[int, str, bool]:
    if tuple(chips[:CHIPS_PER_SYMBOL]) != CHIP_MAP["S"]:
        return 0, "no_sync", False
    symbols = "S"
    truncated = False
    bit_symbols = {CHIP_MAP["1"]: "1", CHIP_MAP["0"]: "0"}
    for offset in range(CHIPS_PER_SYMBOL, CHIPS_PER_WORD, CHIPS_PER_SYMBOL):
        pair = tuple(chips[offset : offset + CHIPS_PER_SYMBOL])
        if len(pair) == 1 and word_index == WORDS_PER_FRAME - 1 and offset == CHIPS_PER_WORD - CHIPS_PER_SYMBOL:
            pair, truncated = (pair[0], 0), True
        if pair not in bit_symbols:
            return 0, "bad_manchester", False
        symbols += bit_symbols[pair]
    data, reason = _word_data(symbols, word_index)
    return data, reason, truncated


def decode_at(chips: Sequence[int], start: int) -> tuple[Frame | None, str, bool]:
    """Decode one candidate frame and return its first structural rejection reason."""
    words: dict[str, int] = {}
    truncated = False
    for word_index, name in enumerate(WORD_ORDER):
        base = start + word_index * CHIPS_PER_WORD
        data, reason, truncated = _decode_word(chips[base : base + CHIPS_PER_WORD], word_index)
        if reason:
            return None, f"word{word_index + 1}_{reason}", False
        words[name] = data
    serial = int.from_bytes(bytes(words[name] for name in SERIAL_WORDS), "big")
    return Frame(serial, *(words[name] for name in COMMAND_WORDS)), "", truncated
