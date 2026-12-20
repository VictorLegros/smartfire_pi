# SPDX-License-Identifier: GPL-3.0-or-later
"""CC1101 register profiles for Proflame 2 OOK at ~315 MHz, plus frequency/rate arithmetic.

The register values marked "HACS" are taken from HACS-Proflame2 (jeffgregx2/HACS-Proflame2,
GPL-3.0, commit 230bf0e, esphome/components/proflame2_tembed/radio_cc1101_{rx,tx}.cpp), where they
are proven on real fireplaces. We adapt them to Raspberry Pi FIFO operation: TX uses fixed-length
FIFO packets instead of asynchronous serial input, and RX uses an infinite-length FIFO stream.
"""

from __future__ import annotations

from dataclasses import dataclass

from .registers import (
    CCA_MODE,
    CHANBW_E,
    CHANBW_M,
    CHANSPC_E,
    DRATE_E,
    FREQ_WORD_LIMIT,
    FS_AUTOCAL,
    LENGTH_CONFIG,
    LODIV_BUF_CURRENT_TX,
    MANCHESTER_EN,
    MAX_PACKET_BYTES,
    MOD_FORMAT,
    NUM_PREAMBLE,
    PA_POWER,
    PA_TABLE_315,
    PATABLE_LENGTH,
    PO_TIMEOUT,
    RXOFF_MODE,
    SYNC_MODE,
    TXOFF_MODE,
    XOSC_HZ,
    AutoCalibrate,
    ClearChannel,
    Gdo,
    GdoSetting,
    LengthConfig,
    Modulation,
    OffMode,
    Reg,
    SyncMode,
)


def frequency_word(frequency_hz: float, xosc_hz: int = XOSC_HZ) -> int:
    """FREQ[21:0] = f_carrier * 2^16 / f_xosc (datasheet section 21)."""
    word = round(frequency_hz * (1 << 16) / xosc_hz)
    if not 0 <= word < FREQ_WORD_LIMIT:
        raise ValueError(f"frequency {frequency_hz} Hz out of range for a {xosc_hz} Hz crystal")
    return word


def frequency_from_word(word: int, xosc_hz: int = XOSC_HZ) -> float:
    """Carrier frequency produced by a FREQ word."""
    return word * xosc_hz / (1 << 16)


def data_rate_registers(rate_bps: float, xosc_hz: int = XOSC_HZ) -> tuple[int, int, float]:
    """Best (DRATE_E, DRATE_M, actual_bps) for R = (256 + M) * 2^E * f_xosc / 2^28 (section 12)."""
    candidates = (
        (data_rate_from_registers(exponent, mantissa, xosc_hz), exponent, mantissa)
        for exponent in range(16)
        for mantissa in range(256)
    )
    actual, exponent, mantissa = min(candidates, key=lambda candidate: abs(candidate[0] - rate_bps))
    return exponent, mantissa, actual


def channel_bandwidth_registers(bw_hz: float, xosc_hz: int = XOSC_HZ) -> tuple[int, int, float]:
    """Smallest (CHANBW_E, CHANBW_M, actual_hz) with BW >= bw_hz. Raises if bw_hz is above the maximum."""
    options = sorted(
        (bandwidth_from_registers(exponent, mantissa, xosc_hz), exponent, mantissa)
        for exponent in range(4)
        for mantissa in range(4)
    )
    for actual, exponent, mantissa in options:
        if actual >= bw_hz:
            return exponent, mantissa, actual
    raise ValueError(f"RX bandwidth {bw_hz} Hz exceeds the maximum {options[-1][0]:.0f} Hz")


# Vendor-tuned values: HACS-Proflame2 @230bf0e, files cited in the module docstring.
# Keep this block together: these coefficients are opaque analog/demodulator tuning.
VENDOR_TUNING: dict[int, int] = {
    Reg.FIFOTHR: 0x47,
    Reg.FOCCFG: 0x16,
    Reg.BSCFG: 0x6C,
    Reg.AGCCTRL2: 0x43,
    Reg.AGCCTRL1: 0x40,
    Reg.AGCCTRL0: 0x91,
    Reg.FREND1: 0x56,
    Reg.FSCAL3: 0xE9,
    Reg.FSCAL2: 0x2A,
    Reg.FSCAL1: 0x00,
    Reg.FSCAL0: 0x1F,
    Reg.TEST2: 0x81,
    Reg.TEST1: 0x35,
    Reg.TEST0: 0x09,
}


@dataclass(frozen=True)
class Modem:
    """Digital modem fields; all over-the-air encoding is performed by the protocol codec."""

    modulation: Modulation = Modulation.ASK_OOK
    sync: SyncMode = SyncMode.NONE
    manchester: bool = False
    preamble_code: int = 2
    spacing_exponent: int = 2
    spacing_mantissa: int = 248

    def registers(self, rate_bps: float, bandwidth_hz: float, xosc_hz: int) -> dict[int, int]:
        """Build MDMCFG4..0 and zero deviation for OOK."""
        rate_exponent, rate_mantissa, _ = data_rate_registers(rate_bps, xosc_hz)
        bandwidth_exponent, bandwidth_mantissa, _ = channel_bandwidth_registers(bandwidth_hz, xosc_hz)
        return {
            Reg.MDMCFG4: CHANBW_E.encode(bandwidth_exponent)
            | CHANBW_M.encode(bandwidth_mantissa)
            | DRATE_E.encode(rate_exponent),
            Reg.MDMCFG3: rate_mantissa,
            Reg.MDMCFG2: MOD_FORMAT.encode(self.modulation)
            | SYNC_MODE.encode(self.sync)
            | MANCHESTER_EN.encode(int(self.manchester)),
            Reg.MDMCFG1: NUM_PREAMBLE.encode(self.preamble_code) | CHANSPC_E.encode(self.spacing_exponent),
            Reg.MDMCFG0: self.spacing_mantissa,
            Reg.DEVIATN: 0,
        }


@dataclass(frozen=True)
class Packet:
    """Raw FIFO packet framing without whitening, CRC or appended status."""

    length: LengthConfig
    maximum_bytes: int = MAX_PACKET_BYTES

    def registers(self) -> dict[int, int]:
        """Build packet controls and the initial maximum packet length."""
        return {Reg.PKTCTRL1: 0, Reg.PKTCTRL0: LENGTH_CONFIG.encode(self.length), Reg.PKTLEN: self.maximum_bytes}


@dataclass(frozen=True)
class StateMachine:
    """Automatic calibration and post-packet state selection."""

    calibration: AutoCalibrate = AutoCalibrate.FROM_IDLE
    clear_channel: ClearChannel = ClearChannel.BELOW_THRESHOLD_UNLESS_RECEIVING
    rx_off: OffMode = OffMode.IDLE
    tx_off: OffMode = OffMode.IDLE
    power_on_timeout: int = 2

    def registers(self) -> dict[int, int]:
        """Build MCSM1 and MCSM0 from named policy fields."""
        return {
            Reg.MCSM1: CCA_MODE.encode(self.clear_channel)
            | RXOFF_MODE.encode(self.rx_off)
            | TXOFF_MODE.encode(self.tx_off),
            Reg.MCSM0: FS_AUTOCAL.encode(self.calibration) | PO_TIMEOUT.encode(self.power_on_timeout),
        }


@dataclass(frozen=True)
class FrontEnd:
    """OOK PA index: PATABLE[0] is off and PATABLE[1] is on."""

    pa_power: int = 1
    divider_current: int = 1

    def registers(self) -> dict[int, int]:
        """Build FREND0."""
        return {Reg.FREND0: LODIV_BUF_CURRENT_TX.encode(self.divider_current) | PA_POWER.encode(self.pa_power)}


@dataclass(frozen=True)
class Synthesizer:
    """Carrier and intermediate-frequency fields for the fitted crystal."""

    frequency_hz: int
    xosc_hz: int = XOSC_HZ
    intermediate_frequency: int = 6

    def registers(self) -> dict[int, int]:
        """Build the three carrier bytes and intermediate-frequency controls."""
        high, middle, low = frequency_word(self.frequency_hz, self.xosc_hz).to_bytes(3, "big")
        return {
            Reg.FREQ2: high,
            Reg.FREQ1: middle,
            Reg.FREQ0: low,
            Reg.FSCTRL1: self.intermediate_frequency,
            Reg.FSCTRL0: 0,
        }


def build_fifo_profile(
    synthesizer: Synthesizer, packet: Packet, *, rate_bps: float, bandwidth_hz: int, power_dbm: int | None = None
) -> tuple[dict[int, int], bytes]:
    """Encode chip settings. The application supplies its validated operating limits."""
    registers = dict(VENDOR_TUNING)
    registers.update(dict.fromkeys((Reg.IOCFG2, Reg.IOCFG1, Reg.IOCFG0), GdoSetting(Gdo.HIGH_IMPEDANCE).encode()))
    registers.update({Reg.SYNC1: 0, Reg.SYNC0: 0})
    registers.update(Modem().registers(rate_bps, bandwidth_hz, synthesizer.xosc_hz))
    registers.update(synthesizer.registers())
    registers.update(StateMachine().registers())
    registers.update(FrontEnd().registers())
    registers.update(packet.registers())
    patable = bytearray(PATABLE_LENGTH)
    if power_dbm is not None:
        patable[FrontEnd().pa_power] = PA_TABLE_315[power_dbm]
    return registers, bytes(patable)


def data_rate_from_registers(exponent: int, mantissa: int, xosc_hz: int = XOSC_HZ) -> float:
    """Decode DRATE fields using the datasheet section 12 equation."""
    return (256 + mantissa) * (1 << exponent) * xosc_hz / (1 << 28)


def bandwidth_from_registers(exponent: int, mantissa: int, xosc_hz: int = XOSC_HZ) -> float:
    """Decode CHANBW fields using the datasheet section 13 equation."""
    return xosc_hz / (8 * (4 + mantissa) * (1 << exponent))
