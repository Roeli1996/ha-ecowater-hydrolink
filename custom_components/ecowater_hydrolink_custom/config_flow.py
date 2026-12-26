"""Config flow for Ecowater Hydrolink Custom integration."""
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api import authenticate
from .const import (
    DOMAIN,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_REGION,
    REGION_EU,
    REGION_US,
    CONF_UNIT_SYSTEM,
    UNIT_METRIC,
    UNIT_OPTIONS,
    SCAN_INTERVAL_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    valid_interval,
)

INTERVAL = vol.All(int, vol.Range(min=1, max=MAX_SCAN_INTERVAL))


async def _validate_login(hass, region, username, password):
    """Map authentication and service failures to separate form errors."""
    try:
        await authenticate(async_get_clientsession(hass), region, username, password)
    except ConfigEntryAuthFailed:
        return "invalid_auth"
    except UpdateFailed:
        return "cannot_connect"
    return None


class EcowaterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Ecowater Hydrolink Custom."""

    VERSION = 2

    async def async_step_user(self, user_input=None):
        """Step called when the user adds the integration."""
        errors = {}

        if user_input is not None:
            error = await _validate_login(
                self.hass,
                user_input[CONF_REGION],
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
            )
            if error is None:
                return self.async_create_entry(
                    title="Ecowater Hydrolink Custom",
                    data=user_input
                )
            errors["base"] = error

        # Re-populate defaults from the previous attempt so a retry after a
        # validation error doesn't force the user to redo their selections.
        user_input = user_input or {}
        username_field = (
            vol.Required(CONF_USERNAME, default=user_input[CONF_USERNAME])
            if CONF_USERNAME in user_input
            else vol.Required(CONF_USERNAME)
        )
        data_schema = vol.Schema(
            {
                username_field: str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(CONF_REGION, default=user_input.get(CONF_REGION, REGION_EU)): vol.In(
                    {
                        REGION_EU: "Europe (app.hydrolinkhome.eu)",
                        REGION_US: "US / Other (app.hydrolinkhome.com)",
                    }
                ),
                vol.Required(
                    CONF_UNIT_SYSTEM, default=user_input.get(CONF_UNIT_SYSTEM, UNIT_METRIC)
                ): vol.In(UNIT_OPTIONS),
                vol.Optional(
                    SCAN_INTERVAL_MINUTES,
                    default=user_input.get(SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL)
                ): INTERVAL,
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return EcowaterOptionsFlowHandler(config_entry)

    async def async_step_reauth(self, entry_data):
        """Reauthenticate the existing account in its original region."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Only replace the password after a successful login."""
        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            error = await _validate_login(
                self.hass, entry.data[CONF_REGION], entry.data[CONF_USERNAME], password
            )
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password}
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
        )


class EcowaterOptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options after installation."""

    def __init__(self, config_entry):
        """Initialize options flow."""
        pass

    async def async_step_init(self, user_input=None):
        """Manage options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        # Determine current values
        current_unit = self.config_entry.options.get(
            CONF_UNIT_SYSTEM,
            self.config_entry.data.get(CONF_UNIT_SYSTEM, UNIT_METRIC)
        )
        current_interval = self.config_entry.options.get(
            SCAN_INTERVAL_MINUTES,
            self.config_entry.data.get(SCAN_INTERVAL_MINUTES, DEFAULT_SCAN_INTERVAL)
        )

        data_schema = vol.Schema(
            {
                vol.Required(CONF_UNIT_SYSTEM, default=current_unit): vol.In(UNIT_OPTIONS),
                vol.Optional(SCAN_INTERVAL_MINUTES, default=valid_interval(current_interval)): INTERVAL,
            }
        )

        return self.async_show_form(
            step_id="init",
            data_schema=data_schema,
        )
