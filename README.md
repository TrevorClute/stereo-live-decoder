# Stereo Live Decoder — owned-provider API

This branch supports a directly configured HLS source, a documented playback API, and an optional local iframe capture reference. It models the general JavaScript-powered iframe/HLS architecture, not VidKing's undocumented implementation. The decoder does not discover hidden media URLs, intercept browser requests, or target third-party sites.

## Recommended: direct media ingest (default)

An owner-operated provider may supply a direct HLS URL, or expose a documented playback endpoint returning an explicit HLS or MP4 path. The Linux service ingests it with FFmpeg, preserving the source audio as AAC when present. It outputs one H.264/AAC HLS stream at `/live.m3u8`; the PWA performs the eye duplication and lens correction. No Chrome, screenshots, or JPEG frames are involved in this mode.

- Output FPS: 30 by default; set `OUTPUT_FPS=24` or `OUTPUT_FPS=60` to change it. Output FPS does not create new motion detail if the original has a lower frame rate. Actual speed depends on CPU resources.
- Live input: rolling playlist with expired segments removed.
- VOD input (HLS or MP4): growing event playlist starting at time zero, followed by an end marker. The completed playlist remains available until the service stops. VOD segments are stored locally; budget disk space for the full title.
- Compatible direct HLS can also play in the PWA without transcoding if your provider serves suitable codecs and CORS headers; that alternative is not enabled by this PR.

## Use an existing HLS streamer (no playback API required)

Set the service environment variables:

| Variable | Example | Purpose |
|---|---|---|
| `HLS_SOURCE_URL` | `https://media.example.invalid/live/index.m3u8` | Direct, operator-authorized HLS playlist |
| `HLS_SOURCE_MODE` | `live` | Use `vod` for a finite recording/movie to preserve the complete playlist |
| `OUTPUT_FPS` | `30` | Optional; supports 24, 30, 60 |

The example URL is a placeholder. The decoder probes video dimensions automatically, reads the manifest and media segments through FFmpeg, and outputs the same `/live.m3u8` used by the PWA. Audio is retained when present. The source URL is set only by the service operator at startup; there is no client-facing URL proxy. Clear `OWNED_PROVIDER_ORIGIN` and `LOCAL_VIDEO` when choosing this mode. The HLS URL must use HTTPS (HTTP on 127.0.0.1 is allowed for local tests). Do not commit any private stream credentials, and restrict network egress to your trusted provider and its approved media hosts. FFmpeg follows HLS references, so URL validation alone is not an egress sandbox.

For local testing the equivalent options are:

```sh
python3 service.py --hls-source-url https://media.example.invalid/live/index.m3u8 --hls-source-mode live
```

This feature accepts an actual playable HLS playlist, not an iframe or a webpage. The URL is not exposed through `/health`. The external stream itself still needs to permit playback and transcoding, and the source and its segments must be reachable from the Linux host. For non-public video, restrict access to the output as well.

## Serve the Stereo Cinema PWA

Run `python3 pwa_assets.py /path/to/stereo-cinema-pwa/public` from this checkout. Set the result as the `PWA_ASSETS_B64` environment variable in Render and deploy. The decoder serves the PWA at `/`, and Live VR reads `/live.m3u8` on the same origin. Repeat the packaging step when updating the PWA. Keep the bundle in the deploy configuration and stream credentials in their existing environment variables.

To include the optional catalog in the static deployment, set `TMDB_PUBLIC_READ_TOKEN` while running the packager. This embeds the token in the browser JavaScript and enables direct catalog requests to TMDB. Anyone loading the JavaScript can read the token. Leave the variable unset to hide the catalog.

## Optional historical reference: iframe-only capture

The optional **iframe-only** mode deliberately removes the playback API requirement from the source:

1. Independently generate a short silent fMP4 HLS video fixture.
2. An ordinary iframe loads an HTML document; its JavaScript initializes a MediaSource-backed player, fetches its own HLS playlist and appends fMP4 segments. The embed HTML has neither a video source URL nor a media-export declaration.
3. On Linux, headless Chromium renders the iframe. Playwright waits until the video is playing, then captures the viewport as JPEG frames. It does not inspect HLS network requests or use the player's internal media URL.
4. FFmpeg decodes the frame feed and encodes monoscopic HLS output to the same `/live.m3u8` route used by Stereo Cinema. Lens correction remains client-side.

This mode only captures the process-created loopback fixture; there is no arbitrary-URL capture endpoint. Run it using the optional Dockerfile:

```sh
docker build -f Dockerfile.capture -t stereo-owned-iframe-demo .
docker run --rm -p 127.0.0.1:8090:8090 stereo-owned-iframe-demo
```

For local development with system Chromium and the Python Playwright package, start `python3 service.py --iframe-capture-demo --chromium-path /usr/bin/chromium`. The ordinary Dockerfile and direct media modes do not require Chromium. The iframe capture is not the recommended playback path.

**Limitations:** browser capture is deliberately silent and capped at a nominal 12 fps at 640×360 (or smaller, according to the output bounds); polling/screenshot timing can reduce actual capture rate. JPEG intermediate compression is a prototype trade-off, and this is not raw HLS packet forwarding. Full Chromium playback has not been end-to-end tested because the available local Chromium executable is missing; the fixture generator, JS syntax, and FFmpeg input/output pipeline passed component tests. Browser mode is heavier than direct FFmpeg HLS ingestion; do not deploy it to the free-tier Render instance without resource measurements. For an owned player running elsewhere, first design and validate a permitted capture interface and access controls. No third-party site is contacted.

Test coverage: `python3 -m unittest -v test_browser_capture`.

## Proposed provider interface

| Selection | Browser player | Machine playback API |
|--|--|--|
| Movie | `/embed/movie/{id}` | `/api/playback/movie/{id}` |
| Episode | `/embed/tv/{id}/{season}/{episode}` | `/api/playback/tv/{id}/{season}/{episode}` |

Example: `GET /api/playback/movie/42` returns:

```json
{
  "embed_path": "/embed/movie/42",
  "media_path": "/media/42/index.m3u8",
  "stream_mode": "vod",
  "content_type": "application/vnd.apple.mpegurl",
  "transcode_allowed": true,
  "width": 1920,
  "height": 1080
}
```

For MP4, return `"content_type": "video/mp4"`, `"media_path": "/media/42/movie.mp4"`, and `"stream_mode": "vod"`. Legacy HLS responses using `hls_path` instead of `media_path` are still accepted; omitted HLS mode defaults to live. Your provider must serve the corresponding unencrypted media and grant actual permission to redistribute and transcode it. The field is an explicit part of the contract, not proof of copyright authorization.

The adapter validates the requested title, media type, same-origin media path, positive size, and explicit transcode permission. API redirects and arbitrary player URLs are rejected. FFmpeg decodes and re-encodes directly; lens correction remains in the PWA.

## Try the built-in provider

```sh
python3 service.py --kind movie --title-id 42
# OR
python3 service.py --kind tv --title-id 42 --season 2 --episode 3
```

Both routes deliberately display the same generated test pattern and quiet test tone. The embedded player is at `/demo/`, the provider API at `/demo/api/playback/<selection>`, the independent source playlist at `/demo/media/index.m3u8`, the processed output at `/live.m3u8`, and health at `/health`.

## Future owned provider

When you operate a separate HTTPS provider with the documented API, configure its origin and title selection server-side. For example:

```sh
python3 service.py --provider-origin https://media.example.invalid \
  --kind movie --title-id 42
```

The placeholder domain is not a live service. Configuration is fixed at process startup, not controlled by arbitrary client URL parameters. For a hosted service, equivalent environment settings are `OWNED_PROVIDER_ORIGIN`, `TITLE_KIND`, `TITLE_ID`, `TITLE_SEASON`, and `TITLE_EPISODE`. The local demo still runs with no configuration; local-file input and remote-provider mode are mutually exclusive.

**Deployment requirements:** the external provider must be trusted and operated by you, with network egress restricted to the provider and its approved infrastructure. FFmpeg follows the contents of an HLS playlist; the initial API path validation is not a complete network sandbox for playlist subresources. The prototype does not implement DRM, token refresh, per-user authentication, per-title streaming sessions, or multi-user scheduling. It emits one stream; place output behind access control for non-public content. For VOD, the encoded event playlist and segments remain available after FFmpeg completes, until the service stops. There is no per-session seeking of the upstream source or disk quota yet. The remote HTTPS configuration has not been smoke-tested against an external provider. It is intentionally unconnected.

## Tests

```sh
python3 -m unittest -v test_provider_api test_direct_vod test_direct_hls_source
python3 smoke.py
python3 smoke.py --width 874 --height 402 --fps 30
python3 smoke.py --kind tv --title-id 42 --season 2 --episode 3
```

The tests verify movie and episode routes, missing authorization, invalid path/origin, redirect rejection, and a running separate producer -> API -> HLS decoder pipeline. No actual third-party provider is contacted. The existing live deployment is unaffected until this PR is merged.
