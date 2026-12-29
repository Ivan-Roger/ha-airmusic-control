"""Data coordinator: one cheap /playinfo poll, optimistic command updates."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    DAB_FAVORITES_MENU_ID,
    DAB_MENU_ID,
    DAB_MENU_PREFIX,
    FM_MENU_ID,
    IR_FAVORITES_MENU_ID,
    IR_MENU_ID,
    IR_PREFIX,
    AirMusicClient,
    AirMusicConnectionError,
    MenuItem,
    PlayInfo,
    PODCAST_MENU_ID,
    apply_fm_status,
    playinfo_source,
    station_source,
)

_LOGGER = logging.getLogger(__name__)

MENU_RETRY_SECONDS = 60
# Failures tolerated before the entity turns unavailable (radio's web server
# occasionally drops a request while busy).
MAX_SOFT_FAILURES = 2


class AirMusicCoordinator(DataUpdateCoordinator[PlayInfo]):
    """Polls /playinfo and caches the (rarely changing) menus."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: AirMusicClient,
        scan_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"AirMusic {client.host}",
            update_interval=timedelta(seconds=scan_interval),
            # Post-command refresh: quick, but collapse bursts (volume sliders).
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=0.6, immediate=False
            ),
        )
        self.client = client
        self.sources: list[MenuItem] = []
        # Source menu id -> its stations, in browsing order.
        self.stations: dict[str, list[MenuItem]] = {}
        self.current_source_id: str | None = None
        # Source menu id -> id of the last station played there.
        self.last_stations: dict[str, str] = {}
        self._menus_loaded = False
        # Show being played: (episode duration, name)
        self._podcast: tuple[int, str] | None = None
        self._menus_tried = 0.0
        self._failures = 0
        # Monotonic time until which a poll must not overwrite optimistic state.
        self._hold_until = 0.0
        # Bumped on every command; polls started before it are stale.
        self._generation = 0

    # -- menus --------------------------------------------------------------

    async def async_load_menus(self) -> None:
        """(Re)load sources and favourites. Safe to call repeatedly."""
        self._menus_tried = time.monotonic()
        try:
            sources = await self.client.list_sources()
            stations = await self._list_stations(sources)
        except AirMusicConnectionError as err:
            _LOGGER.debug("Could not load radio menus: %s", err)
            return
        if sources:
            self.sources = sources
            self.stations = stations
            self._menus_loaded = True

    async def _list_stations(
        self, sources: list[MenuItem]
    ) -> dict[str, list[MenuItem]]:
        """Stations per source; DAB favourites come before all DAB stations."""
        stations = {IR_MENU_ID: await self.client.list_stations(IR_FAVORITES_MENU_ID)}
        for source in sources:
            if source.id == FM_MENU_ID:
                stations[FM_MENU_ID] = await self.client.list_fm_presets()
            elif source.name.lower().startswith(DAB_MENU_PREFIX):
                favorites = await self.client.list_stations(DAB_FAVORITES_MENU_ID)
                for item in favorites:
                    item.name = f"{item.name} (DAB favourite)"
                stations[DAB_MENU_ID] = favorites + await self.client.list_stations(
                    source.id
                )
        return stations

    async def async_refresh_stations(self) -> None:
        """Pick up favourites changed on the radio or in the phone app."""
        try:
            self.stations = await self._list_stations(self.sources)
        except AirMusicConnectionError as err:
            _LOGGER.debug("Could not refresh stations: %s", err)

    async def _podcast_name(self, duration: int) -> str:
        """/playinfo names nothing; the radio lists the current show first."""
        if self._podcast and self._podcast[0] == duration:
            return self._podcast[1]
        try:
            shows = await self.client.list_podcasts(recent=True)
        except AirMusicConnectionError as err:
            _LOGGER.debug("Could not read podcast history: %s", err)
            return ""
        name = shows[0].name if shows else ""
        self._podcast = (duration, name)
        return name

    # -- sources ------------------------------------------------------------

    def remember_station(self, station_id: str) -> None:
        if source := station_source(station_id):
            self.current_source_id = source
            self.last_stations[source] = station_id

    def station_for(self, source_id: str) -> MenuItem | None:
        """What to play on selecting a source: last played, else a favourite."""
        candidates = self.stations.get(source_id, [])
        last = self.last_stations.get(source_id)
        match = next((s for s in candidates if s.id == last), None)
        # DAB favourites are listed before the other DAB stations.
        return match or next(iter(candidates), None)

    def in_fm_mode(self, info: PlayInfo) -> bool:
        # A status naming another source wins over the remembered one.
        return (
            self.current_source_id == FM_MENU_ID and playinfo_source(info) is None
        )

    def _track_source(self, info: PlayInfo) -> None:
        """Follow changes made on the radio or in the phone app."""
        source = playinfo_source(info)
        if source is None:
            return
        self.current_source_id = source
        if source == IR_MENU_ID:
            self.last_stations[source] = IR_PREFIX + info.raw["cur_play_mx_id"]
        elif source == DAB_MENU_ID:
            for station in self.stations.get(DAB_MENU_ID, []):
                if (
                    station.id.startswith(f"{DAB_MENU_ID}_")
                    and station.name.strip() == info.raw["title"].strip()
                ):
                    self.last_stations[source] = station.id

    # -- polling ------------------------------------------------------------

    async def _async_update_data(self) -> PlayInfo:
        # A user command is waiting for the radio: don't queue ahead of it.
        if self.data is not None and self.client.has_pending_commands():
            return self.data
        generation = self._generation
        try:
            info = await self.client.get_playinfo()
        except AirMusicConnectionError as err:
            self._failures += 1
            if self.data is not None and self._failures <= MAX_SOFT_FAILURES:
                return self.data
            raise UpdateFailed(str(err)) from err
        self._failures = 0
        if info.powered and self.in_fm_mode(info):
            try:
                info = apply_fm_status(info, await self.client.get_fm_status())
            except AirMusicConnectionError as err:
                _LOGGER.debug("Could not read FM status: %s", err)
        if info.duration is not None and playinfo_source(info) == PODCAST_MENU_ID:
            info = replace(info, station=await self._podcast_name(info.duration))
        if generation != self._generation and self.data is not None:
            return self.data

        if time.monotonic() < self._hold_until and self.data is not None:
            # Radio hasn't caught up with a command yet; keep optimistic
            # power state but accept metadata.
            info = replace(info, powered=self.data.powered, state=self.data.state) \
                if info.powered != self.data.powered else info
        elif info.powered:
            self._track_source(info)

        if info.powered and not self._menus_loaded and (
            time.monotonic() - self._menus_tried > MENU_RETRY_SECONDS
        ):
            await self.async_load_menus()
        return info

    # -- optimistic updates ---------------------------------------------------

    def apply(self, hold: float = 2.0, **changes) -> None:
        """Push an optimistic state change and verify shortly afterwards."""
        if self.data is None:
            return
        self._hold_until = time.monotonic() + hold
        self._generation += 1
        self.async_set_updated_data(replace(self.data, **changes))
