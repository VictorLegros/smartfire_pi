# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared test fixtures for operator-run diagnostics."""

import sys
from io import StringIO

import pytest


@pytest.fixture
def operator_terminal(monkeypatch):
    """Use a TTY-like stdin for a simulated operator."""

    class Terminal(StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Terminal())
