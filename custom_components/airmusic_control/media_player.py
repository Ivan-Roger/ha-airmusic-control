"""Media player entity for AirMusic radios."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import AirMusicConfigEntry
from .api import (
    DAB_MENU_ID,
    FM_MENU_ID,
    IR_MENU_ID,
    IR_PREFIX,
    PODCAST_MENU_ID,
    PODCAST_PREFIX,
    KEY_NEXT,
    KEY_PLAY_PAUSE,
    KEY_POWER,
    KEY_PREVIOUS,
    PRIO_COMMAND,
    AirMusicConnectionError,
    find_rad_id,
    logo_url,
    parse_frequency,
    playinfo_source,
    station_source,
)
from .const import (
    CONF_MAX_VOLUME,
    CONF_STATION_LOGOS,
    DEFAULT_MAX_VOLUME,
    DEFAULT_STATION_LOGOS,
    DOMAIN,
)
from .coordinator import AirMusicCoordinator

_LOGGER = logging.getLogger(__name__)
# The client serialises requests itself; 0 lets a newer volume replace a queued one.
PARALLEL_UPDATES = 0

FOLDER_PREFIX = "source:"
# Keys of the last_stations attribute. Menu ids are used internally.
SOURCE_KEYS = {IR_MENU_ID: "internet_radio", FM_MENU_ID: "fm", DAB_MENU_ID: "dab"}
# Sources with stations, in browsing order; titles used if the menu is unknown.
FOLDER_TITLES = {IR_MENU_ID: "Internet Radio", FM_MENU_ID: "FM", DAB_MENU_ID: "DAB"}

STATE_MAP = {
    "off": MediaPlayerState.OFF,
    "idle": MediaPlayerState.IDLE,
    "buffering": MediaPlayerState.BUFFERING,
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
}

FEATURES = (
    MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
)


async def async_setup_entry(
    hass: HomeAssistant, entry: AirMusicConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([AirMusicPlayer(entry.runtime_data, entry)])


class AirMusicPlayer(
    CoordinatorEntity[AirMusicCoordinator], MediaPlayerEntity, RestoreEntity
):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = FEATURES
    _attr_media_content_type = MediaType.MUSIC

    def __init__(self, coordinator: AirMusicCoordinator, entry: AirMusicConfigEntry) -> None:
        super().__init__(coordinator)
        self._client = coordinator.client
        self._max_vol = entry.options.get(CONF_MAX_VOLUME, DEFAULT_MAX_VOLUME)
        self._logos = entry.options.get(CONF_STATION_LOGOS, DEFAULT_STATION_LOGOS)
        self._attr_unique_id = entry.unique_id or entry.entry_id
        connections: set[tuple[str, str]] = set()
        if entry.unique_id and len(entry.unique_id) == 12:
            mac = ":".join(entry.unique_id[i : i + 2] for i in range(0, 12, 2))
            connections.add((CONNECTION_NETWORK_MAC, mac))
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._attr_unique_id)},
            connections=connections,
            name=entry.title,
            manufacturer="Frontier Silicon (AirMusic)",
            configuration_url=f"http://{coordinator.client.host}/",
        )
        self._volume_target: tuple[int, bool] | None = None
        self._volume_lock = asyncio.Lock()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The radio can't report its mode without /init, which also changes its
        # language, so remember the last source selected from Home Assistant.
        if (last := await self.async_get_last_state()) is None:
            return
        self.coordinator.last_stations = {
            **{
                source_id: station
                for source_id, key in SOURCE_KEYS.items()
                if (station := last.attributes.get("last_stations", {}).get(key))
            },
            **self.coordinator.last_stations,
        }
        self.coordinator.last_podcast = (
            self.coordinator.last_podcast or last.attributes.get("last_podcast")
        )
        if self.coordinator.current_source_id:
            return  # already read from the radio
        name = last.attributes.get("source")
        for item in self.coordinator.sources:
            if item.name == name:
                self.coordinator.current_source_id = item.id

    # -- state --------------------------------------------------------------

    @property
    def _info(self):
        return self.coordinator.data

    @property
    def state(self) -> MediaPlayerState | None:
        if self._info is None:
            return None
        return STATE_MAP.get(self._info.state, MediaPlayerState.ON)

    @property
    def volume_level(self) -> float | None:
        if self._info is None or self._info.volume is None:
            return None
        return min(1.0, self._info.volume / self._max_vol)

    @property
    def is_volume_muted(self) -> bool | None:
        return self._info.muted if self._info else None

    @property
    def source_list(self) -> list[str]:
        return [s.name for s in self.coordinator.sources]

    @property
    def source(self) -> str | None:
        sid = self.coordinator.current_source_id
        for s in self.coordinator.sources:
            if s.id == sid:
                return s.name
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes = {
            "last_stations": {
                SOURCE_KEYS[source_id]: station
                for source_id, station in self.coordinator.last_stations.items()
            }
        }
        if self.coordinator.last_podcast:
            # Playable with media_content_id, to resume the episode.
            attributes["last_podcast"] = self.coordinator.last_podcast
        if self._info and self._info.powered and self._info.frequency:
            attributes["fm_frequency"] = float(self._info.frequency)
        return attributes

    @property
    def media_title(self) -> str | None:
        if not self._info or not self._info.powered:
            return None
        return self._info.song or self._info.station or None

    @property
    def media_artist(self) -> str | None:
        return (self._info.artist or None) if self._info and self._info.powered else None

    @property
    def media_channel(self) -> str | None:
        return (self._info.station or None) if self._info and self._info.powered else None

    @property
    def media_duration(self) -> int | None:
        return self._info.duration if self._info and self._info.powered else None

    @property
    def media_position(self) -> int | None:
        return self._info.position if self._info and self._info.powered else None

    @property
    def media_position_updated_at(self) -> datetime | None:
        return self._info.position_at if self._info and self._info.powered else None

    @property
    def _in_podcast(self) -> bool:
        return bool(self._info) and playinfo_source(self._info) == PODCAST_MENU_ID

    def _logo_for(self, station_id: str, name: str) -> str | None:
        """Logo of a listed or playing station, when one can be identified."""
        if not self._logos:
            return None
        if station_id.startswith(IR_PREFIX):
            return logo_url(station_id.removeprefix(IR_PREFIX))
        # DAB has no logo id of its own: borrow a same-named internet favourite.
        if station_source(station_id) == DAB_MENU_ID:
            favourites = self.coordinator.stations.get(IR_MENU_ID, [])
            return logo_url(find_rad_id(name, favourites))
        return None

    @property
    def media_image_url(self) -> str | None:
        i = self._info
        if not i or not i.powered:
            return None
        source = playinfo_source(i)
        if source == IR_MENU_ID:
            return self._logo_for(IR_PREFIX + i.raw["cur_play_mx_id"], "")
        if source == DAB_MENU_ID:
            return self._logo_for(f"{DAB_MENU_ID}_", i.raw["title"])
        return None

    @property
    def media_image_hash(self) -> str | None:
        i = self._info
        if not i or not (i.has_album_art or i.has_logo):
            return super().media_image_hash  # from media_image_url
        key = f"{i.has_album_art}|{i.station}|{i.artist}|{i.song}"
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        i = self._info
        if not i:
            return None, None
        kind = "album" if i.has_album_art else "logo" if i.has_logo else None
        if kind is None:
            return await super().async_get_media_image()
        result = await self._client.get_image(kind)
        return result if result else (None, None)

    # -- command helpers ----------------------------------------------------

    async def _run(self, coro) -> None:
        try:
            await coro
        except AirMusicConnectionError as err:
            raise HomeAssistantError(f"Radio did not respond: {err}") from err

    async def _confirm(self) -> None:
        await self.coordinator.async_request_refresh()

    async def _set_power(self, on: bool) -> bool:
        """Toggle power only if a fresh status disagrees. True if toggled."""
        self._client.forget_timing()
        try:
            info = await self._client.get_playinfo(priority=PRIO_COMMAND)
            if info.powered == on:
                self.coordinator.async_set_updated_data(info)
                return False
            await self._client.send_key(KEY_POWER)
        except AirMusicConnectionError as err:
            raise HomeAssistantError(f"Radio did not respond: {err}") from err
        self._client.forget_timing()
        self.coordinator.apply(hold=8, powered=on, state="idle" if on else "off")
        return True

    async def _ensure_on(self) -> None:
        if self._info and self._info.powered:
            return
        if await self._set_power(True):
            await asyncio.sleep(4)  # let the radio finish waking

    # -- commands -----------------------------------------------------------

    async def async_turn_on(self) -> None:
        if await self._set_power(True):
            await self._confirm()

    async def async_turn_off(self) -> None:
        if await self._set_power(False):
            await self._confirm()

    async def _set_volume(self, step: int, muted: bool) -> None:
        """Show the new value at once; send only the latest one to the radio."""
        self._volume_target = (step, muted)
        self.coordinator.apply(hold=2, volume=step, muted=muted)
        async with self._volume_lock:
            if self._volume_target is None:
                return  # an earlier call already sent this value
            step, muted = self._volume_target
            self._volume_target = None
            await self._run(self._client.set_volume(step, muted))
        await self._confirm()

    async def async_set_volume_level(self, volume: float) -> None:
        step = round(max(0.0, min(1.0, volume)) * self._max_vol)
        await self._set_volume(step, bool(self._info and self._info.muted))

    async def async_volume_up(self) -> None:
        cur = (self._info.volume if self._info else None) or 0
        await self.async_set_volume_level(min(self._max_vol, cur + 1) / self._max_vol)

    async def async_volume_down(self) -> None:
        cur = (self._info.volume if self._info else None) or 0
        await self.async_set_volume_level(max(0, cur - 1) / self._max_vol)

    async def async_mute_volume(self, mute: bool) -> None:
        cur = (self._info.volume if self._info else None) or 0
        await self._set_volume(cur, mute)

    async def _play_pause(self, state: str) -> None:
        if self._in_podcast:
            await self._run(self._client.podcast_play_pause())
        else:
            await self._run(self._client.send_key(KEY_PLAY_PAUSE))
        # Restart the progress extrapolation from now.
        self.coordinator.apply(hold=2, state=state, position_at=datetime.now(timezone.utc))
        await self._confirm()

    async def async_media_play(self) -> None:
        if self._info and self._info.state == "paused":
            await self._play_pause("playing")

    async def async_media_pause(self) -> None:
        if self._info and self._info.state in ("playing", "buffering"):
            await self._play_pause("paused")

    async def async_media_seek(self, position: float) -> None:
        if not self._in_podcast:
            raise HomeAssistantError("Only podcasts can be searched through")
        await self._run(self._client.podcast_seek(position))
        self.coordinator.apply(
            hold=3, position=int(position), position_at=datetime.now(timezone.utc)
        )
        await self._confirm()

    async def _skip(self, up: bool) -> None:
        """Next/previous; FM searches for a station, podcasts jump in time."""
        if self._in_podcast:
            await self._run(self._client.podcast_skip(up))
        elif self._info and self.coordinator.in_fm_mode(self._info):
            await self._run(self._client.fm_seek(up))
        else:
            await self._run(self._client.send_key(KEY_NEXT if up else KEY_PREVIOUS))
        await self._confirm()

    async def async_media_next_track(self) -> None:
        await self._skip(True)

    async def async_media_previous_track(self) -> None:
        await self._skip(False)

    async def async_select_source(self, source: str) -> None:
        match = next((s for s in self.coordinator.sources if s.name == source), None)
        if match is None:
            raise HomeAssistantError(f"Unknown source: {source}")
        await self._ensure_on()
        # Internet radio and DAB stay silent until a station is picked.
        station = None
        if match.id in (IR_MENU_ID, DAB_MENU_ID):
            station = self.coordinator.station_for(match.id)
        if station:
            await self._play_station(station.id, station.name)
        elif match.id == IR_MENU_ID:
            raise HomeAssistantError("No internet radio favourite to play")
        else:
            await self._run(self._client.go_child(match.id))
            self.coordinator.current_source_id = match.id
        self.coordinator.apply(hold=3)
        await self._confirm()

    async def _play_station(self, station_id: str, name: str) -> None:
        try:
            played = await self._client.play_station(station_id, name)
        except AirMusicConnectionError as err:
            raise HomeAssistantError(f"Radio did not respond: {err}") from err
        if not played:
            raise HomeAssistantError(f"The radio refused to play {name or station_id}")
        self.coordinator.remember_station(station_id)

    # -- media --------------------------------------------------------------

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        is_source = media_source.is_media_source_id(media_id)
        # Refuse before waking the radio if it has no way to play a URL.
        if is_source or media_id.startswith(("http://", "https://")):
            if not await self._client.has_dlna():
                raise HomeAssistantError(
                    "This radio can't play URLs: its DLNA renderer (port 52525) is not available"
                )
        if is_source:
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            media_id = async_process_play_media_url(self.hass, item.url)
            media_type = MediaType.MUSIC
        await self._ensure_on()

        if media_id.startswith(PODCAST_PREFIX):
            try:
                played = await self._client.play_podcast(media_id)
            except AirMusicConnectionError as err:
                raise HomeAssistantError(f"Radio did not respond: {err}") from err
            if not played:
                raise HomeAssistantError("A podcast needs a valid podid and epsoid")
        elif media_type == MediaType.CHANNEL and (mhz := parse_frequency(media_id)):
            await self._run(self._client.fm_tune(mhz))
            self.coordinator.current_source_id = FM_MENU_ID
        elif media_type == MediaType.CHANNEL:
            # media_id: a station id ("91_1", "ir:54865845", "fm:2") or its name
            station = next(
                (
                    s
                    for stations in self.coordinator.stations.values()
                    for s in stations
                    if media_id in (s.id, s.name)
                ),
                None,
            )
            await self._play_station(
                station.id if station else media_id,
                station.name if station else "",
            )
        elif media_id.startswith(("http://", "https://")):
            url = async_process_play_media_url(self.hass, media_id)
            await self._run(self._client.play_url(url))
        else:
            raise HomeAssistantError(f"Unsupported media: {media_type} {media_id}")
        self.coordinator.apply(hold=3, state="buffering")
        await self._confirm()

    async def async_browse_media(
        self, media_content_type: str | None = None, media_content_id: str | None = None
    ) -> BrowseMedia:
        if media_content_id and media_source.is_media_source_id(media_content_id):
            return await media_source.async_browse_media(self.hass, media_content_id)

        if media_content_id and media_content_id.startswith(FOLDER_PREFIX):
            await self.coordinator.async_refresh_stations()
            return self._source_folder(
                media_content_id.removeprefix(FOLDER_PREFIX), with_children=True
            )

        # The radio may have been off when the integration started.
        if not any(self.coordinator.stations.values()):
            await self.coordinator.async_load_menus()
        children = [
            self._source_folder(source_id)
            for source_id in FOLDER_TITLES
            if self.coordinator.stations.get(source_id)
        ]
        if await self._client.has_dlna():
            try:
                children.append(await media_source.async_browse_media(self.hass, None))
            except Exception:  # noqa: BLE001 - media sources are optional
                pass
        return BrowseMedia(
            title=self.name or "AirMusic",
            media_class=MediaClass.DIRECTORY,
            media_content_id="",
            media_content_type="root",
            can_play=False,
            can_expand=True,
            children=children,
        )

    def _source_folder(self, source_id: str, with_children: bool = False) -> BrowseMedia:
        """The stations of one source, named like the source itself."""
        title = next(
            (s.name for s in self.coordinator.sources if s.id == source_id),
            FOLDER_TITLES.get(source_id, source_id),
        )
        children = None
        if with_children:
            children = [
                BrowseMedia(
                    title=s.name,
                    media_class=MediaClass.CHANNEL,
                    media_content_id=s.id,
                    media_content_type=MediaType.CHANNEL,
                    can_play=True,
                    can_expand=False,
                    thumbnail=self._logo_for(s.id, s.name),
                )
                for s in self.coordinator.stations.get(source_id, [])
            ]
        return BrowseMedia(
            title=title,
            media_class=MediaClass.DIRECTORY,
            media_content_id=f"{FOLDER_PREFIX}{source_id}",
            media_content_type="source",
            can_play=False,
            can_expand=True,
            children=children,
        )
