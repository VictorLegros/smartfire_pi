# SPDX-License-Identifier: GPL-3.0-or-later
"""Operator-run bring-up diagnostics and passive monitoring.

Exception model
===============
Exception                 Raised by                    Caught / converted by
------------------------  ---------------------------  --------------------------------------
TransportError            bus and SPI response checks radio.errors -> RadioError; CLI -> 2
CC1101Error family        cc1101.driver                radio.errors -> RadioError
RadioError                radio adapter/boundary       command.send -> outcome; diagnostic -> FAIL; CLI -> 2
CommandRejectedError      protocol or ignition guard  command.send -> refused outcome
ValueError                protocol/config/store bounds store load gate -> FAIL; command.send -> outcome; CLI -> 2
TypeError                 malformed stored profiles    store load gate -> FAIL; monitor profile loader -> ValueError
OperatorAbortError        operator signal checkpoint   FlameTest -> RESTORING; deferred signals recorded
KeyboardInterrupt         terminal / SIGINT            CLI -> 130 outside the command-stage signal scope
OSError                   platform / persistence       save_state -> FAIL to arm, WARN after restore; CLI -> 2
Unexpected Exception      guarded command stage        FlameTest -> command_error FAIL; restores if sending was possible
Transition exception      command-stage restoration    FlameTest -> procedure_state FAIL; physical restoration continues
TimeoutExpired            vcgencmd power probe         platform -> power FAIL

Chip errors retain a bounded SPI trace. Driver cleanup attempts confirmed IDLE.
Protocol validation errors propagate from the pure protocol API; no transmission
occurs until policy and register readback succeed.
"""
