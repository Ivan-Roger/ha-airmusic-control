"""AirMusic Control: local control of legacy Frontier Silicon / AirMusic radios."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .api import AirMusicClient, AirMusicConnectionError
from .const import (
    CONF_MIN_GAP,
    CONF_SCAN_INTERVAL,
    DEFAULT_MIN_GAP,
    DEFAULT_SCAN_INTERVAL,
)
from .coordinator import AirMusicCoordinator

PLATFORMS = [Platform.BUTTON, Platform.MEDIA_PLAYER]

type AirMusicConfigEntry = ConfigEntry[AirMusicCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: AirMusicConfigEntry) -> bool:
    client = AirMusicClient(
        entry.data[CONF_HOST],
        min_gap=entry.options.get(CONF_MIN_GAP, DEFAULT_MIN_GAP),
    )
    coordinator = AirMusicCoordinator(
        hass,
        entry,
        client,
        entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
    )
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as err:  # ConfigEntryNotReady is raised by the helper
        await client.close()
        raise err

    # Failures are non-fatal (radio may be in standby).
    await coordinator.async_load_menus()

    entry.runtime_data = coordinator
    entry.async_on_unload(client.close)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_reload(hass: HomeAssistant, entry: AirMusicConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: AirMusicConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
