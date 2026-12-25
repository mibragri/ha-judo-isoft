"""Tests for the config flow."""

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from custom_components.judo.const import CONF_CLOUD_PASSWORD, CONF_CLOUD_USER, DOMAIN
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import TextSelectorType

from .conftest import (
    CLOUD_PASSWORD,
    CLOUD_USER,
    DEVICE_NUMBER,
    HOST,
    UNIQUE_ID,
    FakeCloud,
    FakeJudo,
    le,
    make_entry,
)

USER_INPUT = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "pw"}


@pytest.fixture(autouse=True)
async def no_setup(hass: HomeAssistant) -> AsyncGenerator[AsyncMock]:
    """Do not set up the entry the flow creates.

    A flow that changed an entry leaves a scheduled reload behind; it runs before
    the patch is removed, or the real setup would run into the teardown.
    """
    with patch(
        "custom_components.judo.async_setup_entry", return_value=True
    ) as mock_setup:
        yield mock_setup
        await hass.async_block_till_done()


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


def _prefilled(schema: vol.Schema) -> dict[str, Any]:
    """What the form shows before the user types: defaults and suggestions."""
    shown = {}
    for key in schema.schema:
        if (suggested := (key.description or {}).get("suggested_value")) is not None:
            shown[str(key)] = suggested
        elif key.default is not vol.UNDEFINED:
            shown[str(key)] = key.default()
    return shown


async def test_reconfigure_never_shows_stored_passwords(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Stored passwords are not sent to the browser (J8)."""
    entry = make_entry(cloud=True, data={CONF_PASSWORD: "local-secret"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    shown = _prefilled(result["data_schema"])
    assert shown[CONF_HOST] == HOST
    assert shown[CONF_CLOUD_USER] == CLOUD_USER
    assert CONF_PASSWORD not in shown
    assert CONF_CLOUD_PASSWORD not in shown
    for key in result["data_schema"].schema:
        if str(key) in (CONF_PASSWORD, CONF_CLOUD_PASSWORD):
            selector = result["data_schema"].schema[key]
            assert selector.config["type"] == TextSelectorType.PASSWORD


async def test_reconfigure_blank_passwords_keep_the_stored_ones(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Changing the host without retyping passwords keeps them (J8)."""
    entry = make_entry(cloud=True, data={CONF_PASSWORD: "local-secret"})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_USERNAME: "service", CONF_CLOUD_USER: CLOUD_USER},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_USERNAME] == "service"
    assert entry.data[CONF_PASSWORD] == "local-secret"
    assert entry.data[CONF_CLOUD_PASSWORD] == CLOUD_PASSWORD


async def test_reconfigure_new_passwords_replace_the_stored_ones(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Typed passwords are validated and stored."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_HOST: HOST,
            CONF_USERNAME: "admin",
            CONF_PASSWORD: "new",
            CONF_CLOUD_USER: CLOUD_USER,
            CONF_CLOUD_PASSWORD: "new-cloud",
        },
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    assert entry.data[CONF_CLOUD_PASSWORD] == "new-cloud"
    assert cloud.logins == 1


async def test_reconfigure_blank_cloud_account_removes_the_cloud(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Clearing the cloud account removes both cloud fields."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_USERNAME: "admin"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert CONF_CLOUD_USER not in entry.data
    assert CONF_CLOUD_PASSWORD not in entry.data


async def test_cloud_account_without_password_is_an_error(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A cloud account needs a password."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER_INPUT, CONF_CLOUD_USER: CLOUD_USER},
    )
    assert result["errors"] == {"base": "cloud_password_required"}
    assert CONF_PASSWORD not in _prefilled(result["data_schema"]) or (
        _prefilled(result["data_schema"])[CONF_PASSWORD] == "Connectivity"
    )


@pytest.mark.parametrize(
    ("setup", "error"),
    [
        (
            {"login_answer": {"status": "error", "data": "login failed"}},
            "cloud_invalid_auth",
        ),
        ({"down": True}, "cloud_cannot_connect"),
    ],
)
async def test_user_flow_checks_the_cloud(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    setup: dict[str, Any],
    error: str,
) -> None:
    """Cloud credentials are validated with the local ones."""
    for attr, value in setup.items():
        setattr(cloud, attr, value)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={
            **USER_INPUT,
            CONF_CLOUD_USER: CLOUD_USER,
            CONF_CLOUD_PASSWORD: CLOUD_PASSWORD,
        },
    )
    assert result["errors"] == {"base": error}


async def test_reconfigure_reports_errors(hass: HomeAssistant, judo: FakeJudo) -> None:
    """A changed connection that does not work is not stored."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.status["FF00"] = 401
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "wrong"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data[CONF_PASSWORD] == "pw"


async def test_reauth_updates_the_credentials(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """New credentials are checked and stored (J10)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert _prefilled(result["data_schema"]) == {CONF_USERNAME: "admin"}
    judo.status["FF00"] = 401
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "still-wrong"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    del judo.status["FF00"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"


async def test_reauth_refuses_a_different_unit(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """Credentials for another unit at the same address are not taken (J10)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.registers["0600"] = le(87654321)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert entry.data[CONF_PASSWORD] == "pw"


async def test_reconfigure_refuses_a_different_unit(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """A new address that answers with another device number is refused (J10)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.registers["0600"] = le(87654321)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: HOST, CONF_USERNAME: "other", CONF_PASSWORD: "pw"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert entry.data[CONF_USERNAME] == "admin"


async def test_reconfigure_without_changes_does_not_need_the_module(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """An unchanged connection is saved without asking the module."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.broken.add("FF00")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_USERNAME: "admin"}
    )
    assert result["reason"] == "reconfigure_successful"
    assert judo.reads == []


async def test_reauth_does_not_need_the_cloud(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Reauth asks only for the module's credentials and checks only those (J3-1)."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    cloud.down = True
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_USERNAME: "admin", CONF_PASSWORD: "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    assert cloud.urls == []


@pytest.mark.parametrize("code", ["44", "68", "3C", "41", "5F", "99"])
async def test_user_flow_refuses_other_devices(
    hass: HomeAssistant, judo: FakeJudo, code: str
) -> None:
    """A unit that is no known softener is asked for its type only."""
    judo.registers["FF00"] = code
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER_INPUT
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unsupported_device"}
    assert judo.reads == ["FF00"]


async def test_reconfigure_refuses_other_devices(
    hass: HomeAssistant, judo: FakeJudo
) -> None:
    """The new address belongs to a unit that is no softener."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.registers["FF00"] = "44"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_PASSWORD: "new"}
    )
    assert result["errors"] == {"base": "unsupported_device"}
    assert judo.reads == ["FF00"]
