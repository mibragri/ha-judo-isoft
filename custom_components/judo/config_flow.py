"""Config flow for JUDO."""

import asyncio
from collections.abc import Mapping
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Home Assistant 2026.9+ validates with probatio and aliases voluptuous to
    # it at runtime; older releases only have voluptuous.
    import probatio as vol  # noqa: ICN002
else:
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    DateSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util import dt as dt_util
from homeassistant.util.network import is_ip_address

from .api import JudoApiAuthError, JudoApiError, clean_address, module_url
from .cloud import JudoCloudAuthError, JudoCloudError, JudoCloudOutdatedError
from .commissioning import parse_date
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    CONF_MODEL,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    DOMAIN,
    MIN_API_GAP,
)
from .coordinator import (
    async_get_api,
    async_get_cloud,
    async_move_throttle,
    known_model,
    unit_number,
)
from .models import SOFTENERS, Model, type_text

_LOGGER = logging.getLogger(__name__)

# A module that asks for an address may need a while until it answers there.
FOLLOW_TRIES = 4
FOLLOW_GAP_S = 15

_MODULE_KEYS = (CONF_HOST, CONF_USERNAME, CONF_PASSWORD)
_CLOUD_KEYS = (CONF_CLOUD_USER, CONF_CLOUD_PASSWORD)
_TEXT = TextSelector()
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _schema(*, user_step: bool) -> vol.Schema:
    """Connection form."""
    password = (
        vol.Optional(CONF_PASSWORD, default=DEFAULT_PASSWORD)
        if user_step
        else vol.Optional(CONF_PASSWORD)
    )
    return vol.Schema(
        {
            vol.Required(CONF_HOST): _TEXT,
            vol.Optional(CONF_USERNAME, default=DEFAULT_USERNAME): _TEXT,
            password: _PASSWORD,
            vol.Optional(CONF_CLOUD_USER): _TEXT,
            vol.Optional(CONF_CLOUD_PASSWORD): _PASSWORD,
        }
    )


_USER_SCHEMA = _schema(user_step=True).extend(
    {vol.Optional(CONF_COMMISSIONING_DATE): DateSelector()}
)
_RECONFIGURE_SCHEMA = _schema(user_step=False)
_REAUTH_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): _TEXT, vol.Required(CONF_PASSWORD): _PASSWORD}
)
_OPTIONS_SCHEMA = vol.Schema({vol.Optional(CONF_COMMISSIONING_DATE): DateSelector()})


class _FormError(Exception):
    """What the user has to correct; the form is shown again."""

    def __init__(self, key: str, field: str = "base", **placeholders: str) -> None:
        """Initialize the error with its text and the field it belongs to."""
        super().__init__(key)
        self.key = key
        self.errors = {field: key}
        self.placeholders = placeholders


def _merge(stored: Mapping[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    """Entry data from the form; a blank password keeps the stored one.

    A blank cloud account removes the cloud credentials.
    """
    data = dict(stored)
    try:
        data[CONF_HOST] = clean_address(user_input[CONF_HOST])
    except ValueError as err:
        raise _FormError("invalid_host", CONF_HOST) from err
    data[CONF_USERNAME] = user_input[CONF_USERNAME].strip()
    if password := user_input.get(CONF_PASSWORD):
        data[CONF_PASSWORD] = password
    account = user_input.get(CONF_CLOUD_USER, "").strip()
    password = user_input.get(CONF_CLOUD_PASSWORD)
    if password and not account:
        raise _FormError("cloud_user_required", CONF_CLOUD_USER)
    if not password and account == stored.get(CONF_CLOUD_USER):
        # The password of another account would only tell it to a stranger.
        password = stored.get(CONF_CLOUD_PASSWORD)
    data.pop(CONF_CLOUD_USER, None)
    data.pop(CONF_CLOUD_PASSWORD, None)
    if account:
        if not password:
            raise _FormError("cloud_password_required", CONF_CLOUD_PASSWORD)
        data |= {CONF_CLOUD_USER: account, CONF_CLOUD_PASSWORD: password}
    return data


def _options(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Options from a form; an empty date is no date."""
    if not (date := user_input.get(CONF_COMMISSIONING_DATE)):
        return {}
    commissioned = parse_date(date)
    if commissioned is None or commissioned > dt_util.now().date():
        raise _FormError("date_in_future", CONF_COMMISSIONING_DATE)
    return {CONF_COMMISSIONING_DATE: date}


def _without_passwords(data: Mapping[str, Any]) -> dict[str, Any]:
    """What a form may show of a stored entry."""
    return {
        key: value
        for key, value in data.items()
        if key not in (CONF_PASSWORD, CONF_CLOUD_PASSWORD)
    }


async def _check_module(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    current: Mapping[str, Any] | None = None,
    *,
    numbered: bool = True,
) -> tuple[int | None, Model]:
    """Device number and model of the unit that answers with these credentials.

    Only an entry of an earlier version may be for a unit without a number.
    """
    api = async_get_api(hass, data, current)
    try:
        code = await api.get_type()
        if (model := SOFTENERS.get(code)) is None:
            raise _FormError(
                "unsupported_device",
                type=type_text(code),
            )
        return await api.get_number() if numbered else None, model
    except JudoApiAuthError as err:
        raise _FormError("invalid_auth") from err
    except JudoApiError as err:
        _LOGGER.debug("module not accepted: %s", err)
        raise _FormError("cannot_connect", error=str(err)) from err


async def _check_cloud(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    number: int | None,
    model: Model | None,
) -> None:
    """Make sure that the cloud account works and knows the unit."""
    if (cloud := async_get_cloud(hass, data)) is None:
        return
    try:
        await cloud.get_state(number, model)
    except JudoCloudOutdatedError:
        # The account is right and has the unit: that is all a form can check.
        pass
    except JudoCloudAuthError as err:
        raise _FormError("cloud_invalid_auth") from err
    except JudoCloudError as err:
        _LOGGER.debug("cloud not accepted: %s", err)
        raise _FormError("cloud_cannot_connect", error=str(err)) from err


class JudoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for the JUDO connectivity module."""

    VERSION = 1
    # 1.2: the device is identified by the device number, the commissioning
    # date is an option (see async_migrate_entry).
    MINOR_VERSION = 2

    # The address of a module that was found on the network.
    _found: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options: the commissioning date."""
        return JudoOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up a module."""
        error: _FormError | None = None
        if user_input is not None:
            try:
                options = _options(user_input)
                data = _merge({}, user_input)
                number, model = await _check_module(self.hass, data)
                assert number is not None  # it was asked for
                unique_id = f"judo-{number}"
                for entry in self._async_current_entries(include_ignore=False):
                    if entry.unique_id == unique_id:
                        # It may be the same module, by another name: one that is
                        # asked too soon does not answer.
                        await asyncio.sleep(MIN_API_GAP)
                        moved = await self._move(entry, data, _MODULE_KEYS)
                        if self._exists(entry):
                            return self.async_abort(
                                reason="address_updated"
                                if moved
                                else "already_configured"
                            )
                await _check_cloud(self.hass, data, number, model)
            except _FormError as err:
                error = err
            else:
                # Not earlier: the card of a found module can only be ignored for
                # good while it has the id it was offered with.
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                self._close_cards(data)
                return self.async_create_entry(
                    title=f"JUDO {model.name} ({model.family.serial_number(number)})",
                    data={**data, CONF_MODEL: model.name},
                    options=options,
                )
        return self._show(
            "user", _USER_SCHEMA, error, user_input or {CONF_HOST: self._found}
        )

    async def async_step_dhcp(
        self, discovery_info: DhcpServiceInfo
    ) -> ConfigFlowResult:
        """A module asks for an address: a new one, or that of an entry."""
        host = discovery_info.ip
        card = {"host": host}
        unique_id = format_mac(discovery_info.macaddress)
        for flow in self._async_in_progress():
            # This module was offered with the address it had before.
            context = flow["context"]
            if (
                context.get("unique_id") == unique_id
                and context.get("title_placeholders") != card
            ):
                self.hass.config_entries.flow.async_abort(flow["flow_id"])
        ignored = await self.async_set_unique_id(unique_id)
        known = False
        for entry in self._async_current_entries(include_ignore=False):
            if await self._leads_to(entry, discovery_info):
                known = True
            elif not entry.disabled_by and await self._follow(entry, host):
                return self.async_abort(reason="already_configured")
        if known or ignored:
            return self.async_abort(reason="already_configured")
        self._found = host
        self.context["title_placeholders"] = card
        return await self.async_step_user()

    async def _follow(self, entry: ConfigEntry, host: str) -> bool:
        """Whether the unit of an entry has moved to host; the entry follows.

        Home Assistant tells a new address once, often before a cycle has failed.
        Any device may have a name like a module: the password goes there only if
        the unit does not answer at its own address.
        """
        if unit_number(entry) is None or await self._is_unit_of(entry, entry.data):
            return False
        # Scheme and port stay as the user entered them.
        url = module_url(entry.data[CONF_HOST]).with_host(host)
        data = {**entry.data, CONF_HOST: clean_address(str(url))}
        for wait in (0, *[FOLLOW_GAP_S] * (FOLLOW_TRIES - 1)):
            await asyncio.sleep(wait)
            try:
                await self._check_same_unit(entry, data)
            except _FormError as err:
                if err.key != "cannot_connect":
                    return False
            else:
                await self._move(entry, data, (CONF_HOST,))
                return self._exists(entry)
        return False

    async def _move(
        self, entry: ConfigEntry, data: Mapping[str, Any], keys: tuple[str, ...]
    ) -> bool:
        """Store where the unit of an entry was found; False if nothing was wrong.

        The stored address may lead to it too: a name, or a module with cable and
        Wi-Fi.
        """
        if await self._is_unit_of(entry, entry.data) or not self._exists(entry):
            return False
        self._update(entry, data, keys)
        return True

    def _exists(self, entry: ConfigEntry) -> bool:
        """Whether the user has not deleted the entry meanwhile."""
        return self.hass.config_entries.async_get_entry(entry.entry_id) is not None

    async def _leads_to(self, entry: ConfigEntry, found: DhcpServiceInfo) -> bool:
        """Whether an entry has the address of a found module, or a name of it."""
        host = module_url(entry.data[CONF_HOST]).host or ""
        if host == found.ip or host.partition(".")[0] == found.hostname.lower():
            return True
        if is_ip_address(host):
            return False
        try:
            addresses = await self.hass.loop.getaddrinfo(host, None)
        except (OSError, UnicodeError):
            return False
        return any(address[4][0] == found.ip for address in addresses)

    async def _is_unit_of(self, entry: ConfigEntry, data: Mapping[str, Any]) -> bool:
        """Whether the unit of an entry answers at the address in data."""
        try:
            await self._check_same_unit(entry, data)
        except _FormError:
            return False
        return True

    def _close_cards(self, data: Mapping[str, Any]) -> None:
        """Nobody has to add a module any more that an entry has now."""
        card = {"host": module_url(data[CONF_HOST]).host}
        for flow in self._async_in_progress():
            if flow["context"].get("title_placeholders") == card:
                self.hass.config_entries.flow.async_abort(flow["flow_id"])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection of a configured module."""
        entry = self._get_reconfigure_entry()
        error: _FormError | None = None
        if user_input is not None:
            try:
                data = _merge(entry.data, user_input)
                # Only what was changed is checked: the other half may be down.
                number, model = unit_number(entry), known_model(self.hass, entry)
                if _changed(_MODULE_KEYS, entry.data, data):
                    number, model = await self._check_same_unit(entry, data)
                if _changed(_CLOUD_KEYS, entry.data, data):
                    await _check_cloud(self.hass, data, number, model)
            except _FormError as err:
                error = err
            else:
                self._update(entry, data, (*_MODULE_KEYS, *_CLOUD_KEYS))
                return self.async_abort(reason="reconfigure_successful")
        return self._show(
            "reconfigure",
            _RECONFIGURE_SCHEMA,
            error,
            # What was typed stays, also what was cleared.
            _without_passwords(entry.data) if user_input is None else user_input,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The module rejected the stored credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the module's username and password again."""
        entry = self._get_reauth_entry()
        error: _FormError | None = None
        if user_input is not None:
            data = {**entry.data, **user_input}
            data[CONF_USERNAME] = data[CONF_USERNAME].strip()
            try:
                await self._check_same_unit(entry, data)
            except _FormError as err:
                error = err
            else:
                self._update(entry, data, (CONF_USERNAME, CONF_PASSWORD))
                return self.async_abort(reason="reauth_successful")
        return self._show(
            "reauth_confirm",
            _REAUTH_SCHEMA,
            error,
            _without_passwords(entry.data) if user_input is None else user_input,
            host=entry.data[CONF_HOST],
        )

    async def _check_same_unit(
        self, entry: ConfigEntry, data: Mapping[str, Any]
    ) -> tuple[int | None, Model]:
        """Check the module; the address may belong to another unit now."""
        expected = unit_number(entry)
        number, model = await _check_module(
            self.hass, data, entry.data, numbered=expected is not None
        )
        if number != expected:
            raise _FormError("wrong_device")
        return number, model

    def _update(
        self, entry: ConfigEntry, data: Mapping[str, Any], keys: tuple[str, ...]
    ) -> None:
        """Store these keys of data; a loaded entry reloads itself when they changed.

        The others may have been changed while the module was asked.
        """
        data = {key: value for key, value in entry.data.items() if key not in keys} | {
            key: data[key] for key in keys if key in data
        }
        async_move_throttle(self.hass, entry.data, data)
        self._close_cards(data)
        changed = self.hass.config_entries.async_update_entry(entry, data=data)
        if not changed or entry.state is not ConfigEntryState.LOADED:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    def _show(
        self,
        step_id: str,
        schema: vol.Schema,
        error: _FormError | None,
        values: Mapping[str, Any],
        **placeholders: str,
    ) -> ConfigFlowResult:
        """Show a form with its values, and with what was wrong."""
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, values),
            errors=error.errors if error else {},
            description_placeholders=placeholders
            | (error.placeholders if error else {}),
        )


def _changed(
    keys: tuple[str, ...], old: Mapping[str, Any], new: Mapping[str, Any]
) -> bool:
    return any(old.get(key) != new.get(key) for key in keys)


class JudoOptionsFlow(OptionsFlow):
    """Options that need no connection to the module."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The commissioning date."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                return self.async_create_entry(data=_options(user_input))
            except _FormError as err:
                errors = err.errors
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _OPTIONS_SCHEMA,
                self.config_entry.options if user_input is None else user_input,
            ),
            errors=errors,
        )
