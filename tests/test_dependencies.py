"""The integration must import on a clean Home Assistant install."""

import ast
import json
from pathlib import Path

COMPONENT = Path(__file__).parent.parent / "custom_components" / "judo"


class _Imports(ast.NodeVisitor):
    """Collects the top-level names of runtime imports."""

    def __init__(self) -> None:
        self.names: set[str] = set()

    def visit_If(self, node: ast.If) -> None:
        """Imports under `if TYPE_CHECKING:` never run; only its else branch does."""
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        """Plain imports: import x.y."""
        self.names |= {alias.name.split(".")[0] for alias in node.names}

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """From-imports; relative ones are the integration's own."""
        if node.level == 0 and node.module:
            self.names.add(node.module.split(".")[0])


def _imported_modules() -> set[str]:
    """Top-level names of every module the integration imports at runtime."""
    visitor = _Imports()
    for path in COMPONENT.glob("*.py"):
        visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
    return visitor.names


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
        "decimal",
        "hashlib",
        "homeassistant",
        "logging",
        "time",
        "typing",
        "voluptuous",
    }
