# SPDX-License-Identifier: GPL-3.0-or-later
"""SmartFire Pi: Raspberry Pi + CC1101 control for SIT Proflame 2 gas fireplaces.

Builds on the Proflame 2 protocol work in John Ellinwood's SmartFire
(https://github.com/johnellinwood/smartfire, GPL-3.0).
"""

from .config import Config, load_config
from .fireplace import Fireplace, SelfTest, SendResult
from .proflame2.layout import LEVEL_MAX
from .proflame2.policy import CommandRejectedError
from .proflame2.state import Features, FireplaceState
from .radio.errors import FireplaceError, RadioInUseError
from .store import LearnedRecord, load_record

__all__ = [
    "LEVEL_MAX",
    "CommandRejectedError",
    "Config",
    "Features",
    "Fireplace",
    "FireplaceError",
    "FireplaceState",
    "LearnedRecord",
    "RadioInUseError",
    "SelfTest",
    "SendResult",
    "load_config",
    "load_record",
]

__version__ = "0.1.0.dev0"
