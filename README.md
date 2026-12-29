# AirMusic Control

Home Assistant custom integration for radios that speak the legacy **AirMusic** HTTP API
(Frontier Silicon–based sets such as the Oakcastle IR100/IR200, Majority, Dabman…).
Written from the community-documented protocol ([RobinMeis/AirMusic](https://github.com/RobinMeis/AirMusic));
it does not depend on any other Home Assistant integration.

## Install
**Marketplace** (Home Assistant 2026.11 or later): open *Settings → Marketplace*, choose
*Add from link* and enter this repository's GitHub URL. A GitHub sign-in is required.

**Manual:** copy `custom_components/airmusic_control` to your HA `config/custom_components/`.

Then restart, go to *Settings → Devices & services → Add integration → AirMusic Control*
and enter the radio's IP.

## What you get (one `media_player` per radio)
- On/off, volume set/step/mute (deterministic: uses `setvol`, not toggle keys), play/pause, next/previous
- **Source** = the radio's own top-level modes (Internet Radio, Local Radio, DAB, FM, AUX, Bluetooth, Spotify…),
  read from the radio's menu — so it is not limited to internet radio
- Selecting *Internet Radio* or *DAB* plays the last station, or the first favourite
- Media browser with one folder per source (internet radio favourites, FM presets, DAB favourites
  and stations), playable as `media_content_type: channel`
- Play a URL / media-source item (including text-to-speech), only on radios with a DLNA renderer
  (port 52525). The FS2260 test radio has none, so this is untested on real hardware
- FM: next/previous search for the next station; tune with `media_content_type: channel` and a
  frequency (`101.1`); the frequency and broadcast text are shown (attribute `fm_frequency`)
- *FM auto-scan* button (replaces the radio's FM presets)
- Podcasts: progress and seeking, play/pause, next/previous jump 30 s forward or 15 s back.
  A known episode can be played with `media_content_id: "podcast:podid=<id>&epsoid=<id>&podname=<name>"`
- With *Radio language* set, the last podcast episode is kept in the `last_podcast` attribute;
  pass it as `media_content_id` to resume it
- Station logos for internet radio, and for DAB stations named like one of your internet
  favourites. They are downloaded from mediayou.net (the official app's portal), which therefore
  sees the station's id; turn off with the *station logos* option
- Now-playing station / artist / title and artwork when the radio provides them (artwork unverified)

## Why it is more responsive
The radio's web server is single-threaded and slow. This integration:
1. serialises requests with a **priority queue** — your commands overtake background polling;
2. uses a short (0.15 s, configurable) gap, and sends only the latest value while you drag the volume slider;
3. polls only `/playinfo` (one cheap request) every 6 s; menus are cached; no per-poll DLNA/SOAP calls;
4. updates state **optimistically** and confirms with one debounced refresh.

## Options
*Radio language* — see below. Off by default.

*Maximum volume step* — the radio's volume range is 0–N. Reports differ (15 or 30);
the default is 30. If setting 50 % gives full volume, set it to 15.
Polling interval and request gap are also adjustable.

## Known limitations / needs hardware validation
- Measured on an FS2260 radio: each request takes about 1.5 s (sometimes 3.5 s), one at a time.
  That is the floor for how fast the radio reacts.
- By default the current source is only known for internet radio, DAB and podcasts (from
  `/playinfo`); otherwise the last one selected from Home Assistant is shown. Set the *Radio
  language* option to read source and station with `/init`. **Choose the language the radio already
  uses**: `/init` also sets it. `/init` also wakes a radio in standby, so it is only called while
  something is loaded.
- Power is a toggle key. On FS2260 firmware `sid 7` means either standby or on-but-silent, with
  identical replies from every endpoint tried; the integration tells them apart by response time
  (median about 1.4-1.6 s in standby, under 0.9 s on). This is a heuristic: a slow network or
  different firmware can fool it.
- Podcast and Local Radio aren't offered as sources: selecting them doesn't change the audio.
- The API is undocumented; `artist`, `song` and artwork fields were not seen on the FS2260. Enable debug logging for `custom_components.airmusic_control` and
  share `/playinfo` output from your IR200 to refine.

## Roadmap

### To verify
- [ ] Check setup, options and all controls in Home Assistant (it loads and shows the player).
- [ ] URL and media source playback on a radio that has DLNA.
- [ ] FM presets, tuning and seek from Home Assistant (verified with the client only).
- [ ] Podcasts from Home Assistant: playback, controls, progress bar (verified with stand-ins).
- [ ] FM auto-scan and its button on real hardware (not run: it replaces the saved presets).
- [ ] Play/pause and next/previous on real hardware.

### Source selection
- [ ] Check it from Home Assistant (verified with the client and stand-ins for Home Assistant).
- [ ] Detect Bluetooth with nothing connected: `/init` reports nothing loaded.
- [ ] Turn on with `/init` instead of the power toggle when a language is set (it only ever wakes).

### To add
- [ ] List favourite and recent podcast shows in the media browser.
- [ ] Start any podcast from Home Assistant: the radio has no episode lists. The app probably gets
  them from airable (not verified).
- [ ] Save and delete favourites (`/SaveGlobeIR`, `/AddPodcastFav`, `/delfav?item=1&mode=191`).
- [ ] Browse all internet radios, not just favourites. The app probably gets the list from the
  airable portal (not verified; this traffic does not go through the proxy).
- [ ] Browse local radio.
- [ ] Artwork beyond station logos: podcasts, FM and song covers.
- [ ] Check station logos in Home Assistant (verified with stand-ins).
- [ ] Sleep timer (remote key 12, untested).

## Development
```bash
pip install pytest pytest-asyncio aiohttp
pytest tests/test_api.py
```

## Capturing the official app's API calls
`tools/proxy.py` forwards ports 80, 8080 and 52525 to the radio and logs every request and reply
to `airmusic-proxy.log`. Run it on a computer on the radio's network (on Windows, not inside WSL):

```
python -I tools\proxy.py <radio-ip> --listen <this-pc-ip>
```

The app finds radios over Bonjour; pick the one starting with **Proxy** (the radio must be on). Allow Python through the firewall when asked.
