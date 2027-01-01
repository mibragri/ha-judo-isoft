"""Changing a loaded entry reloads it once, without Home Assistant complaining."""

import pytest

from custom_components.judo.const import CONF_CLOUD_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .conftest import CLOUD_USER, HOST, FakeCloud, FakeJudo, make_entry, setup_entry


@pytest.mark.parametrize("password", ["new", "pw"])
@pytest.mark.parametrize("source", ["reconfigure", "reauth"])
async def test_the_entry_reloads_once(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    caplog: pytest.LogCaptureFixture,
    source: str,
    password: str,
) -> None:
    """Also when nothing was changed: the user wants to start over (R6)."""
    entry = make_entry(cloud=True)
    await setup_entry(hass, entry)
    loaded = entry.runtime_data
    judo.reads.clear()
    values = {CONF_USERNAME: "admin", CONF_PASSWORD: password}
    if source == "reauth":
        form = await entry.start_reauth_flow(hass)
    else:
        form = await entry.start_reconfigure_flow(hass)
        values |= {CONF_HOST: HOST, CONF_CLOUD_USER: CLOUD_USER}
    result = await hass.config_entries.flow.async_configure(form["flow_id"], values)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["reason"] == f"{source}_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_PASSWORD] == password
    assert entry.runtime_data is not loaded
    checked = source == "reauth" or password == "new"
    assert judo.reads.count("FF00") == 1 + checked
    assert "has an update listener" not in caplog.text
