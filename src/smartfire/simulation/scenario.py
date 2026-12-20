# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic remote identity and RF environment for bring-up rehearsals."""

from ..proflame2.remote import RemoteProfile

SIM_REMOTE = RemoteProfile(0xA1B2C3, 0x3, 0x5, 0x9, 0xC)  # synthetic remote for rehearsal
SIM_PEAK_HZ = 315_060_000  # simulated remote carrier (j2deen measured ~315.06 MHz)
SIM_PRESS_WINDOW_S = 60.0  # after a "press" prompt the simulated operator keeps pressing this long
SIM_PRESS_GAP_S = 0.5
SIM_NOISE_DBM = -100.0
SIM_PEAK_DBM = -45.0


def simulated_rssi(freq_hz: float, bandwidth_hz: float, *, active: bool) -> float:
    """Model a flat inner passband and a quadratic roll-off toward the noise floor."""
    if not active:
        return SIM_NOISE_DBM
    offset = abs(freq_hz - SIM_PEAK_HZ)
    half_bw = bandwidth_hz / 2
    inner_bw = 0.6 * half_bw
    if offset <= inner_bw:
        return SIM_PEAK_DBM
    rolloff = (offset - inner_bw) / (half_bw - inner_bw)
    return max(SIM_NOISE_DBM, SIM_PEAK_DBM - 6.0 * rolloff**2)
