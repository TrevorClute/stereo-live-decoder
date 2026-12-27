# Stereo Live Decoder — owned-provider API prototype

This branch illustrates two ways to connect an owned video service to the decoder: an iframe-only browser capture reference and an explicit playback API. It models the general JavaScript-powered iframe/HLS architecture, not VidKing's undocumented implementation. The decoder does not discover hidden media URLs, intercept browser requests, or target third-party sites.

## If the provider only exposes a JavaScript-powered iframe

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

For local development with system Chromium and the Python Playwright package, start `python3 service.py --iframe-capture-demo --chromium-path /usr/bin/chromium`. The ordinary Dockerfile and default playback API mode are unchanged except for the added module.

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
  "hls_path": "/media/42/index.m3u8",
  "content_type": "application/vnd.apple.mpegurl",
  "transcode_allowed": true,
  "width": 1920,
  "height": 1080
}
```

Your provider must serve the corresponding unencrypted HLS program and grant actual permission to redistribute and transcode it. The field is an explicit part of the contract, not proof of copyright authorization.

The adapter validates the requested title, media type, same-origin HLS path, positive size, and explicit transcode permission. API redirects and arbitrary player URLs are rejected. FFmpeg decodes and re-encodes directly; lens correction remains in the PWA.

## Try the built-in provider

```sh
python3 service.py --kind movie --title-id 42
# OR
python3 service.py --kind tv --title-id 42 --season 2 --episode 3
```

Both routes deliberately display the same generated silent test pattern. The embedded player is at `/demo/`, the provider API at `/demo/api/playback/<selection>`, the independent source playlist at `/demo/media/index.m3u8`, the processed output at `/live.m3u8`, and health at `/health`.

## Future owned provider

When you operate a separate HTTPS provider with the documented API, configure its origin and title selection server-side. For example:

```sh
python3 service.py --provider-origin https://media.example.invalid \
  --kind movie --title-id 42
```

The placeholder domain is not a live service. Configuration is fixed at process startup, not controlled by arbitrary client URL parameters. For a hosted service, equivalent environment settings are `OWNED_PROVIDER_ORIGIN`, `TITLE_KIND`, `TITLE_ID`, `TITLE_SEASON`, and `TITLE_EPISODE`. The local demo still runs with no configuration; local-file input and remote-provider mode are mutually exclusive.

**Deployment requirements:** the external provider must be trusted and operated by you, with network egress restricted to the provider and its approved infrastructure. FFmpeg follows the contents of an HLS playlist; the initial API path validation is not a complete network sandbox for playlist subresources. The prototype does not implement DRM, token refresh, per-user authentication, per-title streaming sessions, or multi-user scheduling. It emits one stream; place output behind access control for non-public content. A remote VOD provider finishes when its video finishes; the current live service supervises one decoder process and exits when it does. The remote HTTPS configuration has not been smoke-tested against an external provider. It is intentionally unconnected.

## Tests

```sh
python3 -m unittest -v test_provider_api
python3 smoke.py
python3 smoke.py --width 874 --height 402
python3 smoke.py --kind tv --title-id 42 --season 2 --episode 3
```

The tests verify movie and episode routes, missing authorization, invalid path/origin, redirect rejection, and a running separate producer -> API -> HLS decoder pipeline. No actual third-party provider is contacted. The existing live deployment is unaffected until this PR is merged.
