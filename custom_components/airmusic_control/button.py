"""FM auto-scan button."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import AirMusicConfigEntry
from .api import FM_MENU_ID, AirMusicConnectionError
from .const import DOMAIN
from .coordinator import AirMusicCoordinator


async def async_setup_entry(
    hass: HomeAssistant, entry: AirMusicConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([AirMusicFmScanButton(entry.runtime_data, entry)])


class AirMusicFmScanButton(CoordinatorEntity[AirMusicCoordinator], ButtonEntity):
    """Scan the FM band; the radio replaces its presets with the result."""

    _attr_has_entity_name = True
    _attr_translation_key = "fm_scan"

    def __init__(self, coordinator: AirMusicCoordinator, entry: AirMusicConfigEntry) -> None:
        super().__init__(coordinator)
        unique_id = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{unique_id}_fm_scan"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, unique_id)})

    async def async_press(self) -> None:
        if not (self.coordinator.data and self.coordinator.data.powered):
            raise HomeAssistantError("Turn the radio on first")
        try:
            await self.coordinator.client.fm_auto_scan()
        except AirMusicConnectionError as err:
            raise HomeAssistantError(f"Radio did not respond: {err}") from err
        self.coordinator.current_source_id = FM_MENU_ID
        await self.coordinator.async_request_refresh()
