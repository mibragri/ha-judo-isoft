"""strings.json is the source; the translations must match it (J15)."""

import json
from pathlib import Path
import re

from custom_components.judo.button import BUTTONS
from custom_components.judo.const import STATUS_OPTIONS
from custom_components.judo.sensor import (
    CLOUD_SENSORS,
    DEVICE_DATE,
    OWN_DATE_SENSORS,
    SENSORS,
)
from homeassistant.components.sensor import SensorDeviceClass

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


def _placeholders(data: dict, prefix: str = "") -> dict[str, set[str]]:
    """The {placeholders} of every text."""
    found = {}
    for key, value in data.items():
        path = f"{prefix}/{key}"
        if isinstance(value, dict):
            found |= _placeholders(value, path)
        else:
            found[path] = set(re.findall(r"{(\w+)}", value))
    return found


def test_german_has_the_same_placeholders() -> None:
    """A missing one hides the cause, an unknown one breaks the text."""
    texts = [
        json.loads((COMPONENT / name).read_text(encoding="utf-8"))
        for name in ("strings.json", "translations/de.json")
    ]
    assert _placeholders(texts[0]) == _placeholders(texts[1])


def test_every_entity_has_a_name_and_an_icon() -> None:
    """Its own icon, or that of its device class."""
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
    entities = {
        "sensor": (*SENSORS, DEVICE_DATE, *OWN_DATE_SENSORS, *CLOUD_SENSORS),
        "button": BUTTONS,
    }
    for platform, descriptions in entities.items():
        named = strings["entity"][platform]
        assert {desc.translation_key for desc in descriptions} == set(named)
        for desc in descriptions:
            own = icons["entity"].get(platform, {}).get(desc.translation_key)
            # A state of an enumeration says nothing about the kind of value.
            by_class = desc.device_class not in (None, SensorDeviceClass.ENUM)
            assert own or by_class, desc.key


def test_every_message_of_the_code_has_a_text() -> None:
    """And there is no text for a message that no longer exists."""
    code = "".join(path.read_text(encoding="utf-8") for path in COMPONENT.glob("*.py"))
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    texts = (
        *strings["exceptions"],
        *strings["issues"],
        *strings["config"]["error"],
        *strings["config"]["abort"],
        *strings["options"]["error"],
    )
    for key in texts:
        # Home Assistant itself aborts with already_in_progress and the like.
        assert f'"{key}"' in code, key
    used = re.findall(
        r'(?:_FormError|_user_error|_refuse|translation_key=|reason=)\(?\s*"(\w+)"',
        code,
    )
    entities = {key for group in strings["entity"].values() for key in group}
    assert set(used) <= {*texts, *entities}


def test_german_names_of_what_switches_the_water() -> None:
    """Mixed up, they would do the opposite of what they say."""
    german = json.loads(
        (COMPONENT / "translations" / "de.json").read_text(encoding="utf-8")
    )
    assert {k: v["name"] for k, v in german["entity"]["button"].items()} == {
        "regeneration": "Regeneration starten",
        "leakage_close": "Wasser absperren",
        "leakage_open": "Wasser freigeben",
        "vacation_start": "Urlaubsmodus starten",
    }
    assert german["entity"]["sensor"]["status"]["state"] == {
        "normal": "Normal",
        "regenerating": "Regeneration",
        "vacation": "Urlaubsmodus",
        "valve_locked": "Wasser abgesperrt",
        "leakage_alarm": "Leckagealarm",
    }


def test_every_status_has_a_text_and_an_icon() -> None:
    """A state without one is shown as its key."""
    strings = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
    status = strings["entity"]["sensor"]["status"]["state"]
    assert list(status) == STATUS_OPTIONS
    assert set(icons["entity"]["sensor"]["status"]["state"]) == (
        set(STATUS_OPTIONS) - {"normal"}
    )
