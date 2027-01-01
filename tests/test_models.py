"""Tests for the model table.

Type codes and families come from JUDO's command lists (2023-06, 2024-09, 2025-01 and
the current one) and, for units without a published list, from the device list of
JUDO's own web app.
"""

import pytest

from custom_components.judo import models
from custom_components.judo.const import (
    CMD_REGENERATION_START,
    CMD_VACATION_START,
    CMD_VALVE_CLOSE,
    CMD_VALVE_OPEN,
    REG_SALT,
    REG_TARGET_HARDNESS,
)
from custom_components.judo.models import (
    ISOFT,
    OTHER_TYPES,
    PRO,
    PRO_XL,
    SAFE,
    SOFTENERS,
    SOFTWELL,
    Family,
)


@pytest.mark.parametrize(
    ("family", "codes"),
    [
        (SAFE, [0x33, 0x42, 0x4E, 0x51, 0x56, 0x57, 0x67]),
        (ISOFT, [0x32, 0x37, 0x43, 0x4F, 0x50, 0x53, 0x54, 0x55, 0x6C]),
        (PRO, [0x4B, 0x4C, 0x58]),
        (PRO_XL, [0x69, 0x6E]),
        (
            SOFTWELL,
            [
                *(0x34, 0x35, 0x36, 0x47, 0x48, 0x52, 0x59, 0x5A, 0x62, 0x63, 0x64),
                # Shown in the Softwell view of JUDO's app, without a list.
                *(0x38, 0x39, 0x46, 0x49, 0x4A, 0x4D, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F),
                *(0x60, 0x61, 0x65, 0x66, 0x6A, 0x6B, 0x6D),
            ],
        ),
    ],
)
def test_every_type_belongs_to_its_family(family: Family, codes: list[int]) -> None:
    """The family decides which commands are sent and how answers are read."""
    assert {code for code, model in SOFTENERS.items() if model.family is family} == set(
        codes
    )


@pytest.mark.parametrize(
    ("code", "name"),
    [
        (0x42, "i-soft K SAFE+"),
        (0x43, "i-soft K"),
        (0x49, "OptiLine Z"),
        (0x5D, "ScanSoft M"),
        (0x5E, "ScanSoft P"),
        (0x5F, "FineSky WHS C"),
        (0x60, "FineSky WHS P"),
        (0x6C, "i-soft@home"),
        (0x6D, "HydroSoftConnect"),
    ],
)
def test_names(code: int, name: str) -> None:
    """The names of JUDO's app, also for the types earlier versions refused."""
    assert SOFTENERS[code].name == name


def test_units_that_are_no_softener_are_never_softeners() -> None:
    """On these, reading a softener register can close the valve."""
    assert set(OTHER_TYPES) == {0x3C, 0x3D, 0x41, 0x44, 0x68}
    assert not set(OTHER_TYPES) & set(SOFTENERS)


def test_a_stored_model_name_tells_the_family() -> None:
    """The entry stores the name only: it must not be ambiguous."""
    for model in SOFTENERS.values():
        assert models.by_name(model.name) == model
    assert models.by_name("Connectivity module") is None
    assert models.by_name(None) is None


# What 0.3.4 stored in entries and in the device registry.
STORED = """
Aqua Tenera D
Aqua Tenera E
OptiLine E
OptiLine Z
QuickSoft CD
QuickSoft M
QuickSoft MP
QuickSoft P
Softwell K
Softwell KP
Softwell KS
Softwell P
Softwell S
i-soft
i-soft C
i-soft C SAFE
i-soft K
i-soft K SAFE+
i-soft Pro
i-soft Pro L
i-soft Pro S
i-soft Pro XL 140
i-soft Pro XL 70
i-soft SAFE
i-soft SAFE+
i-soft TGA
"""


@pytest.mark.parametrize("name", STORED.strip().splitlines())
def test_the_names_of_earlier_versions_are_still_known(name: str) -> None:
    """After the update an entry has its buttons before the module answers."""
    assert models.by_name(name) is not None


@pytest.mark.parametrize(
    ("command", "families"),
    [
        (CMD_VALVE_CLOSE, {SAFE, PRO, PRO_XL}),
        (CMD_VALVE_OPEN, {SAFE, PRO, PRO_XL}),
        # An i-soft Pro wants flags and a duration with it.
        (CMD_VACATION_START, {SAFE}),
        (CMD_REGENERATION_START, {SAFE, ISOFT, PRO, PRO_XL}),
        (REG_TARGET_HARDNESS, {SAFE, ISOFT, PRO, PRO_XL}),
        (REG_SALT, {SAFE, ISOFT, PRO, PRO_XL}),
    ],
)
def test_commands_by_family(command: str, families: set[Family]) -> None:
    """Only commands JUDO lists for the family are sent."""
    assert {
        family
        for family in (SAFE, ISOFT, PRO, PRO_XL, SOFTWELL)
        if command in family.commands
    } == families


def test_softwell_knows_the_documented_registers_only() -> None:
    """JUDO's list for it has no salt, hardness, warning, contact or regeneration."""
    assert SOFTWELL.commands == {"0600", "0100", "0E00", "2500", "2800", "2900"}


@pytest.mark.parametrize(
    ("family", "register", "printed"),
    [
        (ISOFT, "64D90100", 121188),  # JUDO's example for the i-soft
        (PRO, "10D36F28", 282292008),  # JUDO's example for the i-soft Pro
        (PRO, "24146BA8", 605318056),  # recorded from an i-soft Pro
    ],
)
def test_serial_number(family: Family, register: str, printed: int) -> None:
    """A Pro stores the number the other way round; the id stays as it was."""
    identity = int.from_bytes(bytes.fromhex(register), "little")
    assert family.serial_number(identity) == printed
