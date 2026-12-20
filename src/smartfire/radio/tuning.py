# SPDX-License-Identifier: GPL-3.0-or-later
"""Validated Proflame radio profiles for the adapter and chip diagnostics."""

from ..cc1101.registers import LengthConfig
from ..cc1101.settings import Packet, Synthesizer, build_fifo_profile
from ..config import RadioConfig
from ..proflame2.layout import CHIP_RATE_BPS


def _validated_synthesizer(settings: RadioConfig) -> Synthesizer:
    if not isinstance(settings, RadioConfig):
        raise ValueError("a validated RadioConfig is required")
    RadioConfig.validate(settings)
    return Synthesizer(settings.frequency_hz, settings.xosc_hz)


def tx_profile(settings: RadioConfig) -> tuple[dict[int, int], bytes]:
    """Build the fixed-rate transmit profile after checking carrier and power."""
    return build_fifo_profile(
        _validated_synthesizer(settings),
        Packet(LengthConfig.FIXED),
        rate_bps=CHIP_RATE_BPS,
        bandwidth_hz=settings.rx_bandwidth_hz,
        power_dbm=settings.tx_power_dbm,
    )


def rx_profile(settings: RadioConfig) -> tuple[dict[int, int], bytes]:
    """Build the raw receive profile at the configured oversampling rate."""
    return build_fifo_profile(
        _validated_synthesizer(settings),
        Packet(LengthConfig.INFINITE),
        rate_bps=settings.rx_rate_bps,
        bandwidth_hz=settings.rx_bandwidth_hz,
    )
