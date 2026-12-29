"""Async client for the legacy "AirMusic" HTTP API (Frontier Silicon, old firmware).

The radio's embedded HTTP server is tiny and single threaded, so:

* every request is serialised through a priority gate (user commands jump
  ahead of background polling),
* a short pause is enforced after each request (configurable),
* no persistent TCP connections are kept (the firmware drops them anyway).

This module intentionally does not import Home Assistant.
"""

from __future__ import annotations

import asyncio
import base64
import heapq
import itertools
import logging
import re
import statistics
import time
import xml.etree.ElementTree as ET
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Credentials hard-coded in the official AirMusic phone app. The firmware
# accepts requests without them, but we send them for compatibility.
APP_USERNAME = "su3g4go6sk7"
APP_PASSWORD = "ji39454xu/^"

PRIO_COMMAND = 0
PRIO_POLL = 5
PRIO_BACKGROUND = 9

# Remote control key ids (/Sendkey?key=N)
KEY_HOME = 1
KEY_UP = 2
KEY_DOWN = 3
KEY_LEFT = 4
KEY_RIGHT = 5
KEY_ENTER = 6
KEY_POWER = 7
KEY_MUTE = 8
KEY_VOL_UP = 9
KEY_VOL_DOWN = 10
KEY_SLEEP = 12
KEY_PLAY_PAUSE = 29
KEY_NEXT = 31
KEY_PREVIOUS = 32
KEY_MODE = 28

# playinfo <sid> -> normalised play state
SID_STATES = {
    "1": "idle",
    "2": "buffering",
    "5": "buffering",
    "6": "playing",
    "7": "idle",
    "9": "paused",
    "12": "idle",
    "14": "idle",
}

# Main-menu entries that are not audio sources.
NON_SOURCE_MENUS = {"information center", "configuration", "setup", "settings"}
# Podcast and Local Radio only open a menu: the audio doesn't change.
BROWSE_MENU_IDS = {"87", "191"}
IR_MENU_ID = "52"
DAB_MENU_ID = "91"
PODCAST_MENU_ID = "191"
FM_MIN_MHZ, FM_MAX_MHZ = 87.5, 108.0

DAB_MENU_PREFIX = "dab"
DAB_FAVORITES_MENU_ID = "137"
IR_FAVORITES_MENU_ID = "75"
# Our own id prefix for internet radio favourites, which have no menu id.
IR_PREFIX = "ir:"
FM_MENU_ID = "5"
# Our own id prefix for FM presets (preset numbers, not menu ids).
FM_PREFIX = "fm:"
# Our own prefix for a podcast episode: "podcast:podid=..&epsoid=..[&podname=..]"
PODCAST_PREFIX = "podcast:"

# FS2260 firmware reports sid 7 both in standby and when on but silent, with
# identical replies. Only the speed differs: about 1.9 s in standby and 0.8 s
# when on, so the median of the last few status requests tells them apart.
SID_AMBIGUOUS = "7"
STANDBY_LATENCY = 1.15
LATENCY_SAMPLES = 3


class AirMusicError(Exception):
    """Base error."""


class AirMusicConnectionError(AirMusicError):
    """The radio could not be reached or returned garbage."""


@dataclass
class MenuItem:
    """One entry of a /list response."""

    id: str
    name: str
    status: str = ""
    rad_id: str = ""  # set for internet radio favourites only
    freq: str = ""  # set for FM presets only

    @property
    def is_empty(self) -> bool:
        return self.status.lower().startswith("empty") or not self.name


@dataclass
class PlayInfo:
    """Parsed /playinfo (or /background_play_status) response."""

    powered: bool = True
    state: str = "idle"  # idle | buffering | playing | paused
    sid: str | None = None
    volume: int | None = None
    muted: bool | None = None
    station: str = ""
    artist: str = ""
    song: str = ""
    has_album_art: bool = False
    has_logo: bool = False
    frequency: str = ""  # MHz, FM only
    position: int | None = None  # seconds, podcasts only
    duration: int | None = None
    position_at: datetime | None = None
    raw: dict[str, str] = field(default_factory=dict)


def _sanitize(text: str) -> str:
    """Escape bare ampersands that some firmware emits in metadata."""
    return re.sub(
        r"<!\[CDATA\[.*?\]\]>|<!--.*?-->|<\?.*?\?>|"
        r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)",
        lambda m: "&amp;" if m.group(0) == "&" else m.group(0),
        text,
        flags=re.DOTALL,
    )


def parse_xml(text: str | None) -> ET.Element | None:
    """Parse a radio response; return None when it is not usable XML."""
    if not text:
        return None
    text = text.strip().lstrip("﻿")
    # Drop an XML declaration: it may declare an encoding for a str input.
    text = re.sub(r"^<\?xml[^>]*\?>", "", text).strip()
    for candidate in (text, _sanitize(text)):
        try:
            return ET.fromstring(candidate)
        except ET.ParseError:
            continue
    return None


def _flat(root: ET.Element) -> dict[str, str]:
    """Flatten an element's descendants into {tag: text} (first wins)."""
    out: dict[str, str] = {}
    for el in root.iter():
        if el is root or len(el):
            continue
        out.setdefault(el.tag, (el.text or "").strip())
    return out


def parse_clock(text: str) -> int | None:
    """Seconds in "HH:MM:SS"."""
    match = re.fullmatch(r"(\d+):(\d\d):(\d\d)", text.strip())
    if not match:
        return None
    hours, minutes, seconds = map(int, match.groups())
    return hours * 3600 + minutes * 60 + seconds


def parse_playinfo(text: str | None) -> PlayInfo | None:
    """Parse /playinfo. Returns None if the response is unusable."""
    root = parse_xml(text)
    if root is None:
        return None
    data = _flat(root)
    info = PlayInfo(raw=data)
    # A powered-off radio answers <rt>FAIL</rt> (or INVALID_CMD on some units).
    if data.get("rt") in ("FAIL", "INVALID_CMD") or "sid" not in data and "vol" not in data:
        info.powered = False
        info.state = "off"
        return info
    info.sid = data.get("sid")
    info.state = SID_STATES.get(info.sid or "", "idle")
    try:
        info.volume = int(data["vol"])
    except (KeyError, ValueError):
        pass
    if data.get("mute") in ("0", "1"):
        info.muted = data["mute"] == "1"
    info.station = data.get("station_info") or data.get("title", "")
    info.artist = data.get("artist", "")
    info.song = data.get("song") or data.get("RDS", "")
    info.has_album_art = "album_img" in data
    info.has_logo = "logo_img" in data
    # While buffering (and when an episode fails) these values are garbage.
    if info.state in ("playing", "paused") and "file_time" in data:
        info.duration = parse_clock(data["file_time"])
        # Despite its name, playtime_left is the elapsed time.
        info.position = parse_clock(data.get("playtime_left", ""))
        info.position_at = datetime.now(timezone.utc)
    return info


def parse_menu(text: str | None) -> list[MenuItem]:
    root = parse_xml(text)
    if root is None:
        return []
    items = []
    for item in root.iter("item"):
        items.append(
            MenuItem(
                id=(item.findtext("id") or "").strip(),
                name=(item.findtext("name") or "").strip(),
                status=(item.findtext("status") or "").strip(),
                rad_id=(item.findtext("rad_id") or "").strip(),
                freq=(item.findtext("Freq") or "").strip(),
            )
        )
    return items


def station_source(station_id: str) -> str | None:
    """Menu id of the source a station id belongs to."""
    if station_id.startswith(IR_PREFIX):
        return IR_MENU_ID
    if station_id.startswith(FM_PREFIX):
        return FM_MENU_ID
    if station_id.startswith((f"{DAB_MENU_ID}_", f"{DAB_FAVORITES_MENU_ID}_")):
        return DAB_MENU_ID
    return None


def playinfo_source(info: PlayInfo) -> str | None:
    """Menu id of the current source, when /playinfo gives it away.

    FM, AUX and Bluetooth reply with bare status, so they can't be detected.
    """
    if info.raw.get("cur_play_mx_id"):
        return IR_MENU_ID
    if "file_time" in info.raw:
        return PODCAST_MENU_ID
    if "Signal" in info.raw and info.raw.get("title"):
        return DAB_MENU_ID
    return None


def parse_frequency(text: str) -> float | None:
    """A frequency such as "101.1" or "101.1 MHz"; None for anything else."""
    match = re.fullmatch(r"\s*(\d{2,3}\.\d{1,2})\s*(?:mhz)?\s*", text, re.IGNORECASE)
    if match and FM_MIN_MHZ <= float(match[1]) <= FM_MAX_MHZ:
        return float(match[1])
    return None


def init_source(data: dict[str, str]) -> str | None:
    """Menu id of the current source in an /init reply, if anything is loaded."""
    menu = data.get("mx_cur_play_menu")
    # Favourites menus stand for their source.
    return {
        DAB_FAVORITES_MENU_ID: DAB_MENU_ID,
        IR_FAVORITES_MENU_ID: IR_MENU_ID,
    }.get(menu, menu) or None


def logo_url(rad_id: str) -> str | None:
    """Public station logo on the portal the phone app uses (no credentials)."""
    if not rad_id.isdigit() or rad_id == "0":
        return None
    return f"https://api.mediayou.net/logo/radio/{rad_id}.png"


def find_rad_id(name: str, favourites: list[MenuItem]) -> str:
    """rad_id of the internet favourite named like a station (e.g. on DAB)."""
    wanted = name.removesuffix(" (DAB favourite)").strip().casefold()
    return next(
        (
            f.id.removeprefix(IR_PREFIX)
            for f in favourites
            if wanted and f.name.strip().casefold() == wanted
        ),
        "",
    )


def apply_fm_status(info: PlayInfo, fm: dict[str, str]) -> PlayInfo:
    """Add /GetFMStatus to a status: /playinfo says nothing about FM."""
    freq = fm.get("Freq", "")
    if not freq:
        return info
    return replace(
        info,
        frequency=freq,
        station=f"FM {freq} MHz",
        song=" ".join(fm.get("RDS", "").split()),  # broadcast text
        state="buffering" if fm.get("Search") == "TRUE" else info.state,
    )


class _Gate:
    """Priority-ordered, rate-limited mutual exclusion."""

    def __init__(self, min_gap: float) -> None:
        self.min_gap = min_gap
        self._queue: list[tuple[int, int, asyncio.Future[None]]] = []
        self._counter = itertools.count()
        self._busy = False
        self._next_allowed = 0.0

    def _grant_next(self) -> None:
        if self._busy:
            return
        while self._queue:
            _, _, fut = heapq.heappop(self._queue)
            if fut.cancelled():
                continue
            self._busy = True
            fut.set_result(None)
            return

    async def acquire(self, priority: int) -> None:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        heapq.heappush(self._queue, (priority, next(self._counter), fut))
        self._grant_next()
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # Granted at the same moment we were cancelled.
                self.release()
            raise
        delay = self._next_allowed - loop.time()
        if delay > 0:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                self.release()
                raise

    def release(self) -> None:
        self._next_allowed = asyncio.get_running_loop().time() + self.min_gap
        self._busy = False
        self._grant_next()

    def pending(self, max_priority: int) -> int:
        return sum(1 for p, _, f in self._queue if p <= max_priority and not f.cancelled())


class AirMusicClient:
    """Client for one radio."""

    def __init__(
        self,
        host: str,
        *,
        min_gap: float = 0.15,
        timeout: float = 10.0,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.host = host
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._owns_session = session is None
        self._session = session
        self._gate = _Gate(min_gap)
        self._status_times: deque[float] = deque(maxlen=LATENCY_SAMPLES)
        self._last_duration = 0.0
        self.standby_latency = STANDBY_LATENCY
        self._auth_header = "Basic " + base64.b64encode(
            f"{APP_USERNAME}:{APP_PASSWORD}".encode()
        ).decode()
        self.base_url = f"http://{host}"
        self.art_base_url = f"http://{host}:8080"
        self.dlna_url = f"http://{host}:52525"

    # -- plumbing -----------------------------------------------------------

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(force_close=True, limit_per_host=2),
                timeout=self._timeout,
            )
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()

    def has_pending_commands(self) -> bool:
        return self._gate.pending(PRIO_COMMAND) > 0

    async def _fetch(
        self,
        method: str,
        url: str,
        *,
        priority: int,
        binary: bool = False,
        auth: bool = True,
        **kwargs: Any,
    ) -> Any:
        await self._gate.acquire(priority)
        started = time.monotonic()
        try:
            headers = dict(kwargs.pop("headers", None) or {})
            if auth:
                headers["Authorization"] = self._auth_header
            async with self._get_session().request(
                method,
                url,
                timeout=self._timeout,
                headers=headers,
                **kwargs,
            ) as resp:
                resp.raise_for_status()
                if binary:
                    return await resp.read(), resp.content_type
                return await resp.text(errors="replace")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise AirMusicConnectionError(f"{type(err).__name__}: {err}") from err
        finally:
            self._last_duration = time.monotonic() - started
            self._gate.release()

    async def get(self, path: str, *, priority: int = PRIO_COMMAND) -> str:
        """GET an API path (including query string) and return the body."""
        return await self._fetch("GET", f"{self.base_url}{path}", priority=priority)

    @staticmethod
    def _is_ok(text: str) -> bool:
        root = parse_xml(text)
        if root is None:
            return False
        if root.tag == "result" and not len(root):
            return (root.text or "").strip().upper() == "OK"
        rt = root.findtext("rt")
        return rt is None or rt.strip().upper() == "OK"

    # -- status -------------------------------------------------------------

    async def _read_playinfo(self, priority: int) -> PlayInfo:
        text = await self.get("/playinfo", priority=priority)
        self._status_times.append(self._last_duration)
        info = parse_playinfo(text)
        if info is None:
            raise AirMusicConnectionError("Unparseable /playinfo response")
        return info

    def forget_timing(self) -> None:
        """Drop latency samples, e.g. after the power state may have changed."""
        self._status_times.clear()

    async def get_playinfo(self, *, priority: int = PRIO_POLL) -> PlayInfo:
        info = await self._read_playinfo(priority)
        if info.sid != SID_AMBIGUOUS:
            return info
        while len(self._status_times) < LATENCY_SAMPLES:
            info = await self._read_playinfo(priority)
        if statistics.median(self._status_times) > self.standby_latency:
            info.powered = False
            info.state = "off"
        return info

    async def get_device_name(self) -> str | None:
        root = parse_xml(await self.get("/getdlnaname", priority=PRIO_BACKGROUND))
        name = root.findtext("name") if root is not None else None
        return name.strip() if name else None

    async def get_system_info(self) -> dict[str, str]:
        root = parse_xml(await self.get("/GetSystemInfo", priority=PRIO_BACKGROUND))
        return _flat(root) if root is not None else {}

    async def get_init(self, language: str, *, priority: int = PRIO_POLL) -> dict[str, str]:
        """Current source and station.

        This also sets the radio's language: pass the one it already uses.
        It WAKES a radio in standby: only call it when /playinfo proves the
        radio is on (sid other than 7).
        """
        root = parse_xml(
            await self.get(f"/init?language={quote(language)}", priority=priority)
        )
        return _flat(root) if root is not None else {}

    # -- menus --------------------------------------------------------------

    async def list_menu(
        self, menu_id: str | int = 1, *, start: int = 1, count: int = 250,
        priority: int = PRIO_BACKGROUND,
    ) -> list[MenuItem]:
        text = await self.get(
            f"/list?id={quote(str(menu_id))}&start={start}&count={count}", priority=priority
        )
        return parse_menu(text)

    async def list_sources(self) -> list[MenuItem]:
        """Top-level menu entries that are usable as input sources."""
        return [
            i
            for i in await self.list_menu(1)
            if i.id and i.name and i.name.lower() not in NON_SOURCE_MENUS
            and i.id not in BROWSE_MENU_IDS
        ]

    async def list_stations(self, menu_id: str) -> list[MenuItem]:
        """Playable stations of a menu (ids like "91_1"), e.g. DAB."""
        items = await self.list_menu(menu_id)
        for item in items:
            if item.rad_id and item.status == "file":
                item.id = IR_PREFIX + item.rad_id
        return [i for i in items if i.id and i.status == "file" and i.name]

    async def list_fm_presets(self) -> list[MenuItem]:
        """Saved FM presets (ids like "fm:2"), named after their frequency."""
        text = await self.get("/GetFMFAVlist", priority=PRIO_BACKGROUND)
        return [
            MenuItem(id=f"{FM_PREFIX}{i.id}", name=f"FM {i.freq} MHz", freq=i.freq)
            for i in parse_menu(text)
            if i.id and i.freq and i.status == "file"
        ]

    async def get_fm_status(self, *, priority: int = PRIO_POLL) -> dict[str, str]:
        root = parse_xml(await self.get("/GetFMStatus", priority=priority))
        return _flat(root) if root is not None else {}

    async def list_podcasts(self, *, recent: bool) -> list[MenuItem]:
        """Favourite or recently played shows (not episodes), newest first."""
        path = "/PodcastHistory" if recent else "/PodcastFav"
        text = await self.get(f"{path}?start=1&count=50", priority=PRIO_BACKGROUND)
        return [i for i in parse_menu(text) if i.id not in ("", "0") and i.name]

    # -- commands -----------------------------------------------------------

    async def play_podcast(self, episode: str) -> bool:
        """Play "podcast:podid=..&epsoid=..&podname=..&epsoname=.."."""
        args = {k: v[0] for k, v in parse_qs(episode.removeprefix(PODCAST_PREFIX)).items()}
        if not args.get("podid") or not args.get("epsoid"):
            return False  # without an episode the radio buffers forever
        query = "&".join(
            f"{key}={quote(args.get(key, ''), safe='')}"
            for key in ("podid", "podname", "epsoid", "epsoname")
        )
        return self._is_ok(await self.get(f"/PlayPodcast?{query}&from=H"))

    async def podcast_play_pause(self) -> None:
        await self.get("/PlayOP?cmd=PlayPause")

    async def podcast_skip(self, forward: bool) -> None:
        """30 s forward or 15 s back."""
        await self.get(f"/PlayOP?cmd={'Forward30' if forward else 'Backward15'}")

    async def podcast_seek(self, seconds: float) -> None:
        await self.get(f"/PlayOP?seek={max(0, int(seconds))}")

    async def fm_tune(self, mhz: float) -> bool:
        await self.go_child(FM_MENU_ID)
        high, low = divmod(round(mhz * 100), 100)
        return self._is_ok(await self.get(f"/SetFMFreq?freqhigh={high}&freqlow={low:02d}"))

    async def fm_seek(self, up: bool) -> bool:
        """Search for the next station."""
        direction = "forword" if up else "backword"  # sic
        return self._is_ok(await self.get(f"/SetFMManualsearch?direction={direction}"))

    async def fm_auto_scan(self) -> bool:
        """Scan the whole band. This overwrites the FM presets."""
        await self.go_child(FM_MENU_ID)
        return self._is_ok(await self.get("/SetFMAutosearch"))

    async def send_key(self, key: int) -> bool:
        return self._is_ok(await self.get(f"/Sendkey?key={key}"))

    async def set_volume(self, volume: int, muted: bool = False) -> None:
        await self.get(f"/setvol?vol={int(volume)}&mute={1 if muted else 0}")

    async def go_child(self, menu_id: str | int) -> None:
        await self.get(f"/gochild?id={quote(str(menu_id))}")

    async def back(self) -> None:
        await self.get("/back")

    async def play_station(self, station_id: str, name: str = "") -> bool:
        """Play an id from list_stations() or list_fm_presets()."""
        if station_id.startswith(IR_PREFIX):
            rad_id = quote(station_id.removeprefix(IR_PREFIX))
            path = f"/PlayGlobeIR?sid={rad_id}&name={quote(name)}&from=F"
        elif station_id.startswith(FM_PREFIX):
            # Like the app, enter FM mode before picking the preset.
            await self.go_child(FM_MENU_ID)
            path = f"/GotoFMfav?fav={quote(station_id.removeprefix(FM_PREFIX))}"
        else:
            # Without entering DAB mode first, the station may stay buffering.
            if station_source(station_id) == DAB_MENU_ID:
                await self.go_child(DAB_MENU_ID)
            path = f"/play_stn?id={quote(station_id)}"
        # The reply has two root elements, so it isn't parsed as XML.
        return "OK" in await self.get(path)

    async def add_station(self, name: str, url: str) -> bool:
        return self._is_ok(
            await self.get(f"/AddRadioStation?name={quote(name)}&url={quote(url, safe='')}")
        )

    # -- DLNA (port 52525) --------------------------------------------------

    async def _soap(self, action: str, args: str) -> None:
        body = (
            '<?xml version="1.0"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">'
            f"<InstanceID>0</InstanceID>{args}</u:{action}></s:Body></s:Envelope>"
        )
        await self._fetch(
            "POST",
            f"{self.dlna_url}/AVTransport/Control",
            priority=PRIO_COMMAND,
            auth=False,
            data=body.encode(),
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"',
            },
        )

    async def has_dlna(self) -> bool:
        """Whether URLs can be played: some firmware has no DLNA renderer."""
        address = urlsplit(self.dlna_url)
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(address.hostname, address.port), timeout=3
            )
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        return True

    async def play_url(self, url: str) -> None:
        """Play an arbitrary audio URL through the radio's DLNA renderer."""
        from xml.sax.saxutils import escape

        await self._soap(
            "SetAVTransportURI",
            f"<CurrentURI>{escape(url)}</CurrentURI><CurrentURIMetaData></CurrentURIMetaData>",
        )
        await self._soap("Play", "<Speed>1</Speed>")

    # -- artwork ------------------------------------------------------------

    async def get_image(self, kind: str) -> tuple[bytes, str] | None:
        """Fetch 'album' or 'logo' artwork (served on port 8080)."""
        name = "album.jpg" if kind == "album" else "playlogo.jpg"
        try:
            return await self._fetch(
                "GET", f"{self.art_base_url}/{name}", priority=PRIO_BACKGROUND, binary=True
            )
        except AirMusicConnectionError:
            return None
