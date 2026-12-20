# SPDX-License-Identifier: GPL-3.0-or-later
"""CC1101 register map, command strobes, status fields, and state codes.

Source: Texas Instruments CC1101 datasheet (SWRS061), sections 10 (SPI), 19 (MARCSTATE),
26 (GDO configuration) and 29 (register descriptions). Values here are facts from the
datasheet; behavior lives in ``cc1101.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

# --- SPI header byte -------------------------------------------------------------------
READ = 0x80  # R/W bit: 1 = read
BURST = 0x40  # burst bit; also selects status registers (0x30-0x3D) instead of strobes


# --- Configuration registers (0x00-0x2E) --------------------------------------------
class Reg(IntEnum):
    """Configuration register addresses from the CC1101 datasheet."""

    IOCFG2 = 0x00
    IOCFG1 = 0x01
    IOCFG0 = 0x02
    FIFOTHR = 0x03
    SYNC1 = 0x04
    SYNC0 = 0x05
    PKTLEN = 0x06
    PKTCTRL1 = 0x07
    PKTCTRL0 = 0x08
    ADDR = 0x09
    CHANNR = 0x0A
    FSCTRL1 = 0x0B
    FSCTRL0 = 0x0C
    FREQ2 = 0x0D
    FREQ1 = 0x0E
    FREQ0 = 0x0F
    MDMCFG4 = 0x10
    MDMCFG3 = 0x11
    MDMCFG2 = 0x12
    MDMCFG1 = 0x13
    MDMCFG0 = 0x14
    DEVIATN = 0x15
    MCSM2 = 0x16
    MCSM1 = 0x17
    MCSM0 = 0x18
    FOCCFG = 0x19
    BSCFG = 0x1A
    AGCCTRL2 = 0x1B
    AGCCTRL1 = 0x1C
    AGCCTRL0 = 0x1D
    WOREVT1 = 0x1E
    WOREVT0 = 0x1F
    WORCTRL = 0x20
    FREND1 = 0x21
    FREND0 = 0x22
    FSCAL3 = 0x23
    FSCAL2 = 0x24
    FSCAL1 = 0x25
    FSCAL0 = 0x26
    RCCTRL1 = 0x27
    RCCTRL0 = 0x28
    FSTEST = 0x29
    PTEST = 0x2A
    AGCTEST = 0x2B
    TEST2 = 0x2C
    TEST1 = 0x2D
    TEST0 = 0x2E


# Power-on reset values (datasheet table 43). Used by the simulator and for reference.
RESET_VALUES: dict[int, int] = {
    Reg.IOCFG2: 0x29,
    Reg.IOCFG1: 0x2E,
    Reg.IOCFG0: 0x3F,
    Reg.FIFOTHR: 0x07,
    Reg.SYNC1: 0xD3,
    Reg.SYNC0: 0x91,
    Reg.PKTLEN: 0xFF,
    Reg.PKTCTRL1: 0x04,
    Reg.PKTCTRL0: 0x45,
    Reg.ADDR: 0x00,
    Reg.CHANNR: 0x00,
    Reg.FSCTRL1: 0x0F,
    Reg.FSCTRL0: 0x00,
    Reg.FREQ2: 0x1E,
    Reg.FREQ1: 0xC4,
    Reg.FREQ0: 0xEC,
    Reg.MDMCFG4: 0x8C,
    Reg.MDMCFG3: 0x22,
    Reg.MDMCFG2: 0x02,
    Reg.MDMCFG1: 0x22,
    Reg.MDMCFG0: 0xF8,
    Reg.DEVIATN: 0x47,
    Reg.MCSM2: 0x07,
    Reg.MCSM1: 0x30,
    Reg.MCSM0: 0x04,
    Reg.FOCCFG: 0x36,
    Reg.BSCFG: 0x6C,
    Reg.AGCCTRL2: 0x03,
    Reg.AGCCTRL1: 0x40,
    Reg.AGCCTRL0: 0x91,
    Reg.WOREVT1: 0x87,
    Reg.WOREVT0: 0x6B,
    Reg.WORCTRL: 0xF8,
    Reg.FREND1: 0x56,
    Reg.FREND0: 0x10,
    Reg.FSCAL3: 0xA9,
    Reg.FSCAL2: 0x0A,
    Reg.FSCAL1: 0x20,
    Reg.FSCAL0: 0x0D,
    Reg.RCCTRL1: 0x41,
    Reg.RCCTRL0: 0x00,
    Reg.FSTEST: 0x59,
    Reg.PTEST: 0x7F,
    Reg.AGCTEST: 0x3F,
    Reg.TEST2: 0x88,
    Reg.TEST1: 0x31,
    Reg.TEST0: 0x0B,
}


# --- Command strobes (0x30-0x3D, single-byte, no burst bit) -------------------------
class Strobe(IntEnum):
    """Single-byte chip commands sharing addresses with status registers."""

    SRES = 0x30  # reset chip
    SFSTXON = 0x31  # enable and calibrate synthesizer
    SXOFF = 0x32  # crystal off
    SCAL = 0x33  # calibrate synthesizer
    SRX = 0x34  # enable RX
    STX = 0x35  # enable TX
    SIDLE = 0x36  # exit RX/TX
    SWOR = 0x38
    SPWD = 0x39
    SFRX = 0x3A  # flush RX FIFO
    SFTX = 0x3B  # flush TX FIFO
    SWORRST = 0x3C
    SNOP = 0x3D  # no operation; returns status byte


# --- Status registers (0x30-0x3D, read with READ|BURST) -----------------------------
class Status(IntEnum):
    """Read-only status register addresses, selected using burst headers."""

    PARTNUM = 0x30
    VERSION = 0x31
    FREQEST = 0x32
    LQI = 0x33
    RSSI = 0x34
    MARCSTATE = 0x35
    WORTIME1 = 0x36
    WORTIME0 = 0x37
    PKTSTATUS = 0x38
    VCO_VC_DAC = 0x39
    TXBYTES = 0x3A
    RXBYTES = 0x3B
    RCCTRL1_STATUS = 0x3C
    RCCTRL0_STATUS = 0x3D


# Status registers that change asynchronously: errata says read until two reads agree.
VOLATILE_STATUS = frozenset(
    {
        Status.FREQEST,
        Status.LQI,
        Status.RSSI,
        Status.MARCSTATE,
        Status.WORTIME1,
        Status.WORTIME0,
        Status.PKTSTATUS,
        Status.VCO_VC_DAC,
        Status.TXBYTES,
        Status.RXBYTES,
    }
)

CONFIG_REG_LAST = 0x2E  # 0x00-0x2E are configuration registers; 0x30-0x3D are strobes (or status, with BURST)
PATABLE = 0x3E
FIFO = 0x3F
FIFO_SIZE = 64
MAX_PACKET_BYTES = 255  # fixed-length packet mode: PKTLEN is 8 bits
FIFO_COUNT_MASK = 0x7F  # TXBYTES/RXBYTES: bits 6:0 are the byte count ...
FIFO_ERROR_FLAG = 0x80  # ... and bit 7 flags TX underflow / RX overflow
MARCSTATE_MASK = 0x1F
RSSI_OFFSET_DB = 74.0  # datasheet table 31: typical RSSI offset at 315/433 MHz, low data rates
# A ready, IDLE chip answers a write-mode header (e.g. SNOP 0x3D) with 0x0F: CHIP_RDYn=0, STATE=IDLE,
# and FIFO_BYTES_AVAILABLE = TX FIFO free bytes, capped at 15. 0x00 or 0xFF instead means MISO isn't
# being driven by the chip (undriven line, short, or wrong chip-select).
STATUS_READY_IDLE = 0x0F

EXPECTED_PARTNUM = 0x00
KNOWN_VERSIONS = {0x14: "current silicon", 0x04: "older silicon"}

FSCAL1_LOCK_FAILED = 0x3F  # commonly used indicator that synthesizer calibration failed


# --- Chip status byte (returned on every SPI header byte) ---------------------------
class ChipState(IntEnum):
    """STATE field in the status byte returned on every SPI header."""

    IDLE = 0
    RX = 1
    TX = 2
    FSTXON = 3
    CALIBRATE = 4
    SETTLING = 5
    RXFIFO_OVERFLOW = 6
    TXFIFO_UNDERFLOW = 7


ALL_ONES = 0xFF


@dataclass(frozen=True)
class ChipStatus:
    """Decoded chip status byte: CHIP_RDYn (bit 7), STATE (6:4), FIFO_BYTES_AVAILABLE (3:0)."""

    raw: int

    @property
    def ready(self) -> bool:
        """Report whether CHIP_RDYn has cleared."""
        return not CHIP_NOT_READY.decode(self.raw)

    @property
    def state(self) -> ChipState:
        """Decode the status byte radio state."""
        return ChipState(CHIP_STATE.decode(self.raw))

    @property
    def fifo_bytes(self) -> int:
        """Return the status byte FIFO availability field."""
        return CHIP_FIFO_COUNT.decode(self.raw)

    def __str__(self) -> str:
        if self.raw == ALL_ONES:
            return "0xFF (all ones)"
        return f"0x{self.raw:02X} (ready={self.ready}, state={self.state.name}, fifo={self.fifo_bytes})"


# --- Main radio control state machine (MARCSTATE, datasheet figure 25) --------------
class MarcState(IntEnum):
    """Detailed main-radio control states from datasheet figure 25."""

    SLEEP = 0x00
    IDLE = 0x01
    XOFF = 0x02
    VCOON_MC = 0x03
    REGON_MC = 0x04
    MANCAL = 0x05
    VCOON = 0x06
    REGON = 0x07
    STARTCAL = 0x08
    BWBOOST = 0x09
    FS_LOCK = 0x0A
    IFADCON = 0x0B
    ENDCAL = 0x0C
    RX = 0x0D
    RX_END = 0x0E
    RX_RST = 0x0F
    TXRX_SWITCH = 0x10
    RXFIFO_OVERFLOW = 0x11
    FSTXON = 0x12
    TX = 0x13
    TX_END = 0x14
    RXTX_SWITCH = 0x15
    TXFIFO_UNDERFLOW = 0x16


def marc_name(value: int) -> str:
    """Name a masked MARCSTATE value, preserving unknown codes for diagnostics."""
    try:
        return MarcState(value & MARCSTATE_MASK).name
    except ValueError:
        return f"UNKNOWN_0x{value:02X}"


# --- GDO pin configurations (IOCFGx, datasheet table 41) ----------------------------
class Gdo(IntEnum):
    """IOCFG signal selectors from datasheet table 41."""

    RX_FIFO_THRESHOLD = 0x00
    TX_FIFO_THRESHOLD = 0x02
    PLL_LOCK = 0x0A
    SERIAL_DATA = 0x0D  # asynchronous serial data output (RX)
    CHIP_RDYN = 0x29
    HIGH_IMPEDANCE = 0x2E
    HW_LOW = 0x2F  # drive 0
    CLK_XOSC_192 = 0x3F  # crystal clock / 192 (~135 kHz); IOCFG0 reset default


GDO_INVERT = 0x40  # GDOx_INV bit: HW_LOW | GDO_INVERT drives 1


XOSC_HZ = 26_000_000
SUPPORTED_XOSC_HZ = frozenset({XOSC_HZ})  # register math and band checks assume the 26 MHz crystal
FREQ_WORD_LIMIT = 1 << 22  # FREQ2 bits 7:6 are always 0 (datasheet FREQ2 description)
MIN_RX_BANDWIDTH_HZ = 58_000
MAX_RX_BANDWIDTH_HZ = 812_500
PA_TABLE_315: dict[int, int] = {-30: 0x12, -20: 0x0D, -15: 0x1C, -10: 0x34, 0: 0x51, 5: 0x85, 7: 0xCB, 10: 0xC2}
ABSOLUTE_MAX_TX_POWER_DBM = max(PA_TABLE_315)
RX_OVERSAMPLE_CHOICES = (1, 2, 4, 8)


class Modulation(IntEnum):
    """MDMCFG2.MOD_FORMAT modulation selection."""

    FSK2 = 0
    GFSK = 1
    ASK_OOK = 3
    FSK4 = 4
    MSK = 7


class SyncMode(IntEnum):
    """MDMCFG2.SYNC_MODE qualifier."""

    NONE = 0
    SYNC_15_16 = 1
    SYNC_16_16 = 2
    SYNC_30_32 = 3


class LengthConfig(IntEnum):
    """PKTCTRL0.LENGTH_CONFIG packet framing."""

    FIXED = 0
    VARIABLE = 1
    INFINITE = 2


class AutoCalibrate(IntEnum):
    """MCSM0.FS_AUTOCAL synthesizer policy."""

    NEVER = 0
    FROM_IDLE = 1
    TO_IDLE = 2
    EVERY_FOURTH = 3


class ClearChannel(IntEnum):
    """MCSM1.CCA_MODE clear-channel qualification."""

    ALWAYS = 0
    BELOW_THRESHOLD = 1
    NOT_RECEIVING = 2
    BELOW_THRESHOLD_UNLESS_RECEIVING = 3


class OffMode(IntEnum):
    """MCSM1 RXOFF_MODE and TXOFF_MODE destinations."""

    IDLE = 0
    FSTXON = 1
    TX = 2
    RX = 3


@dataclass(frozen=True)
class RegisterField:
    """A datasheet register field with one shift and an unshifted mask."""

    shift: int
    mask: int

    def encode(self, value: int) -> int:
        """Place a value in this field, rejecting overflow."""
        if not 0 <= value <= self.mask:
            raise ValueError(f"field value {value} exceeds {self.mask}")
        return value << self.shift

    def decode(self, raw: int) -> int:
        """Extract the unshifted field value."""
        return (raw >> self.shift) & self.mask


MOD_FORMAT = RegisterField(4, 7)
MANCHESTER_EN = RegisterField(3, 1)
SYNC_MODE = RegisterField(0, 7)
CHANBW_E = RegisterField(6, 3)
CHANBW_M = RegisterField(4, 3)
DRATE_E = RegisterField(0, 15)
FEC_EN = RegisterField(7, 1)
NUM_PREAMBLE = RegisterField(4, 7)
CHANSPC_E = RegisterField(0, 3)
PKT_FORMAT = RegisterField(4, 3)
WHITE_DATA = RegisterField(6, 1)
CRC_EN = RegisterField(2, 1)
LENGTH_CONFIG = RegisterField(0, 3)
APPEND_STATUS = RegisterField(2, 1)
CCA_MODE = RegisterField(4, 3)
RXOFF_MODE = RegisterField(2, 3)
TXOFF_MODE = RegisterField(0, 3)
FS_AUTOCAL = RegisterField(4, 3)
PO_TIMEOUT = RegisterField(2, 3)
LODIV_BUF_CURRENT_TX = RegisterField(4, 3)
PA_POWER = RegisterField(0, 7)
GDO_INVERSION = RegisterField(6, 1)

BYTE_MASK = 0xFF
UNDRIVEN_STATUS_VALUES = (0x00, 0xFF)
READBACK_PATTERNS = (0x55, 0xAA, 0x00, 0xFF, *(1 << bit for bit in range(8)))
PATABLE_LENGTH = 8


@dataclass(frozen=True)
class GdoSetting:
    """A GDO signal selection and its optional output inversion."""

    signal: Gdo
    invert: bool = False

    def encode(self) -> int:
        """Build an IOCFG register value."""
        return int(self.signal) | GDO_INVERSION.encode(int(self.invert))


@dataclass(frozen=True)
class FifoStatus:
    """TXBYTES/RXBYTES byte count and underflow/overflow indicator."""

    count: int
    error: bool

    @classmethod
    def from_register(cls, raw: int) -> FifoStatus:
        """Decode the shared FIFO status format."""
        return cls(raw & FIFO_COUNT_MASK, bool(raw & FIFO_ERROR_FLAG))


@dataclass(frozen=True)
class MainRadioState:
    """MARCSTATE, preserving unknown silicon state codes for diagnosis."""

    code: int

    @classmethod
    def from_register(cls, raw: int) -> MainRadioState:
        """Strip the reserved MARCSTATE bits."""
        return cls(raw & MARCSTATE_MASK)

    @property
    def name(self) -> str:
        """Known enum name, or the original unknown-code diagnostic."""
        return marc_name(self.code)


@dataclass(frozen=True)
class Rssi:
    """Received signal strength, decoded from signed half-dB steps."""

    raw: int
    offset_db: float = RSSI_OFFSET_DB

    @property
    def dbm(self) -> float:
        """Signal level after the datasheet's RSSI offset."""
        signed = int.from_bytes(bytes([self.raw]), "big", signed=True)
        return signed / 2 - self.offset_db


def spi_header(address: int, *, read: bool = False, burst: bool = False) -> int:
    """Build a register/FIFO access header."""
    return address | (READ if read else 0) | (BURST if burst else 0)


def byte_value(value: int) -> int:
    """Retain the low byte, matching CC1101 single-register writes."""
    return value & BYTE_MASK


# Simulator uses the same datasheet field descriptors as the driver and settings builder.
BITS_PER_BYTE = 8
SPI_ADDRESS = RegisterField(0, 0x3F)
SPI_READ = RegisterField(7, 1)
SPI_BURST = RegisterField(6, 1)
CHIP_NOT_READY = RegisterField(7, 1)
CHIP_STATE = RegisterField(4, 7)
CHIP_FIFO_COUNT = RegisterField(0, 15)
GDO_SIGNAL = RegisterField(0, 0x3F)
FIFO_COUNT = RegisterField(0, FIFO_COUNT_MASK)
FIFO_ERROR = RegisterField(7, 1)
STATUS_ADDRESS_MIN = int(Status.PARTNUM)
STATUS_ADDRESS_MAX = int(Status.RCCTRL0_STATUS)
CURRENT_VERSION = next(iter(KNOWN_VERSIONS))
RESET_PATABLE = bytes([0xC6] + [0] * (PATABLE_LENGTH - 1))
SIMULATED_CALIBRATION_RESULT = 0x1A
MARC_CHIP_STATES = {
    MarcState.IDLE: ChipState.IDLE,
    MarcState.RX: ChipState.RX,
    MarcState.TX: ChipState.TX,
    MarcState.FSTXON: ChipState.FSTXON,
    MarcState.RXFIFO_OVERFLOW: ChipState.RXFIFO_OVERFLOW,
    MarcState.TXFIFO_UNDERFLOW: ChipState.TXFIFO_UNDERFLOW,
}


def encode_chip_status(*, ready: bool, state: ChipState, fifo: int) -> int:
    """Encode the chip status byte from observed simulator state."""
    return CHIP_NOT_READY.encode(int(not ready)) | CHIP_STATE.encode(state) | CHIP_FIFO_COUNT.encode(fifo)


def encode_fifo_status(count: int, *, error: bool) -> int:
    """Encode TXBYTES/RXBYTES from a modeled FIFO."""
    return min(count, FIFO_COUNT_MASK) | FIFO_ERROR.encode(int(error))


def encode_rssi(dbm: float) -> int:
    """Quantize and clamp a signal level to the chip's signed RSSI register."""
    return byte_value(max(-128, min(127, round((dbm + RSSI_OFFSET_DB) * 2))))
