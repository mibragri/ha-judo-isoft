"""Tests for the config flow."""

from collections.abc import Generator
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.judo.const import DOMAIN
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import DEVICE_NUMBER, HOST, UNIQUE_ID, FakeJudo, make_entry

USER_INPUT = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "pw"}


@pytest.fixture(autouse=True)
def no_setup() -> Generator[AsyncMock]:
    """Do not set up the entry the flow creates."""
    with patch(
        "custom_components.judo.async_setup_entry", return_value=True
    ) as mock_setup:
        yield mock_setup


async def test_user_flow_creates_the_entry_with_one_validation(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The name comes from the validation; no second API talks to the module (J3)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"JUDO i-soft K ({DEVICE_NUMBER})"
    assert result["result"].unique_id == UNIQUE_ID
    assert judo.reads == ["FF00", "0600"]


async def test_user_flow_reports_connection_errors(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A failing module shows an error and the form again."""
    judo.broken.add("0600")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    judo.broken.clear()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_reports_bad_credentials(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """HTTP 401 means the username or password is wrong."""
    judo.status["FF00"] = 401
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT
    )
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_aborts_for_a_configured_device(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The same device number can only be added once."""
    make_entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
