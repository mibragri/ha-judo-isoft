"""The integration must import on a clean Home Assistant install."""

import ast
from fnmatch import fnmatch
import json
from pathlib import Path
import sys

from custom_components.judo import const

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


def test_modules_are_found_by_the_name_they_give_themselves() -> None:
    """JUDO's manual: "connectivity-" and the last five digits of the serial number.

    Home Assistant compares in lower case.
    """
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    (matcher,) = manifest["dhcp"]
    assert set(matcher) == {"hostname"}
    assert fnmatch("connectivity-12345", matcher["hostname"])
    assert not fnmatch("connectivity", matcher["hostname"])


def test_the_numbers_the_readme_promises() -> None:
    """Gap, interval, the most a counter can gain, and the factory settings."""
    readme = (COMPONENT.parent.parent / "README.md").read_text(encoding="utf-8")
    for number, text in {
        const.MIN_API_GAP: "**{:.0f} s apart**",
        const.DEFAULT_SCAN_INTERVAL / 60: "**Every {:.0f} minutes**",
        const.MAX_WATER_L_PER_S * 3.6: "({:.0f} m³/h for water",
        const.DEFAULT_USERNAME: "| `{}` | API user",
        const.DEFAULT_PASSWORD: "| `{}` | Default password",
    }.items():
        assert text.format(number) in readme


def test_only_modules_home_assistant_ships() -> None:
    """The manifest has no requirements, so only Home Assistant's own packages are used."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["requirements"] == []
    # yarl comes with aiohttp.
    assert _imported_modules() - set(sys.stdlib_module_names) == {
        "aiohttp",
        "homeassistant",
        "voluptuous",
        "yarl",
    }
