"""Tests for the config flow."""

from collections.abc import AsyncGenerator
import hashlib
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol

from custom_components.judo.const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    CONF_MODEL,
    DOMAIN,
)
from custom_components.judo.models import OTHER_TYPES
from homeassistant.config_entries import SOURCE_USER, ConfigFlowResult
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
    cloud_payload,
    default_registers,
    le,
    make_entry,
)
from .harness import MockConfigEntry

USER_INPUT = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "pw"}
CLOUD_INPUT = {CONF_CLOUD_USER: CLOUD_USER, CONF_CLOUD_PASSWORD: CLOUD_PASSWORD}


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


def _prefilled(schema: vol.Schema) -> dict[str, Any]:
    """What the form shows before the user types: defaults and suggestions."""
    shown = {}
    for key in schema.schema:
        if (suggested := (key.description or {}).get("suggested_value")) is not None:
            shown[str(key)] = suggested
        elif key.default is not vol.UNDEFINED:
            shown[str(key)] = key.default()
    return shown


async def _user_flow(hass: HomeAssistant, **values: str) -> ConfigFlowResult:
    """Open the form and send it with the given values added."""
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert form["type"] is FlowResultType.FORM
    assert form["errors"] == {}
    return await hass.config_entries.flow.async_configure(
        form["flow_id"], USER_INPUT | values
    )


async def _reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, values: dict[str, str]
) -> ConfigFlowResult:
    """Open the form of a configured entry and send it."""
    form = await entry.start_reconfigure_flow(hass)
    return await hass.config_entries.flow.async_configure(form["flow_id"], values)


async def _reauth(hass: HomeAssistant, entry: MockConfigEntry) -> ConfigFlowResult:
    """Enter a new password where the module rejected the old one."""
    form = await entry.start_reauth_flow(hass)
    return await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_USERNAME: " admin ", CONF_PASSWORD: "new"}
    )


# --- a new module -------------------------------------------------------------


async def test_a_new_module(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """Type and number are read once; what is stored is clean (J3)."""
    result = await _user_flow(
        hass,
        host=f" http://{HOST}/ ",
        username="admin ",
        cloud_user=f"{CLOUD_USER} ",
        cloud_password=CLOUD_PASSWORD,
        commissioning_date="2026-10-12",
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == f"JUDO i-soft K ({DEVICE_NUMBER})"
    assert result["result"].unique_id == UNIQUE_ID
    assert result["data"] == {**USER_INPUT, **CLOUD_INPUT, CONF_MODEL: "i-soft K"}
    assert result["options"] == {CONF_COMMISSIONING_DATE: "2026-10-12"}
    assert judo.reads == ["FF00", "0600"]
    assert cloud.logins == 1


async def test_a_new_i_soft_pro(hass: HomeAssistant, judo: FakeJudo) -> None:
    """Recorded answers of one; the title has the number printed on the unit."""
    judo.registers |= {"FF00": "5800", "0600": "24146BA8"}
    result = await _user_flow(hass, host=f"https://{HOST}")
    assert result["title"] == "JUDO i-soft Pro (605318056)"
    assert result["result"].unique_id == "judo-2825589796"
    assert result["data"][CONF_HOST] == f"https://{HOST}"
    assert judo.urls[-1].scheme == "https"


async def test_a_configured_module_is_not_added_again(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The same device number can only be added once; the cloud is not asked."""
    make_entry().add_to_hass(hass)
    result = await _user_flow(hass, **CLOUD_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert cloud.urls == []


@pytest.mark.parametrize(
    ("change", "error", "told"),
    [
        ({"broken": {"0600"}}, "cannot_connect", "no connection for 0600: down"),
        ({"status": {"FF00": 401}}, "invalid_auth", None),
        ({"status": {"FF00": 500}}, "cannot_connect", "HTTP 500 for FF00"),
        ({"registers": {"FF00": "FF0001"}}, "cannot_connect", "with error 1"),
        ({"registers": {"FF00": "43", "0600": "FF0001"}}, "cannot_connect", "error 1"),
        ({"registers": {"FF00": "43", "0600": "0" * 8}}, "cannot_connect", "number"),
        ({"registers": {"FF00": "43", "0600": "F" * 8}}, "cannot_connect", "number"),
    ],
)
async def test_a_module_that_does_not_work(
    hass: HomeAssistant,
    judo: FakeJudo,
    change: dict[str, Any],
    error: str,
    told: str | None,
) -> None:
    """The form comes back with the cause and everything that was typed."""
    working = (judo.registers, judo.status, judo.broken)
    for attr, value in change.items():
        setattr(judo, attr, value)
    typed = {CONF_PASSWORD: "typed", CONF_CLOUD_USER: "a", CONF_CLOUD_PASSWORD: "b"}
    result = await _user_flow(hass, **typed)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    if told is not None:
        assert told in result["description_placeholders"]["error"]
    assert _prefilled(result["data_schema"]) == USER_INPUT | typed
    judo.registers, judo.status, judo.broken = working
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], USER_INPUT
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("code", [*(f"{code:02X}" for code in OTHER_TYPES), "99"])
async def test_other_devices_are_refused(
    hass: HomeAssistant, judo: FakeJudo, code: str
) -> None:
    """A unit that is no known softener is asked for its type only.

    The type is shown: README asks for it in an issue.
    """
    judo.registers["FF00"] = code
    result = await _user_flow(hass)
    assert result["errors"] == {"base": "unsupported_device"}
    assert result["description_placeholders"] == {
        "type": "0x99" if code == "99" else f"0x{code} ({OTHER_TYPES[int(code, 16)]})"
    }
    assert judo.reads == ["FF00"]


@pytest.mark.parametrize(
    ("values", "errors"),
    [
        ({CONF_HOST: "ftp://x"}, {CONF_HOST: "invalid_host"}),
        ({CONF_CLOUD_USER: "a"}, {CONF_CLOUD_PASSWORD: "cloud_password_required"}),
        ({CONF_CLOUD_PASSWORD: "b"}, {CONF_CLOUD_USER: "cloud_user_required"}),
        (
            {CONF_CLOUD_USER: " ", CONF_CLOUD_PASSWORD: "b"},
            {CONF_CLOUD_USER: "cloud_user_required"},
        ),
        (
            {CONF_COMMISSIONING_DATE: "2026-10-13"},
            {CONF_COMMISSIONING_DATE: "date_in_future"},
        ),
    ],
)
async def test_input_that_cannot_be_right_is_told_before_anything_is_asked(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    values: dict[str, str],
    errors: dict[str, str],
) -> None:
    """At the field it belongs to, and nothing typed is lost."""
    result = await _user_flow(hass, **values)
    assert result["errors"] == errors
    assert _prefilled(result["data_schema"]) == USER_INPUT | values
    assert judo.reads == []
    assert cloud.urls == []


@pytest.mark.parametrize(
    ("change", "error", "told"),
    [
        (
            {"login_answer": {"status": "error", "data": "login failed"}},
            *("cloud_invalid_auth", None),
        ),
        ({"down": True}, "cloud_cannot_connect", "ClientConnectionError"),
        (
            {"payload": cloud_payload(number="99999999")},
            *("cloud_cannot_connect", "not in the account"),
        ),
    ],
)
async def test_a_cloud_account_that_does_not_work(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    change: dict[str, Any],
    error: str,
    told: str | None,
) -> None:
    """The cloud account is checked with the module, also that it has the unit."""
    for attr, value in change.items():
        setattr(cloud, attr, value)
    result = await _user_flow(hass, **CLOUD_INPUT)
    assert result["errors"] == {"base": error}
    if told is not None:
        assert told in result["description_placeholders"]["error"]


# --- changing a configured module ---------------------------------------------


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


@pytest.mark.parametrize(
    ("values", "asks_module", "asks_cloud"),
    [
        ({CONF_USERNAME: "other"}, True, False),
        ({CONF_PASSWORD: "new"}, True, False),
        ({CONF_HOST: f"https://{HOST}"}, True, False),
        ({CONF_CLOUD_PASSWORD: "new"}, False, True),
        ({CONF_CLOUD_USER: "b@example.com", CONF_CLOUD_PASSWORD: "x"}, False, True),
        ({CONF_CLOUD_USER: ""}, False, False),
        ({}, False, False),
    ],
)
async def test_only_what_changed_has_to_work(
    hass: HomeAssistant,
    judo: FakeJudo,
    cloud: FakeCloud,
    values: dict[str, str],
    asks_module: bool,
    asks_cloud: bool,
) -> None:
    """A new address can be entered while myjudo.eu is down, and the other way round."""
    entry = make_entry(cloud=True, data={CONF_MODEL: "i-soft K"})
    entry.add_to_hass(hass)
    if not asks_module:
        judo.broken |= set(default_registers())
    cloud.down = not asks_cloud
    result = await _reconfigure(
        hass,
        entry,
        {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_CLOUD_USER: CLOUD_USER} | values,
    )
    assert result["reason"] == "reconfigure_successful"
    assert bool(judo.reads) is asks_module
    assert bool(cloud.urls) is asks_cloud


@pytest.mark.parametrize("outdated", [{"status": "offline"}, {"age": 11}])
async def test_a_cloud_account_is_saved_while_the_unit_is_offline_there(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud, outdated: dict[str, Any]
) -> None:
    """The account is right and has the unit; its values come when it is back."""
    cloud.payload = cloud_payload(**outdated)
    result = await _user_flow(hass, **CLOUD_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CLOUD_USER] == CLOUD_USER


async def test_another_cloud_account_needs_its_own_password(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The stored password is not sent to myjudo.eu for a different user."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    values = {
        CONF_HOST: HOST,
        CONF_USERNAME: "admin",
        CONF_CLOUD_USER: "other@example.com",
    }
    result = await _reconfigure(hass, entry, values)
    assert result["errors"] == {CONF_CLOUD_PASSWORD: "cloud_password_required"}
    assert cloud.urls == []
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], values | {CONF_CLOUD_PASSWORD: "its own"}
    )
    assert result["reason"] == "reconfigure_successful"
    sent = cloud.urls[0].query
    assert sent["user"] == "other@example.com"
    assert sent["password"] == hashlib.md5(b"its own").hexdigest()


async def test_a_cleared_cloud_account_stays_cleared_after_an_error(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """The form shows what was typed, not what is stored."""
    entry = make_entry(cloud=True)
    entry.add_to_hass(hass)
    judo.status["FF00"] = 401
    typed = {CONF_HOST: HOST, CONF_USERNAME: "admin", CONF_PASSWORD: "wrong"}
    result = await _reconfigure(hass, entry, typed)
    assert result["errors"] == {"base": "invalid_auth"}
    assert _prefilled(result["data_schema"]) == typed
    assert entry.data[CONF_PASSWORD] == "pw"


@pytest.mark.parametrize("flow", ["reconfigure", "reauth"])
@pytest.mark.parametrize(
    ("registers", "error"),
    [
        ({"0600": le(87654321)}, "wrong_device"),
        ({"FF00": "44"}, "unsupported_device"),
    ],
)
async def test_a_different_unit_is_refused(
    hass: HomeAssistant,
    judo: FakeJudo,
    flow: str,
    registers: dict[str, str],
    error: str,
) -> None:
    """Nothing is stored; the user can correct the address (J10)."""
    entry = make_entry()
    entry.add_to_hass(hass)
    judo.registers |= registers
    if flow == "reauth":
        result = await _reauth(hass, entry)
    else:
        result = await _reconfigure(hass, entry, USER_INPUT | {CONF_PASSWORD: "new"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_PASSWORD] == "pw"


@pytest.mark.parametrize("unique_id", ["judo-0", "judo-4294967295", None])
@pytest.mark.parametrize("number", ["00000000", le(int(DEVICE_NUMBER))])
async def test_an_entry_without_a_real_number_can_be_changed(
    hass: HomeAssistant, judo: FakeJudo, unique_id: str | None, number: str
) -> None:
    """Earlier versions accepted a unit that told no number."""
    judo.registers["0600"] = number
    entry = make_entry(unique_id=unique_id)
    entry.add_to_hass(hass)
    result = await _reconfigure(hass, entry, USER_INPUT | {CONF_PASSWORD: "new"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.unique_id == unique_id


async def test_an_entry_of_0_2_x_without_a_cloud_password(
    hass: HomeAssistant, judo: FakeJudo, cloud: FakeCloud
) -> None:
    """A new password for the module does not need one for the cloud."""
    entry = make_entry(data={CONF_CLOUD_USER: CLOUD_USER})
    entry.add_to_hass(hass)
    result = await _reauth(hass, entry)
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new"
    assert entry.data[CONF_USERNAME] == "admin"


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
