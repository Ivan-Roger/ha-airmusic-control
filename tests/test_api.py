"""Client tests against the mock radio (no Home Assistant needed)."""

import asyncio
import importlib.util
import pathlib
import sys

import pytest
from aiohttp.test_utils import TestServer

ROOT = pathlib.Path(__file__).parent
# Import api.py standalone, bypassing the package __init__ (needs Home Assistant).
spec = importlib.util.spec_from_file_location(
    "airmusic_api", ROOT.parent / "custom_components/airmusic_control/api.py"
)
api = importlib.util.module_from_spec(spec)
sys.modules["airmusic_api"] = api
spec.loader.exec_module(api)
sys.path.insert(0, str(ROOT))
from mock_radio import MockRadio  # noqa: E402


@pytest.fixture
async def radio():
    mock = MockRadio()
    server = TestServer(mock.app)
    await server.start_server()
    client = api.AirMusicClient(f"127.0.0.1:{server.port}", min_gap=0.0)
    client.art_base_url = client.dlna_url = client.base_url
    mock.client = client
    yield mock
    await client.close()
    await server.close()


async def test_playinfo_and_bare_ampersand(radio):
    info = await radio.client.get_playinfo()
    assert info.powered and info.state == "playing"
    assert info.volume == 10 and info.muted is False
    assert info.station == "Radio & Co" and info.has_logo


async def test_off_state(radio):
    radio.powered = False
    info = await radio.client.get_playinfo()
    assert not info.powered and info.state == "off"


async def test_menus(radio):
    assert [s.name for s in await radio.client.list_sources()] == [
        "DAB/DAB+", "Internet Radio", "AUX", "Bluetooth"]
    stations = await radio.client.list_stations("91")
    assert [(s.id, s.name) for s in stations] == [("91_1", "Jazz & Blues")]


async def test_commands(radio):
    assert await radio.client.send_key(api.KEY_POWER)
    assert not radio.powered
    await radio.client.set_volume(5, True)
    assert (radio.vol, radio.mute) == (5, 1)
    await radio.client.go_child(47)
    await radio.client.play_station("91_1")
    await radio.client.play_url("http://x/a.mp3?a=1&b=2")


async def test_commands_jump_the_queue(radio):
    radio.delay = 0.05
    polls = [asyncio.create_task(radio.client.get_playinfo()) for _ in range(5)]
    await asyncio.sleep(0.01)
    await radio.client.send_key(api.KEY_MUTE)
    await asyncio.gather(*polls)
    radio.log = [p for p in radio.log if p]
    # command runs right after the in-flight poll, before the other queued polls
    assert radio.log.index("/Sendkey?key=8") <= 2


async def test_unreachable():
    client = api.AirMusicClient("127.0.0.1:1", timeout=1)
    with pytest.raises(api.AirMusicConnectionError):
        await client.get_playinfo()
    await client.close()


async def test_title_is_station_name(radio):
    radio.title = "ADO dab+"
    assert (await radio.client.get_playinfo()).station == "ADO dab+"


@pytest.mark.parametrize(("delay", "powered"), [(0.0, True), (0.1, False)])
async def test_sid_7_power_from_latency(radio, delay, powered):
    radio.sid, radio.delay = "7", delay
    radio.client.standby_latency = 0.05
    info = await radio.client.get_playinfo()
    assert info.powered is powered
    assert len(radio.log) == 3


async def test_internet_favourites(radio):
    (fav,) = await radio.client.list_stations("75")
    assert (fav.id, fav.name) == ("ir:5486", "France Inter")
    assert await radio.client.play_station(fav.id, fav.name)
    assert radio.log[-1] == "/PlayGlobeIR?sid=5486&name=France%20Inter&from=F"


async def test_fm_presets(radio):
    (preset,) = await radio.client.list_fm_presets()
    assert (preset.id, preset.name) == ("fm:1", "FM 88.40 MHz")
    assert await radio.client.play_station(preset.id, preset.name)
    assert radio.log[-2:] == ["/gochild?id=5", "/GotoFMfav?fav=1"]


async def test_dab_station_enters_dab_mode_first(radio):
    assert await radio.client.play_station("137_3")
    assert radio.log == ["/gochild?id=91", "/play_stn?id=137_3"]


@pytest.mark.parametrize(
    ("raw", "source"),
    [
        ({"cur_play_mx_id": "5486", "title": "Nova"}, "52"),
        ({"title": "FIP", "Signal": "3"}, "91"),
        ({"file_time": "00:06:25"}, "191"),
        ({"sid": "6"}, None),
    ],
)
def test_source_from_playinfo(raw, source):
    assert api.playinfo_source(api.PlayInfo(raw=raw)) == source


async def test_fm_tune_seek_scan(radio):
    assert await radio.client.fm_tune(101.1)
    assert radio.log[-1] == "/SetFMFreq?freqhigh=101&freqlow=10"
    assert await radio.client.fm_seek(False)
    assert radio.log[-1] == "/SetFMManualsearch?direction=backword"
    assert await radio.client.fm_auto_scan()
    assert radio.log[-2:] == ["/gochild?id=5", "/SetFMAutosearch"]


async def test_fm_status(radio):
    info = api.apply_fm_status(api.PlayInfo(), await radio.client.get_fm_status())
    assert (info.station, info.song, info.frequency) == ("FM 101.10 MHz", "INTER", "101.10")


@pytest.mark.parametrize(
    ("text", "mhz"),
    [("101.1", 101.1), ("88.40 MHz", 88.4), ("fm:2", None), ("91_1", None), ("200.0", None)],
)
def test_parse_frequency(text, mhz):
    assert api.parse_frequency(text) == mhz


async def test_podcasts(radio):
    assert [(s.id, s.name) for s in await radio.client.list_podcasts(recent=True)] == [
        ("36", "Affaires")]
    assert not await radio.client.play_podcast("podcast:podid=36")
    assert await radio.client.play_podcast("podcast:podid=36&epsoid=7&podname=A%20%26%20B")
    assert radio.log[-1] == "/PlayPodcast?podid=36&podname=A%20%26%20B&epsoid=7&epsoname=&from=H"
    await radio.client.podcast_seek(61.7)
    assert radio.log[-1] == "/PlayOP?seek=61"


@pytest.mark.parametrize(("sid", "position"), [("6", 1064), ("9", 1064), ("1", None)])
def test_podcast_progress(sid, position):
    info = api.parse_playinfo(
        f"<result><vol>7</vol><sid>{sid}</sid><playtime_left>00:17:44</playtime_left>"
        "<file_time>00:33:51</file_time></result>")
    assert info.position == position
    assert info.duration == (2031 if position else None)


async def test_init(radio):
    data = await radio.client.get_init("fr")
    assert radio.log[-1] == "/init?language=fr"
    assert api.init_source(data) == "91" and data["mx_cur_play_name"] == "FIP"
    assert api.init_source({"lang": "fr"}) is None


async def test_dlna_detection(radio):
    assert await radio.client.has_dlna()
    radio.client.dlna_url = "http://127.0.0.1:1"
    assert not await radio.client.has_dlna()


def test_station_logos():
    assert api.logo_url("5486") == "https://api.mediayou.net/logo/radio/5486.png"
    assert api.logo_url("0") is None and api.logo_url("../x") is None
    favs = [api.MenuItem(id="ir:5486", name="FIP")]
    assert api.find_rad_id("fip (DAB favourite)", favs) == "5486"
    assert api.find_rad_id("FIP Rock", favs) == "" == api.find_rad_id("", favs)
