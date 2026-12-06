"""strings.json is the source; the translations must match it (J15)."""

import json
from pathlib import Path

COMPONENT = Path(__file__).parent.parent / "custom_components" / "judo"


def _paths(data: dict, prefix: str = "") -> set[str]:
    """All key paths of a nested dict."""
    paths = set()
    for key, value in data.items():
        path = f"{prefix}/{key}"
        paths |= _paths(value, path) if isinstance(value, dict) else {path}
    return paths


def test_english_is_a_copy_of_strings() -> None:
    """translations/en.json is byte-identical to strings.json."""
    strings = (COMPONENT / "strings.json").read_bytes()
    assert (COMPONENT / "translations" / "en.json").read_bytes() == strings


def test_german_has_every_key() -> None:
    """de.json translates exactly the keys of strings.json."""
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    german = json.loads(
        (COMPONENT / "translations" / "de.json").read_text(encoding="utf-8")
    )
    assert _paths(german) == _paths(strings)
