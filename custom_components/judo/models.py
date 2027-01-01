"""The softeners this integration reads, and what each family of them understands.

The meaning of a command depends on the device type, and on units that are no
softener reading one of the softener registers runs an action: on the ZEWA /
PROM-i-SAFE and the i-fill 5100 closes the valve, on the ZEWA / PROM-i-SAFE 5700
starts the vacation mode. Add a type here only if it is a softener.

Codes and commands are from JUDO's command lists (https://judo.eu, "JUDO REST API").
Types without a list of their own have the family in which JUDO's app shows them, and
so has 0x49: an early list called it an i-soft K SAFE+, the later ones give that 0x42.
"""

from dataclasses import dataclass

from .const import (
    CMD_REGENERATION_START,
    CMD_VACATION_START,
    CMD_VALVE_CLOSE,
    CMD_VALVE_OPEN,
    REG_DEVICE_NUMBER,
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


@dataclass(frozen=True, slots=True, kw_only=True)
class Family:
    """Units that share their commands and the layout of the answers."""

    commands: frozenset[str]
    # Device number and days of operation are stored big-endian.
    big_endian: bool = False
    salt_mass_bytes: int = 2
    # The counter that today's water is taken from (a name in coordinator.READINGS).
    day_source: str = "total"

    def serial_number(self, number: int) -> int:
        """The number printed on the unit.

        number is the register read little-endian on every unit, as the first
        versions did: entries, devices and entities are identified by it.
        """
        if not self.big_endian:
            return number
        return int.from_bytes(number.to_bytes(4, "little"), "big")


@dataclass(frozen=True, slots=True)
class Model:
    """A softener model. The name tells the family: entries store only the name."""

    name: str
    family: Family


_SOFTWELL_COMMANDS = frozenset(
    {
        REG_DEVICE_NUMBER,
        REG_SOFTWARE_VERSION,
        REG_INSTALLATION_DATE,
        REG_OPERATING_TIME,
        REG_SOFT_WATER,
        # Dropped from the later lists; a Softwell P answers it with 0.
        REG_TOTAL_WATER,
    }
)
_ISOFT_COMMANDS = _SOFTWELL_COMMANDS | {
    REG_TARGET_HARDNESS,
    REG_HARDNESS_UNIT,
    REG_SALT,
    REG_SALT_WARNING_DAYS,
    REG_SERVICE_CONTACT,
    CMD_REGENERATION_START,
}
# On an i-soft or i-soft K these only set and reset the leakage alarm.
_PRO_COMMANDS = _ISOFT_COMMANDS | {CMD_VALVE_CLOSE, CMD_VALVE_OPEN}

SOFTWELL = Family(commands=_SOFTWELL_COMMANDS, day_source="soft")
ISOFT = Family(commands=_ISOFT_COMMANDS)
SAFE = Family(commands=_PRO_COMMANDS | {CMD_VACATION_START})
PRO = Family(commands=_PRO_COMMANDS, big_endian=True)
PRO_XL = Family(commands=_PRO_COMMANDS, big_endian=True, salt_mass_bytes=4)

SOFTENERS = {
    0x32: Model("i-soft", ISOFT),
    0x33: Model("i-soft SAFE+", SAFE),
    0x34: Model("Softwell P", SOFTWELL),
    0x35: Model("Softwell S", SOFTWELL),
    0x36: Model("Softwell K", SOFTWELL),
    0x37: Model("i-soft TGA", ISOFT),
    0x38: Model("QuickSoft M", SOFTWELL),
    0x39: Model("QuickSoft P", SOFTWELL),
    0x42: Model("i-soft K SAFE+", SAFE),
    0x43: Model("i-soft K", ISOFT),
    0x46: Model("QuickSoft CD", SOFTWELL),
    0x47: Model("Softwell KP", SOFTWELL),
    0x48: Model("Softwell KS", SOFTWELL),
    0x49: Model("OptiLine Z", SOFTWELL),
    0x4A: Model("OptiLine E", SOFTWELL),
    0x4B: Model("i-soft Pro S", PRO),
    0x4C: Model("i-soft Pro L", PRO),
    0x4D: Model("QuickSoft MP", SOFTWELL),
    0x4E: Model("i-soft C SAFE", SAFE),
    0x4F: Model("i-soft C", ISOFT),
    0x50: Model("i-soft K", ISOFT),
    0x51: Model("i-soft K SAFE+", SAFE),
    0x52: Model("Softwell KP", SOFTWELL),
    0x53: Model("i-soft", ISOFT),
    0x54: Model("i-soft K", ISOFT),
    0x55: Model("i-soft TGA", ISOFT),
    0x56: Model("i-soft SAFE", SAFE),
    0x57: Model("i-soft SAFE+", SAFE),
    0x58: Model("i-soft Pro", PRO),
    0x59: Model("Softwell P", SOFTWELL),
    0x5A: Model("Softwell K", SOFTWELL),
    0x5B: Model("QuickSoft M", SOFTWELL),
    0x5C: Model("QuickSoft P", SOFTWELL),
    0x5D: Model("ScanSoft M", SOFTWELL),
    0x5E: Model("ScanSoft P", SOFTWELL),
    0x5F: Model("FineSky WHS C", SOFTWELL),
    0x60: Model("FineSky WHS P", SOFTWELL),
    0x61: Model("QuickSoft CD", SOFTWELL),
    0x62: Model("Softwell KP", SOFTWELL),
    0x63: Model("Softwell S", SOFTWELL),
    0x64: Model("Softwell KS", SOFTWELL),
    0x65: Model("OptiLine Z", SOFTWELL),
    0x66: Model("OptiLine E", SOFTWELL),
    0x67: Model("i-soft K SAFE+", SAFE),
    0x69: Model("i-soft Pro XL 140", PRO_XL),
    0x6A: Model("Aqua Tenera E", SOFTWELL),
    0x6B: Model("Aqua Tenera D", SOFTWELL),
    0x6C: Model("i-soft@home", ISOFT),
    0x6D: Model("HydroSoftConnect", SOFTWELL),
    0x6E: Model("i-soft Pro XL 70", PRO_XL),
}

# Units that are no softener. The names only tell the user why they are not read.
OTHER_TYPES = {
    0x3C: "i-fill",
    0x3D: "i-dos eco",
    0x41: "i-dos eco",
    0x44: "ZEWA / PROM-i-SAFE",
    0x68: "ZEWA / PROM-i-SAFE",
}


def type_text(code: int) -> str:
    """A device type as the user sees it, with its name if it is known."""
    name = OTHER_TYPES.get(code)
    return f"0x{code:02X} ({name})" if name else f"0x{code:02X}"


_BY_NAME = {model.name: model for model in SOFTENERS.values()}


def by_name(name: str | None) -> Model | None:
    """The model an entry or device was stored with; None if unknown."""
    return _BY_NAME.get(name) if name else None
