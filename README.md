# Stereo Live Decoder — owned-provider API prototype

This branch illustrates how an owned video service can expose movie/episode playback through a documented API. It is a prototype contract, not a VidKing integration. The browser embed and the explicit, authorized machine-playback interface are separate. The Linux backend never discovers hidden streams or scrapes browser network requests.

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
