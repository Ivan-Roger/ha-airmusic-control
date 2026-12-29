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
- Internet radio favourites, DAB favourites and DAB stations in the media browser, playable as
  `media_content_type: channel`
- Play any URL / media-source item via the radio's DLNA renderer (falls back to `/LocalPlay`);
  not verified on real hardware, see [Roadmap](#roadmap)
- Now-playing station / artist / title and artwork when the radio provides them (artwork unverified)

## Why it is more responsive
The radio's web server is single-threaded and slow. This integration:
1. serialises requests with a **priority queue** — your commands overtake background polling;
2. uses a short (0.15 s, configurable) gap, and sends only the latest value while you drag the volume slider;
3. polls only `/playinfo` (one cheap request) every 6 s; menus are cached; no per-poll DLNA/SOAP calls;
4. updates state **optimistically** and confirms with one debounced refresh.

## Options
*Maximum volume step* — the radio's volume range is 0–N. Reports differ (15 or 30);
the default is 30. If setting 50 % gives full volume, set it to 15.
Polling interval and request gap are also adjustable.

## Known limitations / needs hardware validation
- Measured on an FS2260 radio: each request takes about 1.5 s (sometimes 3.5 s), one at a time.
  That is the floor for how fast the radio reacts.
- `/init` is never called: it changes the radio's language. The source shown is the last one
  selected from Home Assistant.
- Power is a toggle key. On FS2260 firmware `sid 7` means either standby or on-but-silent, with
  identical replies; the integration tells them apart by response time (about 1.9 s in standby,
  0.8 s on). This is a heuristic: a slow network or different firmware can fool it.
- Switching mode uses `/gochild?id=<menu id>`; what plays afterwards is up to the radio.
- The API is undocumented; `artist`, `song` and artwork fields were not seen on the FS2260. Enable debug logging for `custom_components.airmusic_control` and
  share `/playinfo` output from your IR200 to refine.

## Roadmap

### To verify
- [ ] Run the integration inside Home Assistant (setup, options, all controls). It never has been.
- [ ] Play a URL or media source, including text-to-speech. The DLNA port (52525) was closed on the
  test radio, and the `/LocalPlay` fallback is untested.
- [ ] Artwork. Its port (8080) was closed too, so it probably won't show.
- [ ] Play/pause and next/previous on real hardware.

### Source selection
- [ ] *Internet Radio* only opens the radio's menu (`/gochild?id=52`). Play the last or first
  favourite instead.
- [ ] *Podcast* and *Radio locale* are listed as sources but are probably just menus (untested).
  Move them to the media browser.
- [ ] Update the source when a station is played from the media browser.
- [ ] Follow source changes made on the radio or in the app, as far as `/playinfo` allows.
- [ ] Check that *DAB* starts playing when selected (it stayed silent in one test).

### To add
- [ ] FM presets. The app lists them (`/GetFMFAVlist`); how it plays one is unknown and needs a capture.
- [ ] FM tuning, seek and station name (`/GetFMStatus`, `/SetFMManualsearch`).
- [ ] Podcasts: favourites, history and playback (`/PodcastFav`, `/PodcastHistory`, `/PlayPodcast`).
- [ ] Browse internet radio and local radio, not just favourites.
- [ ] Sleep timer (remote key 12, untested).
- [ ] Folders in the media browser instead of one flat list.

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
