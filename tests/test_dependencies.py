"""The integration must import on a clean Home Assistant install."""

import ast
import json
from pathlib import Path

COMPONENT = Path(__file__).parent.parent / "custom_components" / "judo"


def _imported_modules() -> set[str]:
    """Top-level names of every module the integration imports."""
    names = set()
    for path in COMPONENT.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names


def test_no_async_timeout() -> None:
    """async_timeout is not a dependency of Home Assistant (J4)."""
    assert "async_timeout" not in _imported_modules()


def test_only_modules_home_assistant_ships() -> None:
    """The manifest has no requirements, so only Home Assistant's own packages are used."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["requirements"] == []
    assert _imported_modules() <= {
        "aiohttp",
        "asyncio",
        "base64",
        "collections",
        "dataclasses",
        "datetime",
        "hashlib",
        "homeassistant",
        "logging",
        "time",
        "typing",
        "voluptuous",
    }
