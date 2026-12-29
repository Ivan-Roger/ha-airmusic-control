"""A tiny fake AirMusic radio for testing the client and the integration."""

from __future__ import annotations

from aiohttp import web

MENU = """<menu><item_total>4</item_total><item_return>4</item_return>
<item><id>91</id><status>content</status><name>DAB/DAB+</name></item>
<item><id>52</id><status>content</status><name>Internet Radio</name></item>
<item><id>47</id><status>content</status><name>AUX</name></item>
<item><id>3</id><status>content</status><name>Information Center</name></item>
<item><id>104</id><status>content</status><name>Bluetooth</name></item>
<item><id>191</id><status>content</status><name>Podcast</name></item>
<item><id>87</id><status>content</status><name>Local Radio</name></item></menu>"""

FM = """<menu><item><id>1</id><status>file</status><Freq>88.40</Freq></item>
<item><id>2</id><status>emptyfile</status></item></menu>"""

DAB = """<menu><item_total>1</item_total><item_return>1</item_return>
<item><id>91_1</id><status>file</status><name>Jazz &amp; Blues</name></item></menu>"""


FAVS = """<menu><item><rad_id>5486</rad_id><status>file</status><name>France Inter</name></item>
<item><rad_id>0</rad_id><status>emptyfile</status><name>Vide</name></item></menu>"""


class MockRadio:
    def __init__(self) -> None:
        self.powered = True
        self.vol = 10
        self.mute = 0
        self.sid = "6"
        self.log: list[str] = []
        self.delay = 0.0
        self.title = ""
        self.app = web.Application()
        for path, handler in {
            "/playinfo": self.playinfo,
            "/Sendkey": self.sendkey,
            "/setvol": self.setvol,
            "/list": self.list,
            "/gochild": self.gochild,
            "/play_stn": self.ok,
            "/PlayGlobeIR": self.ok,
            "/GetFMFAVlist": self.fm_presets,
            "/GotoFMfav": self.ok,
            "/GetFMStatus": self.fm_status,
            "/PodcastFav": self.podcasts,
            "/PodcastHistory": self.podcasts,
            "/PlayPodcast": self.ok,
            "/PlayOP": self.ok,
            "/SetFMFreq": self.ok,
            "/SetFMManualsearch": self.ok,
            "/SetFMAutosearch": self.ok,
            "/getdlnaname": self.name,
            "/init": self.init,
            "/GetSystemInfo": self.sysinfo,
        }.items():
            self.app.router.add_get(path, handler)
        self.app.router.add_post("/AVTransport/Control", self.ok)

    async def _note(self, request: web.Request) -> None:
        import asyncio

        self.log.append(request.path_qs)
        if self.delay:
            await asyncio.sleep(self.delay)

    async def playinfo(self, request):
        await self._note(request)
        if not self.powered:
            return web.Response(text="<result><rt>FAIL</rt></result>")
        if self.title:
            return web.Response(
                text=f"<result><vol>{self.vol}</vol><mute>0</mute><sid>6</sid>"
                f"<title>{self.title}</title></result>"
            )
        return web.Response(
            text=f"<result><sid>{self.sid}</sid><vol>{self.vol}</vol><mute>{self.mute}</mute>"
            "<station_info>Radio &amp; Co</station_info><artist>Art</artist><song>Tune</song>"
            "<logo_img>1</logo_img></result>"
        )

    async def sendkey(self, request):
        await self._note(request)
        if request.query["key"] == "7":
            self.powered = not self.powered
        if request.query["key"] == "29":
            self.sid = "9" if self.sid == "6" else "6"
        return web.Response(text="<result><rt>OK</rt></result>")

    async def setvol(self, request):
        await self._note(request)
        self.vol = int(request.query["vol"])
        self.mute = int(request.query.get("mute", 0))
        return web.Response(text=f"<result><vol>{self.vol}</vol><mute>{self.mute}</mute></result>")

    async def list(self, request):
        await self._note(request)
        return web.Response(text=DAB if request.query["id"] == "91" else FAVS if request.query["id"] == "75" else MENU)

    async def gochild(self, request):
        await self._note(request)
        return web.Response(text=f"<result><id>{request.query['id']}</id></result>")

    async def fm_presets(self, request):
        await self._note(request)
        return web.Response(text=FM)

    async def fm_status(self, request):
        await self._note(request)
        return web.Response(
            text="<result><RDS> INTER </RDS><Search>FALSE</Search><Freq>101.10</Freq></result>"
        )

    async def podcasts(self, request):
        await self._note(request)
        return web.Response(
            text="<menu><item><id>36</id><name>Affaires</name></item>"
            "<item><id>0</id><status>emptyfile</status><name>Vide</name></item></menu>"
        )

    async def init(self, request):
        await self._note(request)
        return web.Response(
            text="<result><id>1</id><lang>fr</lang><mx_cur_play_menu>137</mx_cur_play_menu>"
            "<mx_cur_play_name>FIP</mx_cur_play_name></result>"
        )

    async def ok(self, request):
        await self._note(request)
        return web.Response(text="<result><rt>OK</rt></result>")

    async def name(self, request):
        await self._note(request)
        return web.Response(text="<result><name>IR200</name></result>")

    async def sysinfo(self, request):
        await self._note(request)
        return web.Response(text="<menu><wifi_info><MAC>aabbccddeeff</MAC></wifi_info></menu>")
