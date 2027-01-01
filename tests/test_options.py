"""Tests for the options (commissioning date)."""

from freezegun.api import FrozenDateTimeFactory

from custom_components.judo.const import CONF_COMMISSIONING_DATE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from .conftest import FakeJudo, entity_id, make_entry, setup_entry, state


async def test_setting_the_date_reloads_with_days_in_service(
    hass: HomeAssistant, judo: FakeJudo, freezer: FrozenDateTimeFactory
) -> None:
    """The date can be set later; the entry reloads and counts the days."""
    freezer.move_to("2026-10-12 12:00:00+00:00")
    entry = make_entry()
    await setup_entry(hass, entry)
    assert (
        er.async_get(hass).async_get_entity_id(
            "sensor", "judo", f"{entry.entry_id}_days_in_service"
        )
        is None
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_COMMISSIONING_DATE: "2026-10-02"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_COMMISSIONING_DATE: "2026-10-02"}
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, entry, "sensor", "days_in_service").state == "10"


async def test_clearing_the_date(hass: HomeAssistant, judo: FakeJudo) -> None:
    """An empty date removes the option and what it showed (A4).

    The device's own date is off again. That is also so when the user had it on
    before: nobody knows that any more.
    """
    entry = make_entry(options={CONF_COMMISSIONING_DATE: "2025-01-01"})
    await setup_entry(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    key = next(iter(schema))
    assert key.description == {"suggested_value": "2025-01-01"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.options == {}
    await hass.async_block_till_done(wait_background_tasks=True)
    ent_reg = er.async_get(hass)
    assert not ent_reg.async_get_entity_id(
        "sensor", "judo", f"{entry.entry_id}_days_in_service"
    )
    installed = ent_reg.async_get(entity_id(hass, entry, "sensor", "installation_date"))
    assert installed is not None
    assert installed.disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_a_date_ahead_is_refused(hass: HomeAssistant, judo: FakeJudo) -> None:
    """The form stays open with what was typed."""
    entry = make_entry(options={CONF_COMMISSIONING_DATE: "2025-01-01"})
    await setup_entry(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_COMMISSIONING_DATE: "2026-10-13"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_COMMISSIONING_DATE: "date_in_future"}
    key = next(iter(result["data_schema"].schema))
    assert key.description == {"suggested_value": "2026-10-13"}
    assert entry.options == {CONF_COMMISSIONING_DATE: "2025-01-01"}


async def test_other_changes_leave_the_device_date_alone(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A user who wants to see it keeps it when the connection changes."""
    entry = make_entry()
    await setup_entry(hass, entry)
    eid = entity_id(hass, entry, "sensor", "installation_date")
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity(eid, disabled_by=None)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "password": "x"})
    await hass.async_block_till_done(wait_background_tasks=True)
    installed = ent_reg.async_get(eid)
    assert installed is not None
    assert installed.disabled_by is None
    assert state(hass, entry, "sensor", "installation_date").state == "2023-11-14"


async def test_unchanged_options_do_not_reload(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Saving the same date keeps the running entry."""
    entry = make_entry(options={CONF_COMMISSIONING_DATE: "2025-01-01"})
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_COMMISSIONING_DATE: "2025-01-01"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data is coordinator


async def _set_date(hass: HomeAssistant, entry_id: str, date: str) -> None:
    """Enter a commissioning date in the options and wait for the reload."""
    result = await hass.config_entries.options.async_init(entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_COMMISSIONING_DATE: date}
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_later_date_enables_the_installation_date(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The sensor disabled for lack of a date shows the date once it is set (J3-2)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    eid = entity_id(hass, entry, "sensor", "installation_date")
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(eid).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    await _set_date(hass, entry.entry_id, "2025-01-01")
    assert ent_reg.async_get(eid).disabled_by is None
    other = ent_reg.async_get(entity_id(hass, entry, "sensor", "operating_time"))
    assert other.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert state(hass, entry, "sensor", "installation_date").state == "2025-01-01"


async def test_a_later_date_leaves_a_sensor_the_user_disabled(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Only the integration's own default is undone, never the user's choice (J3-2)."""
    entry = make_entry()
    await setup_entry(hass, entry)
    eid = entity_id(hass, entry, "sensor", "installation_date")
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity(eid, disabled_by=er.RegistryEntryDisabler.USER)
    await _set_date(hass, entry.entry_id, "2025-01-01")
    assert ent_reg.async_get(eid).disabled_by is er.RegistryEntryDisabler.USER
    assert hass.states.get(eid) is None
