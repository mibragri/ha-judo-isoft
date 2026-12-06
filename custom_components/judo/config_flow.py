"""Config flow for JUDO."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Home Assistant 2026.9+ validates with probatio and aliases voluptuous to
    # it at runtime; older releases only have voluptuous.
    import probatio as vol  # noqa: ICN002
else:
    import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    DateSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import JudoApiAuthError, JudoApiError
from .cloud import JudoCloud, JudoCloudAuthError, JudoCloudError
from .const import (
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_USER,
    CONF_COMMISSIONING_DATE,
    CONF_MODEL,
    DEFAULT_PASSWORD,
    DEFAULT_USERNAME,
    DOMAIN,
)
from .coordinator import async_get_api

_CONNECTION_KEYS = (
    CONF_HOST,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_CLOUD_USER,
    CONF_CLOUD_PASSWORD,
)
_TEXT = TextSelector()
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _schema(*, user_step: bool) -> vol.Schema:
    """Connection form. Passwords are never pre-filled from a stored entry."""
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
_OPTIONS_SCHEMA = vol.Schema({vol.Optional(CONF_COMMISSIONING_DATE): DateSelector()})


def _merge(stored: Mapping[str, Any], user_input: dict[str, Any]) -> dict[str, Any]:
    """Entry data from the form; a blank password keeps the stored one.

    A blank cloud account removes the cloud credentials.
    """
    data = dict(stored)
    data[CONF_HOST] = user_input[CONF_HOST]
    data[CONF_USERNAME] = user_input[CONF_USERNAME]
    if user_input.get(CONF_PASSWORD):
        data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
    if user_input.get(CONF_CLOUD_USER):
        data[CONF_CLOUD_USER] = user_input[CONF_CLOUD_USER]
        if user_input.get(CONF_CLOUD_PASSWORD):
            data[CONF_CLOUD_PASSWORD] = user_input[CONF_CLOUD_PASSWORD]
    else:
        data.pop(CONF_CLOUD_USER, None)
        data.pop(CONF_CLOUD_PASSWORD, None)
    return data


def _options(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Options from a form; an empty date is no date."""
    if date := user_input.get(CONF_COMMISSIONING_DATE):
        return {CONF_COMMISSIONING_DATE: date}
    return {}


def _suggested(*values: Mapping[str, Any] | None) -> dict[str, Any]:
    """Values to pre-fill the form with, never a password."""
    merged: dict[str, Any] = {}
    for value in values:
        merged |= value or {}
    return {
        key: value
        for key, value in merged.items()
        if key not in (CONF_PASSWORD, CONF_CLOUD_PASSWORD)
    }


async def _validate(
    hass: HomeAssistant, data: Mapping[str, Any], *, check_cloud: bool = True
) -> tuple[str | None, str | None, str | None]:
    """Verify the local and, with check_cloud, the cloud credentials.

    Returns ``(error_key, device_number, device_name)``. When ``error_key``
    is None the input is valid. The device number drives the unique-id
    assignment.
    """
    if data.get(CONF_CLOUD_USER) and not data.get(CONF_CLOUD_PASSWORD):
        return "cloud_password_required", None, None
    api = async_get_api(hass, data)
    try:
        _, name = await api.get_device_type()
        device_number = await api.get_device_number()
    except JudoApiAuthError:
        return "invalid_auth", None, None
    except JudoApiError:
        return "cannot_connect", None, None

    if check_cloud and data.get(CONF_CLOUD_USER):
        cloud = JudoCloud(
            data[CONF_CLOUD_USER],
            data[CONF_CLOUD_PASSWORD],
            async_get_clientsession(hass),
        )
        try:
            await cloud.get_state()
        except JudoCloudAuthError:
            return "cloud_invalid_auth", None, None
        except JudoCloudError:
            return "cloud_cannot_connect", None, None
    return None, device_number, name


class JudoConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for the JUDO connectivity module."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Options: the commissioning date."""
        return JudoOptionsFlow()

    VERSION = 1
    # 1.2: the device is identified by the device number, the commissioning
    # date is an option (see async_migrate_entry).
    MINOR_VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up a module."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _merge({}, user_input)
            err, device_number, name = await _validate(self.hass, data)
            if err:
                errors["base"] = err
            else:
                await self.async_set_unique_id(f"judo-{device_number}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"JUDO {name} ({device_number})",
                    data={**data, CONF_MODEL: name},
                    options=_options(user_input),
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _USER_SCHEMA, _suggested(user_input)
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection of a configured module."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _merge(entry.data, user_input)
            # Only a changed connection is checked; an unchanged form saves
            # even while the module is unreachable.
            err = device_number = None
            if any(data.get(key) != entry.data.get(key) for key in _CONNECTION_KEYS):
                err, device_number, _ = await _validate(self.hass, data)
            if err:
                errors["base"] = err
            else:
                if device_number is not None:
                    # The address may now point at a different unit.
                    await self.async_set_unique_id(f"judo-{device_number}")
                    self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _schema(user_step=False), _suggested(entry.data, user_input)
            ),
            errors=errors,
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
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, **user_input}
            # Only the module rejected its credentials; the cloud account is
            # not part of this form and may be down meanwhile.
            err, device_number, _ = await _validate(self.hass, data, check_cloud=False)
            if err:
                errors["base"] = err
            else:
                await self.async_set_unique_id(f"judo-{device_number}")
                self._abort_if_unique_id_mismatch(reason="wrong_device")
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_USERNAME): _TEXT,
                        vol.Required(CONF_PASSWORD): _PASSWORD,
                    }
                ),
                _suggested(entry.data, user_input),
            ),
            description_placeholders={"host": entry.data[CONF_HOST]},
            errors=errors,
        )


class JudoOptionsFlow(OptionsFlow):
    """Options that need no connection to the module."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The commissioning date."""
        if user_input is not None:
            return self.async_create_entry(data=_options(user_input))
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                _OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
