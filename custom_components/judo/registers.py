"""The registers of a softener and how their answers are read."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

from homeassistant.util import dt as dt_util

from .const import (
    REG_DEVICE_NUMBER,
    REG_DEVICE_TYPE,
    REG_HARDNESS_UNIT,
    REG_INSTALLATION_DATE,
    REG_OPERATING_TIME,
    REG_SALT,
    REG_SALT_WARNING_DAYS,
    REG_SERVICE_CONTACT,
    REG_SOFT_WATER,
    REG_SOFTWARE_VERSION,
    REG_TARGET_HARDNESS,
    REG_TOTAL_WATER,
)
from .models import Family


@dataclass(frozen=True, slots=True)
class Register[T]:
    """A read command.

    decode gets at least one byte and raises ValueError for what cannot be right.
    """

    command: str
    decode: Callable[[bytes, Family], T]


class Salt(NamedTuple):
    """What is left in the salt container."""

    mass_g: int
    range_days: int


def _check(raw: bytes, shortest: int, longest: int | None = None) -> None:
    if not shortest <= len(raw) <= (longest or shortest):
        raise ValueError(f"{len(raw)} bytes")


def _check_read(raw: bytes) -> None:
    """All ones is what a failing read returns."""
    if raw == b"\xff" * len(raw):
        raise ValueError("no value")


def _first_byte(raw: bytes, family: Family) -> int:
    return raw[0]


def _days(raw: bytes, family: Family) -> int:
    _check_read(raw)
    return raw[0]


def _four_bytes(raw: bytes, family: Family) -> int:
    _check(raw, 4)
    return int.from_bytes(raw, "little")


def _litres(raw: bytes, family: Family) -> int:
    """0 is a counter nobody uses, or a failing read."""
    litres = _four_bytes(raw, family)
    _check_read(raw)
    if not litres:
        raise ValueError("no counter reading")
    return litres


def _hardness(raw: bytes, family: Family) -> int:
    _check(raw, 1, 2)
    _check_read(raw)
    return int.from_bytes(raw, "little")


def _software_version(raw: bytes, family: Family) -> str:
    """Patch, minor, major. The patch is a letter, on an i-soft Pro a number."""
    _check(raw, 3)
    patch, minor, major = raw
    if family.big_endian:
        return f"{major}.{minor}.{patch}"
    letter = chr(patch)
    if not (letter.isascii() and letter.isalpha()):
        letter = ""
    return f"{major}.{minor:02d}{letter}"


def _installation_date(raw: bytes, family: Family) -> date | None:
    """None when it cannot be right, which is often the case."""
    _check(raw, 4)
    _check_read(raw)
    if raw == bytes(4):
        raise ValueError("no date")
    if family.big_endian:
        # Day, month, year; the year's byte order differs between units.
        years = (int.from_bytes(raw[2:], "big"), int.from_bytes(raw[2:], "little"))
        year = next((y for y in years if 2000 <= y <= 2099), 0)
        try:
            installed = date(year, raw[1], raw[0])
        except ValueError:
            return None
        tomorrow = dt_util.now().date() + timedelta(days=1)
        return installed if installed <= tomorrow else None
    at = datetime.fromtimestamp(int.from_bytes(raw, "big"), UTC)
    if at.year < 2000 or at > dt_util.utcnow() + timedelta(days=1):
        return None
    return dt_util.as_local(at).date()


def _operating_minutes(raw: bytes, family: Family) -> int:
    """Minutes, hours and two bytes of days."""
    _check(raw, 4)
    minutes, hours = raw[:2]
    if minutes > 59 or hours > 23:
        raise ValueError("no time")
    days = int.from_bytes(raw[2:], "big" if family.big_endian else "little")
    return days * 1440 + hours * 60 + minutes


def _salt(raw: bytes, family: Family) -> Salt:
    size = family.salt_mass_bytes
    _check(raw, size + 2, len(raw))
    _check_read(raw)
    return Salt(
        int.from_bytes(raw[:size], "little"),
        int.from_bytes(raw[size : size + 2], "little"),
    )


def _service_contact(raw: bytes, family: Family) -> str | None:
    # Unset characters are 0xFF or 0x00. Strip them before decoding
    # ("replace" would turn 0xFF into U+FFFD).
    text = raw.rstrip(b"\x00\xff ").decode("ascii", errors="replace")
    return text or None


DEVICE_TYPE = Register(REG_DEVICE_TYPE, _first_byte)
DEVICE_NUMBER = Register(REG_DEVICE_NUMBER, _four_bytes)
SOFTWARE_VERSION = Register(REG_SOFTWARE_VERSION, _software_version)
INSTALLATION_DATE = Register(REG_INSTALLATION_DATE, _installation_date)
OPERATING_MINUTES = Register(REG_OPERATING_TIME, _operating_minutes)
# In the unit that HARDNESS_UNIT names, see hardness_dh.
TARGET_HARDNESS = Register(REG_TARGET_HARDNESS, _hardness)
HARDNESS_UNIT = Register(REG_HARDNESS_UNIT, _first_byte)
SALT = Register(REG_SALT, _salt)
SALT_WARNING_DAYS = Register(REG_SALT_WARNING_DAYS, _days)
SERVICE_CONTACT = Register(REG_SERVICE_CONTACT, _service_contact)
TOTAL_WATER = Register(REG_TOTAL_WATER, _litres)
SOFT_WATER = Register(REG_SOFT_WATER, _litres)

# What 1 °dH is in the unit set on the device (HARDNESS_UNIT): °dH, °e, °fH, gpg,
# ppm, tenths of mmol/l, tenths of mval/l. Factors from JUDO's app; only °dH is
# confirmed on a unit. JUDO's list has °fH in tenths too where it is written in two
# bytes; nobody has reported such an answer.
_PER_DEGREE = (1, 1.2522, 1.7848, 1.0426, 17.8, 1.78, 3.566)


def hardness_dh(value: int, unit: int | None) -> int | None:
    """A hardness in °dH; None for a unit nobody has documented.

    Without an answer to HARDNESS_UNIT (None) the value is taken as °dH.
    """
    if unit is None:
        return value
    if unit >= len(_PER_DEGREE):
        return None
    return round(value / _PER_DEGREE[unit])
