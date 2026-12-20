# SPDX-License-Identifier: GPL-3.0-or-later
"""``python -m smartfire``."""

import sys

from .bringup.cli import main

if __name__ == "__main__":
    sys.exit(main())
