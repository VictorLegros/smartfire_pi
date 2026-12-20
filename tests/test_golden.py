# SPDX-License-Identifier: GPL-3.0-or-later
"""Characterization tests: today's observable behavior, pinned. A refactor must keep these green
without editing the JSON files (see tests/golden/generate.py for the deliberate-change process)."""

import json
import sys
from pathlib import Path

import pytest

GOLDEN = Path(__file__).resolve().parent / "golden"
sys.path.insert(0, str(GOLDEN))
import capture  # noqa: E402 (path set up above)


def golden(name):
    return json.loads((GOLDEN / name).read_text())


def test_register_maps_unchanged():
    assert capture.register_maps() == golden("registers.json")


def test_protocol_output_unchanged_for_all_states():
    assert capture.protocol_digests() == golden("protocol.json")


@pytest.mark.parametrize("case", sorted(golden("spi_transcripts.json")))
def test_chip_command_sequence_unchanged(case):
    assert capture.spi_transcripts()[case] == golden("spi_transcripts.json")[case]


@pytest.mark.parametrize("case", sorted(golden("decode.json")))
def test_decode_results_unchanged(case):
    assert capture.decode_cases()[case] == golden("decode.json")[case]


REPORTS = capture.stage_reports()


@pytest.mark.parametrize("case", sorted(golden("reports.json")))
def test_stage_report_text_unchanged(case, reports=REPORTS):
    assert reports[case] == golden("reports.json")[case]
