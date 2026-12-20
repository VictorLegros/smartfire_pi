# SPDX-License-Identifier: GPL-3.0-or-later
"""Regenerate the characterization ("golden") data. Run deliberately, review the diff, and record why.

    PYTHONPATH=src .venv/bin/python tests/golden/generate.py

The golden files pin today's observable behavior so refactors can prove they changed nothing:
register maps, protocol output, the command sequence sent to the chip, decode results, and the
text of every bring-up stage report. ``capture.py`` holds the functions that produce each artifact;
the tests call the same functions and compare.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import capture

GOLDEN = Path(__file__).resolve().parent


def write(name: str, data: object) -> None:
    (GOLDEN / name).write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    print(f"wrote {name}")


if __name__ == "__main__":
    write("registers.json", capture.register_maps())
    write("protocol.json", capture.protocol_digests())
    write("spi_transcripts.json", capture.spi_transcripts())
    write("decode.json", capture.decode_cases())
    write("reports.json", capture.stage_reports())
