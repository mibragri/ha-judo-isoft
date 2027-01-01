"""Tests for setup, unload, device identity and the migration of 0.2.x entries."""

from types import SimpleNamespace
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest

from custom_components.judo import _migrate_device, async_migrate_entry
from custom_components.judo.const import CONF_COMMISSIONING_DATE, DOMAIN
from custom_components.judo.coordinator import entry_device
from custom_components.judo.models import SOFTENERS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .conftest import (
    DEVICE_NUMBER,
    FakeJudo,
    default_registers,
    make_entry,
    next_cycle,
    setup_entry,
    state,
)
from .harness import MockConfigEntry

LEGACY = (DOMAIN, "judo")
KEYS = ("total_water", "daily_water", "connectivity")
PLATFORM = {"connectivity": "binary_sensor"}


def _device(hass: HomeAssistant, entry: MockConfigEntry, identifier: tuple[str, str]):
    """The entry's device with the identifier."""
    return entry_device(dr.async_get(hass), identifier, entry.entry_id)


def _register_legacy(
    hass: HomeAssistant, entry: MockConfigEntry, name: str = "JUDO i-soft"
) -> dict[str, er.RegistryEntry]:
    """Device and entities as 0.2.9 left them in the registries."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={LEGACY},
        manufacturer="JUDO Wasseraufbereitung",
        model="Connectivity module",
        name=name,
    )
    ent_reg = er.async_get(hass)
    return {
        key: ent_reg.async_get_or_create(
            PLATFORM.get(key, "sensor"),
            DOMAIN,
            f"{entry.entry_id}_{key}",
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=f"{name}_{key}",
        )
        for key in KEYS
    }


async def test_device_is_identified_before_the_first_refresh(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The device number from the unique id identifies the device (J6)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert device is not None
    assert device.serial_number == DEVICE_NUMBER
    assert device.model == "i-soft K"
    assert device.name == "JUDO i-soft K"
    assert device.sw_version == "4.01"
    assert _device(hass, entry, LEGACY) is None


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("answer", ["", "zz", "FF0001"])
async def test_device_info_is_read_again_until_it_succeeds(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory, answer: str
) -> None:
    """A failed read of version and date is repeated in the next cycle (J6)."""
    judo.registers |= {"0100": answer, "0E00": answer}
    entry = make_entry()
    await setup_entry(hass, entry)
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert device.sw_version is None
    judo.registers |= {"0100": "000105", "0E00": "6553F100"}
    await next_cycle(hass, freezer)
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert device.sw_version == "5.01"
    assert state(hass, entry, "sensor", "installation_date").state == "2023-11-14"


async def test_a_firmware_update_reaches_the_device(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The version is read hourly, and known again right after a restart (A10)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    judo.registers["0100"] = "000204"
    for _ in range(12):
        await next_cycle(hass, freezer)
    assert _device(hass, entry, (DOMAIN, DEVICE_NUMBER)).sw_version == "4.02"
    judo.broken |= set(default_registers())
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _device(hass, entry, (DOMAIN, DEVICE_NUMBER)).sw_version == "4.02"


async def test_the_serial_number_of_an_i_soft_pro(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Shown as printed on the unit; the identifier stays what it always was."""
    judo.registers |= {"FF00": "58", "0600": "10D36F28"}
    number = str(int.from_bytes(bytes.fromhex("10D36F28"), "little"))
    entry = make_entry(unique_id=f"judo-{number}")
    await setup_entry(hass, entry)
    device = _device(hass, entry, (DOMAIN, number))
    assert device.serial_number == "282292008"


async def test_entry_without_unique_id_uses_its_entry_id(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Entries without a unique id still get a device of their own.

    The entry id is no serial number and is not shown as one (J3-15).
    """
    entry = make_entry(unique_id=None)
    await setup_entry(hass, entry)
    device = _device(hass, entry, (DOMAIN, entry.entry_id))
    assert device is not None
    assert device.serial_number is None


async def test_module_down_at_boot_still_loads(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The entry loads, Connected is off, the model follows the first answer (I2)."""
    entry = make_entry(minor_version=2)
    for register in default_registers():
        judo.broken.add(register)
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert state(hass, entry, "binary_sensor", "connectivity").state == "off"
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert (device.model, device.name) == (None, "JUDO")

    judo.broken.clear()
    await next_cycle(hass, freezer)
    assert state(hass, entry, "binary_sensor", "connectivity").state == "on"
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert (device.model, device.name) == ("i-soft K", "JUDO i-soft K")
    reads = len(judo.reads)
    await next_cycle(hass, freezer)
    assert "FF00" not in judo.reads[reads:]


async def test_model_comes_from_the_entry_or_the_registry(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A known model names the device before the module answers (I2)."""
    judo.broken.add("FF00")
    entry = make_entry(data={"model": "Softwell P"})
    await setup_entry(hass, entry)
    assert _device(hass, entry, (DOMAIN, DEVICE_NUMBER)).name == "JUDO Softwell P"

    other = make_entry(unique_id="judo-555")
    other.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={(DOMAIN, "555")},
        model="i-soft",
    )
    await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert other.runtime_data.unit.model == SOFTENERS[0x32]


async def test_legacy_model_placeholder_is_not_a_model(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """0.2.x stored "Connectivity module" for every device; it is read again."""
    judo.broken.add("FF00")
    entry = make_entry(minor_version=1)
    entry.add_to_hass(hass)
    _register_legacy(hass, entry)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.unit.model is None


async def test_unload(hass: HomeAssistant, judo: FakeJudo) -> None:
    """The entry unloads cleanly."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


# --- migration of entries created by 0.2.x -------------------------------------


async def test_migration_renames_the_legacy_device_in_place(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The usual upgrade: same device, same entities, new identifier (J6)."""
    entry = make_entry(minor_version=1)
    entry.add_to_hass(hass)
    before = _register_legacy(hass, entry)
    legacy_id = before["total_water"].device_id
    area = ar.async_get(hass).async_create("Utility room").id
    dr.async_get(hass).async_update_device(legacy_id, area_id=area)

    await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (1, 2)
    device = _device(hass, entry, (DOMAIN, DEVICE_NUMBER))
    assert device.id == legacy_id
    assert device.area_id == area
    assert _device(hass, entry, LEGACY) is None
    ent_reg = er.async_get(hass)
    for old in before.values():
        new = ent_reg.async_get(old.entity_id)
        assert new.unique_id == old.unique_id
        assert new.device_id == legacy_id
    assert hass.states.get(before["total_water"].entity_id) is not None
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1


async def test_migration_of_two_installations(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Each installation's legacy device gets that installation's number (J6)."""
    first = make_entry(minor_version=1)
    second = make_entry(minor_version=1, unique_id="judo-555")
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    first_entities = _register_legacy(hass, first)
    second_entities = _register_legacy(hass, second)
    assert await async_migrate_entry(hass, first)
    assert await async_migrate_entry(hass, second)
    ent_reg = er.async_get(hass)
    for entry, entities, number in (
        (first, first_entities, DEVICE_NUMBER),
        (second, second_entities, "555"),
    ):
        device = _device(hass, entry, (DOMAIN, number))
        for old in entities.values():
            assert ent_reg.async_get(old.entity_id).device_id == device.id


async def test_migration_moves_entities_to_an_existing_device(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A device with the device number already exists (very early versions).

    The legacy device is removed with the current API, without a deprecation
    warning (D1).
    """
    entry = make_entry(minor_version=1)
    entry.add_to_hass(hass)
    entities = _register_legacy(hass, entry)
    legacy_id = entities["total_water"].device_id
    er.async_get(hass).async_update_entity(
        entities["total_water"].entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    existing = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, DEVICE_NUMBER)}
    )
    assert await async_migrate_entry(hass, entry)
    assert _device(hass, entry, LEGACY) is None
    assert dr.async_get(hass).async_get(legacy_id) is None
    for old in entities.values():
        assert er.async_get(hass).async_get(old.entity_id).device_id == existing.id
    assert "async_update_device" not in caplog.text
    assert "will stop working" not in caplog.text


async def test_migration_without_a_legacy_device(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Nothing to move: only the version changes."""
    entry = make_entry(minor_version=1)
    await setup_entry(hass, entry)
    assert entry.minor_version == 2


async def test_entry_from_a_newer_version_is_not_loaded(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A downgrade leaves the newer entry alone instead of breaking it."""
    entry = make_entry(version=2)
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


# --- the same migration on Home Assistant before 2026.8 -------------------------
# There a device could belong to several config entries and identifiers were
# global. FakeOldRegistry implements the part of that API the migration uses.


class FakeOldRegistry:
    """Device registry API of Home Assistant before 2026.8.

    Device ids are those of real devices, so the entity registry accepts them.
    """

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        """Start empty."""
        self.devices: dict[str, SimpleNamespace] = {}
        self._real = dr.async_get(hass)
        self._entry = entry

    def add(self, entry_ids: set[str], identifier: tuple[str, str], **kw: Any):
        """Register a device."""
        real = self._real.async_get_or_create(
            config_entry_id=self._entry.entry_id,
            identifiers={(DOMAIN, f"real-{len(self.devices)}")},
        )
        device = SimpleNamespace(
            id=real.id,
            identifiers={identifier},
            config_entries=set(entry_ids),
            manufacturer=kw.get("manufacturer"),
            model=kw.get("model"),
            name=kw.get("name"),
            area_id=kw.get("area_id"),
            name_by_user=kw.get("name_by_user"),
            labels=set(kw.get("labels", ())),
        )
        self.devices[device.id] = device
        return device

    def async_get_device(self, identifiers: set[tuple[str, str]]):
        """Global lookup by identifier."""
        return next(
            (d for d in self.devices.values() if d.identifiers & identifiers), None
        )

    def async_get_or_create(self, *, config_entry_id: str, identifiers, **kw: Any):
        """Create a device (the migration only creates new ones)."""
        return self.add({config_entry_id}, next(iter(identifiers)), **kw)

    def async_update_device(
        self,
        device_id: str,
        *,
        new_identifiers=None,
        remove_config_entry_id=None,
        **fields: Any,
    ) -> None:
        """Update the fields the migration touches."""
        device = self.devices[device_id]
        if new_identifiers is not None:
            device.identifiers = new_identifiers
        for name, value in fields.items():
            setattr(device, name, value)
        if remove_config_entry_id is not None:
            device.config_entries.discard(remove_config_entry_id)
            if not device.config_entries:
                del self.devices[device_id]


def _old_entities(
    hass: HomeAssistant, entry: MockConfigEntry, device_id: str
) -> list[str]:
    """Entities of the entry on the legacy device."""
    ent_reg = er.async_get(hass)
    return [
        ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            config_entry=entry,
            device_id=device_id,
        ).entity_id
        for key in KEYS
    ]


async def test_old_registry_splits_a_shared_legacy_device(
    hass: HomeAssistant,
) -> None:
    """Two installations shared one legacy device; each gets its own (J6)."""
    first = make_entry(minor_version=1)
    second = make_entry(minor_version=1, unique_id="judo-555")
    first.add_to_hass(hass)
    second.add_to_hass(hass)
    registry = FakeOldRegistry(hass, first)
    legacy = registry.add(
        {first.entry_id, second.entry_id},
        LEGACY,
        name="JUDO i-soft",
        area_id="cellar",
        name_by_user="Softener",
        labels={"water"},
    )
    first_ids = _old_entities(hass, first, legacy.id)
    second_ids = _old_entities(hass, second, legacy.id)
    _migrate_device(hass, first, registry)
    own = registry.async_get_device({(DOMAIN, DEVICE_NUMBER)})
    assert (own.name, own.area_id, own.name_by_user, own.labels) == (
        "JUDO i-soft",
        "cellar",
        "Softener",
        {"water"},
    )
    assert legacy.config_entries == {second.entry_id}
    _migrate_device(hass, second, registry)
    ent_reg = er.async_get(hass)
    assert all(ent_reg.async_get(e).device_id == own.id for e in first_ids)
    # The legacy device now belongs to the second entry alone and is renamed.
    assert registry.async_get_device({(DOMAIN, "555")}) is legacy
    assert all(ent_reg.async_get(e).device_id == legacy.id for e in second_ids)
    assert registry.async_get_device({LEGACY}) is None


async def test_old_registry_renames_a_legacy_device_of_one_entry(
    hass: HomeAssistant,
) -> None:
    """Without sharing the device is renamed in place."""
    entry = make_entry(minor_version=1)
    entry.add_to_hass(hass)
    registry = FakeOldRegistry(hass, entry)
    legacy = registry.add({entry.entry_id}, LEGACY)
    _migrate_device(hass, entry, registry)
    assert legacy.identifiers == {(DOMAIN, DEVICE_NUMBER)}


async def test_old_registry_ignores_a_legacy_device_of_another_entry(
    hass: HomeAssistant,
) -> None:
    """The global lookup may find a legacy device that is not this entry's."""
    entry = make_entry(minor_version=1)
    entry.add_to_hass(hass)
    registry = FakeOldRegistry(hass, entry)
    legacy = registry.add({"other"}, LEGACY)
    _migrate_device(hass, entry, registry)
    assert legacy.identifiers == {LEGACY}


async def test_migration_moves_the_commissioning_date_to_the_options(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """0.2.8/0.2.9 kept the date in the entry data; it becomes an option."""
    entry = make_entry(minor_version=1, data={CONF_COMMISSIONING_DATE: "2024-03-01"})
    await setup_entry(hass, entry)
    assert CONF_COMMISSIONING_DATE not in entry.data
    assert entry.options == {CONF_COMMISSIONING_DATE: "2024-03-01"}
    assert state(hass, entry, "sensor", "installation_date").state == "2024-03-01"


async def test_migration_guards_for_direct_calls(hass: HomeAssistant) -> None:
    """Newer major versions are refused, current ones are left alone."""
    newer = make_entry(version=2)
    current = make_entry(minor_version=2, data={CONF_COMMISSIONING_DATE: "x"})
    newer.add_to_hass(hass)
    current.add_to_hass(hass)
    assert not await async_migrate_entry(hass, newer)
    assert await async_migrate_entry(hass, current)
    assert current.data[CONF_COMMISSIONING_DATE] == "x"


async def test_other_entry_updates_do_not_reload(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Only what the user entered reloads it, not the title or the model it read."""
    entry = make_entry()
    await setup_entry(hass, entry)
    assert entry.data["model"] == "i-soft K"
    loaded = entry.runtime_data
    hass.config_entries.async_update_entry(entry, title="Softener")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data is loaded
    hass.config_entries.async_update_entry(entry, data={**entry.data, "password": "x"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data is not loaded
