"""Tests for reading the registers.

The answers are examples from JUDO's command lists, or recorded from real units by
stephanseitz/judo_rest_api; where a value is made up, the comment says so.
"""

from datetime import date
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo import registers as reg
from custom_components.judo.models import ISOFT, PRO, PRO_XL, SAFE, SOFTWELL, Family


@pytest.mark.parametrize(
    ("register", "family", "answer", "value"),
    [
        (reg.DEVICE_TYPE, SAFE, "58", 0x58),
        (reg.DEVICE_TYPE, SAFE, "5800", 0x58),  # recorded from an i-soft Pro
        (reg.DEVICE_NUMBER, SAFE, "64D90100", 121188),
        (reg.SOFTWARE_VERSION, ISOFT, "6B1502", "2.21k"),
        (reg.SOFTWARE_VERSION, SAFE, "000104", "4.01"),  # as the unit displays it
        # Made up: only a letter is part of the version.
        (reg.SOFTWARE_VERSION, SAFE, "300104", "4.01"),
        (reg.SOFTWARE_VERSION, SAFE, "E40104", "4.01"),
        (reg.SOFTWARE_VERSION, PRO, "0C0001", "1.0.12"),
        (reg.SOFTWARE_VERSION, PRO, "110401", "1.4.17"),
        # 0x30 is a digit in ASCII: the family decides, not the byte.
        (reg.SOFTWARE_VERSION, PRO, "300502", "2.5.48"),
        (reg.INSTALLATION_DATE, SAFE, "6553F100", date(2023, 11, 14)),
        (reg.INSTALLATION_DATE, PRO, "0D0507E9", date(2025, 5, 13)),
        (reg.INSTALLATION_DATE, PRO_XL, "0D05E907", date(2025, 5, 13)),
        (reg.OPERATING_MINUTES, ISOFT, "060C7500", 117 * 1440 + 12 * 60 + 6),
        (reg.OPERATING_MINUTES, PRO, "0E150209", 521 * 1440 + 21 * 60 + 14),
        (reg.OPERATING_MINUTES, SAFE, "3B170000", 23 * 60 + 59),
        (reg.TARGET_HARDNESS, SAFE, "0600", 6),
        (reg.TARGET_HARDNESS, SAFE, "0B01", 267),
        (reg.TARGET_HARDNESS, SAFE, "0F", 15),  # made up: one byte would do
        (reg.HARDNESS_UNIT, SAFE, "00", 0),
        (reg.SALT, ISOFT, "F6541100", (21750, 17)),
        (reg.SALT, PRO, "F6541100", (21750, 17)),
        # Another client sees more bytes behind the four of a Pro.
        (reg.SALT, PRO, "F6541100FFFF", (21750, 17)),
        (reg.SALT, PRO_XL, "F7A302001700", (173047, 23)),
        (reg.SALT_WARNING_DAYS, SAFE, "14", 20),
        (
            reg.SERVICE_CONTACT,
            SAFE,
            "2B343920373139352036393235313720",
            "+49 7195 692517",
        ),
        (reg.SERVICE_CONTACT, SAFE, "4AE4FFFF", "J\ufffd"),  # made up, no ASCII
        (reg.SERVICE_CONTACT, SAFE, "FF" * 16, None),
        (reg.SERVICE_CONTACT, SAFE, "00" * 16, None),
        (reg.TOTAL_WATER, SAFE, "EC221000", 1057516),
        (reg.SOFT_WATER, SOFTWELL, "2EDC0000", 56366),
    ],
)
def test_documented_answers(
    register: reg.Register[Any], family: Family, answer: str, value: Any
) -> None:
    """Every register reads the way JUDO documents it for the family."""
    assert register.decode(bytes.fromhex(answer), family) == value


@pytest.mark.parametrize(
    ("register", "family", "answer"),
    [
        (reg.DEVICE_NUMBER, SAFE, "64D901"),
        (reg.DEVICE_NUMBER, SAFE, "64D9010000"),
        (reg.SOFTWARE_VERSION, SAFE, "0401"),
        (reg.SOFTWARE_VERSION, SAFE, "00010400"),
        (reg.INSTALLATION_DATE, SAFE, "6553F1"),
        (reg.OPERATING_MINUTES, SAFE, "0503"),
        (reg.OPERATING_MINUTES, SAFE, "060C750000"),
        (reg.TARGET_HARDNESS, SAFE, "060000"),
        (reg.SALT, SAFE, "A861"),
        (reg.SALT, PRO_XL, "F6541100"),
        (reg.TOTAL_WATER, SAFE, "EC2210"),
        (reg.SOFT_WATER, SAFE, "2EDC000000"),
    ],
)
def test_answers_of_a_wrong_length_are_refused(
    register: reg.Register[Any], family: Family, answer: str
) -> None:
    """A cut answer would otherwise become a plausible number."""
    with pytest.raises(ValueError, match="bytes"):
        register.decode(bytes.fromhex(answer), family)


@pytest.mark.parametrize("answer", ["00000000", "FFFFFFFF"])
@pytest.mark.parametrize(
    "register", [reg.TOTAL_WATER, reg.SOFT_WATER, reg.INSTALLATION_DATE]
)
@pytest.mark.parametrize("family", [SAFE, PRO])
def test_nothing_is_no_value(
    register: reg.Register[Any], family: Family, answer: str
) -> None:
    """What a failing read returns is asked again like any other failure."""
    with pytest.raises(ValueError, match="no "):
        register.decode(bytes.fromhex(answer), family)


@pytest.mark.parametrize(
    ("register", "family", "answer"),
    [
        (reg.TARGET_HARDNESS, SAFE, "FF"),
        (reg.TARGET_HARDNESS, SAFE, "FFFF"),
        (reg.SALT, SAFE, "FFFFFFFF"),
        (reg.SALT, PRO_XL, "FFFFFFFFFFFF"),
        (reg.SALT_WARNING_DAYS, SAFE, "FF"),
        (reg.OPERATING_MINUTES, SAFE, "FFFFFFFF"),
        (reg.OPERATING_MINUTES, SAFE, "3C0C7500"),  # minute 60
        (reg.OPERATING_MINUTES, SAFE, "06187500"),  # hour 24
    ],
)
def test_values_that_cannot_be_right_are_refused(
    register: reg.Register[Any], family: Family, answer: str
) -> None:
    """All ones is what a failing read returns: 65 kg of salt for 180 years."""
    with pytest.raises(ValueError, match="no "):
        register.decode(bytes.fromhex(answer), family)


@pytest.mark.parametrize(
    ("family", "answer"),
    [
        (SAFE, "00000001"),  # 1970
        (SAFE, "386D437F"),  # a second before 2000
        (SAFE, "FFFFFFFE"),
        (PRO, "00000001"),
        (PRO, "1F0207E9"),  # 31 February
    ],
)
def test_implausible_installation_dates_are_none(family: Family, answer: str) -> None:
    """The device's date is often not set; no date is better than a wrong one."""
    assert reg.INSTALLATION_DATE.decode(bytes.fromhex(answer), family) is None


def test_an_installation_date_ahead_of_time_is_none(
    freezer: FrozenDateTimeFactory,
) -> None:
    """A day of clock difference is fine, more is not."""
    freezer.move_to("2026-10-12 12:00:00+00:00")
    decode = reg.INSTALLATION_DATE.decode
    at = 1791806400  # 2026-10-12 12:00 UTC
    assert decode((at + 86000).to_bytes(4, "big"), SAFE) == date(2026, 10, 13)
    assert decode((at + 87000).to_bytes(4, "big"), SAFE) is None
    assert decode(bytes([13, 10]) + (2026).to_bytes(2, "big"), PRO) == date(
        2026, 10, 13
    )
    assert decode(bytes([14, 10]) + (2026).to_bytes(2, "big"), PRO) is None


@pytest.mark.parametrize(
    ("value", "unit", "degrees"),
    [
        (15, 0, 15),
        (15, None, 15),  # a unit that does not answer 2300
        # 15 °dH in the units of JUDO's app, whose factors these are.
        (19, 1, 15),
        (27, 2, 15),
        (16, 3, 15),
        (267, 4, 15),
        (27, 5, 15),
        (53, 6, 15),
        # Far enough from 1 to tell similar factors apart.
        (376, 1, 300),
        (535, 2, 300),
        (313, 3, 300),
        (5340, 4, 300),
        (534, 5, 300),
        (1070, 6, 300),
        (15, 7, None),
        (15, 0xFF, None),
    ],
)
def test_hardness_is_always_shown_in_degrees(
    value: int, unit: int | None, degrees: int | None
) -> None:
    """The statistics stay in °dH whatever unit is set on the device."""
    assert reg.hardness_dh(value, unit) == degrees
