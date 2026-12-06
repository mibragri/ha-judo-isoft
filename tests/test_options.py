"""Tests for the options (commissioning date)."""

from freezegun.api import FrozenDateTimeFactory

from custom_components.judo.const import CONF_COMMISSIONING_DATE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from .conftest import FakeJudo, make_entry, setup_entry, state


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
    """An empty date removes the option and pre-fills the stored one."""
    entry = make_entry(options={CONF_COMMISSIONING_DATE: "2025-01-01"})
    await setup_entry(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"].schema
    key = next(iter(schema))
    assert key.description == {"suggested_value": "2025-01-01"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.options == {}
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.commissioning_date is None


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
