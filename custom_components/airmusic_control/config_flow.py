"""Config and options flow."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback

from .api import AirMusicClient, AirMusicConnectionError
from .const import (
    CONF_LANGUAGE,
    CONF_MAX_VOLUME,
    CONF_MIN_GAP,
    CONF_SCAN_INTERVAL,
    CONF_STATION_LOGOS,
    DEFAULT_LANGUAGE,
    DEFAULT_MAX_VOLUME,
    DEFAULT_MIN_GAP,
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STATION_LOGOS,
    DOMAIN,
    LANGUAGES,
)


async def _probe(host: str) -> tuple[str | None, str | None]:
    """Return (device name, MAC) or raise AirMusicConnectionError."""
    client = AirMusicClient(host)
    try:
        # /playinfo answers even when the radio is in standby (as FAIL).
        await client.get_playinfo(priority=0)
        name = None
        mac = None
        try:
            name = await client.get_device_name()
            mac = (await client.get_system_info()).get("MAC")
        except AirMusicConnectionError:
            pass
        return name, mac
    finally:
        await client.close()


class AirMusicConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            try:
                name, mac = await _probe(host)
            except AirMusicConnectionError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id((mac or host).lower())
                self._abort_if_unique_id_configured(updates={CONF_HOST: host})
                return self.async_create_entry(
                    title=user_input.get(CONF_NAME) or name or DEFAULT_NAME,
                    data={CONF_HOST: host},
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=(user_input or {}).get(CONF_HOST, "")): str,
                vol.Optional(CONF_NAME): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return AirMusicOptionsFlow()


class AirMusicOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        o = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_LANGUAGE, default=o.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
                ): vol.In(LANGUAGES),
                vol.Required(
                    CONF_STATION_LOGOS,
                    default=o.get(CONF_STATION_LOGOS, DEFAULT_STATION_LOGOS),
                ): bool,
                vol.Required(
                    CONF_MAX_VOLUME, default=o.get(CONF_MAX_VOLUME, DEFAULT_MAX_VOLUME)
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                vol.Required(
                    CONF_SCAN_INTERVAL, default=o.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
                ): vol.All(vol.Coerce(int), vol.Range(min=2, max=60)),
                vol.Required(
                    CONF_MIN_GAP, default=o.get(CONF_MIN_GAP, DEFAULT_MIN_GAP)
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=2.0)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
