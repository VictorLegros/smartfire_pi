# SPDX-License-Identifier: GPL-3.0-or-later
"""Enforce package direction and keep chip/wire knowledge below the application boundary."""

import ast
import importlib.util
from pathlib import Path

import pytest

import smartfire

SOURCE = Path(__file__).resolve().parents[1] / "src" / "smartfire"
SERVICE = SOURCE.with_name("smartfire_service")
PURE_IMPORTS = {
    "__future__",
    "__future__.annotations",
    "dataclasses",
    "dataclasses.dataclass",
    "dataclasses.field",
    "dataclasses.replace",
    "typing",
    "typing.Literal",
    "smartfire",
    "smartfire.Features",
    "smartfire.FireplaceState",
    "smartfire.LEVEL_MAX",
    "smartfire_service.protocol",
    "smartfire_service.protocol.BAD_REQUEST",
    "smartfire_service.protocol.CHECK_IN",
    "smartfire_service.protocol.GET_STATE",
    "smartfire_service.protocol.OFF",
    "smartfire_service.protocol.Request",
    "smartfire_service.protocol.STEP",
    "smartfire_service.protocol.STEP_DIRECTIONS",
    "smartfire_service.protocol.STEP_FIELDS",
    "smartfire_service.protocol.TURN_ON",
    "smartfire_service.policy",
}
ALLOWED = {
    "proflame2": set(),
    "bus": set(),
    "cc1101": {"bus"},
    "config": {"proflame2", "cc1101"},
    "store": {"proflame2", "config"},
    "radio": {"proflame2", "cc1101", "bus", "config"},
    "simulation": {"proflame2", "cc1101", "bus"},
    "fireplace": {"bus", "cc1101", "config", "proflame2", "radio", "simulation", "store"},
}
HARDWARE_LOADER = {"smartfire.bus.spi": "spidev", "smartfire.bus.gpio": "gpiod"}
IMPORT_FUNCTIONS = {"__import__", "import_module", "import_driver"}


def imports(source: str, module: str):
    """Resolve both relative imports and imported package members."""
    package = module.rpartition(".")[0]
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = node.module or ""
            if node.level:
                target = importlib.util.resolve_name("." * node.level + target, package)
            yield target
            yield from (target + "." + alias.name for alias in node.names)


def dynamic_imports(source: str, module: str):
    """Reject loader references, including when a call's arguments or alias are unknown."""
    tree = ast.parse(source)
    allowed = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args or not isinstance(node.func, ast.Name):
            continue
        argument = node.args[0]
        if (
            module in HARDWARE_LOADER
            and node.func.id == "import_driver"
            and isinstance(argument, ast.Constant)
            and argument.value == HARDWARE_LOADER[module]
        ):
            allowed.add(node.func)
    if module == "smartfire.bus.spi":
        for loader in tree.body:
            if isinstance(loader, ast.FunctionDef) and loader.name == "import_driver":
                for node in ast.walk(loader):
                    if (
                        isinstance(node, ast.Return)
                        and isinstance(call := node.value, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "__import__"
                        and not call.keywords
                        and len(call.args) == 1
                        and isinstance(call.args[0], ast.Name)
                        and call.args[0].id == "module"
                    ):
                        allowed.add(call.func)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in IMPORT_FUNCTIONS and node not in allowed:
            yield f"dynamic import reference: {node.id}"
        if isinstance(node, ast.Attribute) and node.attr in IMPORT_FUNCTIONS:
            yield f"dynamic import reference: {node.attr}"


def violations(source: str, module: str):
    """Return all forbidden smartfire dependencies for one module."""
    yield from (target for target in imports(source, module) if target.split(".")[0] == "smartfire_service")
    layer = module.split(".")[1]
    if layer not in ALLOWED:
        return
    yield from dynamic_imports(source, module)
    for target in imports(source, module):
        parts = target.split(".")
        gpio_loader = (target, module) == ("smartfire.bus.spi.import_driver", "smartfire.bus.gpio")
        if parts[0] in {"importlib", "builtins"} or (parts[-1] in IMPORT_FUNCTIONS and not gpio_loader):
            yield target
        if parts[0] != "smartfire" or len(parts) < 2:
            continue
        destination = parts[1]
        if destination != layer and destination not in ALLOWED[layer]:
            yield target


@pytest.mark.parametrize("path", sorted(SOURCE.rglob("*.py")), ids=lambda path: str(path.relative_to(SOURCE)))
def test_import_direction(path):
    parts = path.relative_to(SOURCE.parent).with_suffix("").parts
    module = ".".join(parts)
    assert not list(violations(path.read_text(), module))


@pytest.mark.parametrize(
    "source",
    [
        "import smartfire.bringup.rig",
        "from smartfire import bringup",
        "from ..bringup import rig",
        "def lazy():\n    from .. import bringup",
        "def lazy():\n    __import__('smartfire.bringup.rig')",
        "importlib.import_module('smartfire.bringup.rig')",
        "from importlib import import_module as load\nload('smartfire.bringup.rig')",
        "import importlib as lib\nlib.import_module('..bringup.rig', __package__)",
        "__import__(name='smartfire.bringup.rig')",
        "__import__('.bringup', globals(), locals(), (), 2)",
        "__import__('.'.join(('smartfire', 'bringup', 'rig')))",
        "load = __import__\nload(module_name())",
        "from smartfire.bus.spi import import_driver as load\nload(name, package)",
    ],
)
def test_import_guard_detects_absolute_relative_and_package_imports(source):
    assert list(violations(source, "smartfire.cc1101.driver"))


def test_only_known_hardware_loaders_are_allowed():
    assert not list(violations('import_driver("gpiod", "python3-libgpiod")', "smartfire.bus.gpio"))
    assert list(violations('import_driver("spidev", "python3-spidev")', "smartfire.bus.gpio"))
    assert list(violations("__import__(module)", "smartfire.bus.spi"))


@pytest.mark.parametrize(
    "module",
    [
        "stages.stage4_listen",
        "stages.stage5_learn",
        "stages.stage6_replay",
        "stages.stage7_adjustment",
        "stages.stage7_command",
        "command",
        "flame_test",
        "shared",
    ],
)
def test_application_stages_use_fireplace_adapter(module):
    path = SOURCE.joinpath("bringup", *module.split(".")).with_suffix(".py")
    imported = list(imports(path.read_text(), f"smartfire.bringup.{module}"))
    assert not any(name.startswith(("smartfire.cc1101", "smartfire.bus")) for name in imported)
    tree = ast.parse(path.read_text())
    assert not any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "radio"
        for node in ast.walk(tree)
    )


def test_monitor_does_not_import_chip_or_protocol_codec():
    imported = list(imports((SOURCE / "bringup/monitor.py").read_text(), "smartfire.bringup.monitor"))
    assert not any(
        name.startswith(("smartfire.cc1101", "smartfire.bus", "smartfire.proflame2.codec")) for name in imported
    )


def test_chip_fifo_profile_is_built_only_by_validated_tuning():
    for path in SOURCE.rglob("*.py"):
        if path.relative_to(SOURCE).as_posix() in {"cc1101/settings.py", "radio/tuning.py"}:
            continue
        tree = ast.parse(path.read_text())
        assert not any(
            (isinstance(node, ast.alias) and node.name == "build_fifo_profile")
            or (isinstance(node, ast.Attribute) and node.attr == "build_fifo_profile")
            for node in ast.walk(tree)
        ), path


def test_old_modules_are_removed():
    for name in ("protocol", "diag", "cli.py", "monitor.py", "radio/cc1101.py", "radio/profiles.py", "radio/regs.py"):
        path = SOURCE / name
        assert not path.is_file()
        assert not path.exists() or not list(path.rglob("*.py"))


@pytest.mark.parametrize("path", sorted((SOURCE / "proflame2").glob("*.py")))
def test_protocol_bit_manipulation_is_centralized(path):
    if path.name in {"layout.py", "codec.py"}:
        return
    forbidden = (ast.LShift, ast.RShift, ast.BitAnd, ast.BitXor, ast.Invert)
    assert not any(isinstance(node, forbidden) for node in ast.walk(ast.parse(path.read_text())))


def service_violations(source: str, module: str):
    facade = {"smartfire", *(f"smartfire.{name}" for name in smartfire.__all__)}
    client = module == "smartfire_service.ctl" or module.startswith("smartfire_service.web.")
    pure = module.startswith("smartfire_service.policy.")
    yield from dynamic_imports(source, module)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names if alias.name.split(".")[0] == "smartfire")
    for target in imports(source, module):
        root = target.split(".")[0]
        if root in {"importlib", "builtins"}:
            yield target
        if root == "smartfire" and (client or target not in facade):
            yield target
        if client and (target == "smartfire_service.daemon" or target.startswith("smartfire_service.daemon.")):
            yield target
        if pure and target not in PURE_IMPORTS and not target.startswith("smartfire_service.policy."):
            yield target


@pytest.mark.parametrize("path", sorted(SERVICE.rglob("*.py")), ids=lambda path: str(path.relative_to(SERVICE)))
def test_service_boundaries(path):
    module = ".".join(path.relative_to(SERVICE.parent).with_suffix("").parts)
    assert not list(service_violations(path.read_text(), module))


@pytest.mark.parametrize(
    ("module", "source"),
    [
        ("smartfire_service.daemon.server", "from smartfire import fireplace"),
        ("smartfire_service.daemon.server", "from smartfire.config import Config"),
        ("smartfire_service.daemon.server", "import smartfire\nsmartfire.fireplace"),
        ("smartfire_service.daemon.server", "import smartfire as driver\ndriver.Fireplace"),
        ("smartfire_service.daemon.server", "from smartfire import *"),
        ("smartfire_service.ctl", "import smartfire"),
        ("smartfire_service.ctl", "from . import daemon"),
        ("smartfire_service.web.server", "from ..daemon import Supervisor"),
        ("smartfire_service.policy.rules", "import time"),
        ("smartfire_service.policy.rules", "from pathlib import Path"),
        ("smartfire_service.policy.rules", "from smartfire import Fireplace"),
    ],
)
def test_service_guard_rejects_boundary_violations(module, source):
    assert list(service_violations(source, module))


def test_driver_guard_rejects_service_import():
    assert list(violations("from smartfire_service import policy", "smartfire.__init__"))
