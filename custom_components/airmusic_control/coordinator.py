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
    PODCAST_PREFIX,
    SID_AMBIGUOUS,
    apply_fm_status,
    init_source,
    playinfo_source,
    station_source,
)
from .const import CONF_LANGUAGE, DEFAULT_LANGUAGE

_LOGGER = logging.getLogger(__name__)

MENU_RETRY_SECONDS = 60
# Failures tolerated before the entity turns unavailable (radio's web server
# occasionally drops a request while busy).
MAX_SOFT_FAILURES = 2
# /init is re-read this often when /playinfo doesn't change.
INIT_EVERY_POLLS = 3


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
        self.language: str = entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
        # Last /init reply, and what /playinfo looked like when it was read.
        self._init: dict[str, str] = {}
        self._init_key: tuple | None = None
        self._init_age = 0
        # "podcast:..." id that resumes the last podcast episode seen.
        self.last_podcast: str | None = None
        self.sources: list[MenuItem] = []
        # Source menu id -> its stations, in browsing order.
        self.stations: dict[str, list[MenuItem]] = {}
        self.current_source_id: str | None = None
        # Source menu id -> id of the last station played there.
        self.last_stations: dict[str, str] = {}
        self._menus_loaded = False
        # Show being played: (episode duration, id, name)
        self._podcast: tuple[int, str, str] | None = None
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

    async def _read_init(self, info: PlayInfo) -> None:
        """Ask the radio what is loaded, on changes and every few polls."""
        if self.language == DEFAULT_LANGUAGE:
            return
        if info.sid == SID_AMBIGUOUS:
            # Possibly standby, which /init would end. Nothing is loaded anyway.
            self._init, self._init_key = {}, None
            return
        key = (
            info.sid,
            info.raw.get("title"),
            info.raw.get("cur_play_mx_id"),
            info.duration,
        )
        self._init_age += 1
        if key == self._init_key and self._init_age < INIT_EVERY_POLLS:
            return
        try:
            data = await self.client.get_init(self.language)
        except AirMusicConnectionError as err:
            _LOGGER.debug("Could not read /init: %s", err)
            return
        self._init, self._init_key, self._init_age = data, key, 0
        if source := init_source(data):
            self.current_source_id = source
        podcast, episode = data.get("podcast_id"), data.get("episode_id")
        if podcast and episode:
            self.last_podcast = f"{PODCAST_PREFIX}podid={podcast}&epsoid={episode}"

    async def _podcast_name(self, duration: int) -> str:
        """/playinfo names nothing; the radio lists the current show first."""
        podcast = self._init.get("podcast_id", "")
        if self._podcast and self._podcast[:2] == (duration, podcast):
            return self._podcast[2]
        try:
            shows = await self.client.list_podcasts(recent=True)
        except AirMusicConnectionError as err:
            _LOGGER.debug("Could not read podcast history: %s", err)
            return ""
        # Without /init, assume the current show is listed first.
        name = next(
            (s.name for s in shows if s.id == podcast),
            shows[0].name if shows else "",
        )
        self._podcast = (duration, podcast, name)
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
        if info.powered and time.monotonic() >= self._hold_until:
            await self._read_init(info)
            if station := self._init.get("mx_cur_play_name"):
                info = replace(info, station=info.station or station)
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
        self._init_key = None  # read /init again after a command
        self._generation += 1
        self.async_set_updated_data(replace(self.data, **changes))
