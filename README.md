# Stereo Live Decoder

A controlled end-to-end prototype of an embedded video provider feeding the Linux FFmpeg decoder. The iPhone PWA still performs stereo duplication and lens correction.

## Pipeline

1. An independent FFmpeg producer encodes a silent, generated test pattern into a rolling HLS playlist.
2. A loopback-only HTTP provider serves an HTML player document with an explicit `<link rel="media-source" type="application/vnd.apple.mpegurl" href="media/index.m3u8">` declaration and a native HLS video element.
3. The decoder requests the embed HTML, resolves its **published** media link, and opens that same playlist over HTTP with FFmpeg.
4. FFmpeg decodes and re-encodes the media in one process, maintaining its aspect ratio and producing monoscopic H.264/AAC HLS at `/live.m3u8`.
5. Stereo Cinema plays the result and applies headset optics locally.

The demo is an original, controlled iframe/HLS fixture, not a copy of a third-party streaming service or its assets. It does not implement hidden media discovery, intercept browser requests, access third-party iframe URLs, or bypass playback restrictions. The provider contract is intentionally explicit. Both encoders run only because this prototype includes the source provider; a separately hosted authorized provider would already supply its source HLS.

## Run and test

Python 3.10+ and FFmpeg with libx264:

```sh
python3 service.py
python3 smoke.py
PLAYBACK_BUFFER_SECONDS=0 python3 smoke.py
```

The last test exercises startup with the buffer disabled. Docker build uses the included Dockerfile. Docker Compose can run the service with `docker compose up -d --build` if the compose file is present.

- `GET /demo/`: demo host page with an iframe.
- `GET /demo/embed`: the provider player document.
- `GET /demo/media/index.m3u8`: the producer's HLS playlist.
- `GET /live.m3u8`: the separate decoder output.
- `GET /segmentXXXXXXXXX.ts`: decoded output segments.
- `GET /health`: health, dimension, input kind, layout, and private provider request counters. Check that embed, playlist, and segment counters are positive to establish that the decoder really read the provider.

The `/demo` routes are available only for the synthetic test source. The service does not accept caller-supplied player URLs or remote requests via HTTP parameters. Native HLS playback is intended for Safari. Higher latency is expected due to the two live HLS stages in this local prototype.

## Playback buffer

By default, the service waits for 12 seconds of finished output segments before serving `/live.m3u8`. The HLS playlist asks players to start about 12 seconds behind the output live edge so they can fetch ahead. The output page waits for the playlist to be ready, and `/health` reports the configured target in `playback_buffer_seconds`. During startup, both endpoints return HTTP 503 until the buffer is ready.

Use `--buffer-seconds 20` or set `PLAYBACK_BUFFER_SECONDS=20` for a longer cushion. Set the value to zero to start as soon as a playlist is available and let the player choose its starting position. Players control how much media they actually preload.

## Capture a browser player on Linux

For unattended capture, install Xvfb and Chromium or Google Chrome on the Linux host. Pass the address of a page that contains the player:

```sh
python3 service.py --browser-url 'http://127.0.0.1:37159/vidarium-fred-ott.html#capture'
```

The decoder starts a separate browser profile in kiosk mode on a private virtual display. The example's `#capture` view hides the preview controls. Use `--browser-size 1920x1080` to set the viewport and `--browser-warmup 8` to allow a slow player more time before crop detection. Set `XVFB_BINARY` or `CHROMIUM_BINARY` to use a custom executable. The page must play successfully on its own for unattended capture. The virtual display runs without a visible browser window, and the HLS output remains at `/live.m3u8`.

For a player already open in fullscreen on a dedicated X11 display such as `:99`, run:

```sh
python3 service.py --capture-display :99
```

To capture one window on a shared X11 display, add `--capture-window 0xWINDOW_ID` using the window ID reported by `xwininfo`. Start capture after video is visible. The service samples the first two seconds and removes centered black borders by default. If automatic detection misses, use an even crop rectangle such as `--crop 1440:1080:240:0` for a centered 4:3 picture inside a 1920×1080 capture. Use `--crop none` for the whole captured frame.

The capture sends video pixels to the same buffered `/live.m3u8` output. It samples the display at 60 frames per second by default. Use `--capture-fps` to set the sampling rate. X11 capture does not include tab audio.

## Select a movie by TMDB ID

```sh
python3 service.py --tmdb-id 105158
```

Play `http://127.0.0.1:8090/live.m3u8` in an HLS player. The built-in example loops the silent, public-domain short [Fred Ott's Sneeze](https://commons.wikimedia.org/wiki/File:Record_of_a_sneeze.ogv), which has [TMDB movie ID 105158](https://www.wikidata.org/wiki/Q1128535#P4947). The service fetches the source from Wikimedia Commons at startup. The `/health` response reports the selected `tmdb_id`.

For other movies, save a JSON object such as `{"12345": "movie.mp4"}` and place the corresponding video in the media directory. Run `python3 service.py --tmdb-id 12345 --tmdb-catalog catalog.json`. You can also configure `TMDB_ID` and `TMDB_CATALOG` in the service environment. Each service instance streams one movie selected at startup.

## Request HLS by IMDb ID

Start the on-demand API:

```sh
python3 imdb_service.py
```

Open [the sample playlist](http://127.0.0.1:8090/live.m3u8?imdb=tt0000008) in an HLS player. It streams the verified silent version of *Fred Ott's Sneeze*. The first request waits for the buffer to fill. Later requests for the same title share its encoder, and the service stops encoders after two minutes without playlist or segment requests.

For an audio transport test, add `&audio=tone` to the built-in sample playlist for an audible 440 Hz test tone, or `&audio=silence` for a silent AAC track. These variants leave the original film's silent stream available.

Use `python3 imdb_service.py --catalog catalog.json` to add titles. Catalog keys are IMDb movie IDs or `IMDb show ID/season/episode`. Values are filenames under `--media-root` or HTTP(S) pages configured by the operator for unattended browser playback. Browser sources require Xvfb and Chromium on the server.

```json
{
  "tt1234567": "movie.mp4",
  "tt2345678/1/1": "show-s01e01.mp4",
  "tt2345678/1/2": "https://example.com/authorized-player"
}
```

Request the second episode with `/live.m3u8?imdb=tt2345678&season=1&episode=2`. If a show is requested by ID alone, the API tries season 1, episode 1. It returns 404 for titles without a configured source and 503 if a stream is still warming up after the startup timeout. Set `PWA_ORIGIN` or `--origin` for a browser client on another origin.

## Owner-provided media

Put an authorized local video into the media directory; use `python3 service.py --input example.mp4` or set `LOCAL_VIDEO=example.mp4`. The simulated provider loops the file, preserves audio if present, and feeds it through the same internal HTTP pipeline. Its source demo routes are disabled in this mode. The output remains accessible to anyone who can reach the service; place it behind authentication before serving private media.

Set `PWA_ORIGIN` to the PWA's exact HTTPS origin when deploying. The default host is loopback. The Dockerfile sets the public listening host for the output service, and the source provider always listens only on loopback.

The decoder uses source frame timing and source dimensions, adjusted to even square-pixel dimensions for H.264. The synthetic demo itself is 960×540 at 24 fps. Remove legacy `--width` and `--height` arguments from an existing deployment's start command before upgrading.
