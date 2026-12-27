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
python3 smoke.py --width 874 --height 402
```

The last test uses the production CPU-constrained configuration. Docker build uses the included Dockerfile. Docker Compose can run the service with `docker compose up -d --build` if the compose file is present.

- `GET /demo/`: demo host page with an iframe.
- `GET /demo/embed`: the provider player document.
- `GET /demo/media/index.m3u8`: the producer's HLS playlist.
- `GET /live.m3u8`: the separate decoder output.
- `GET /segmentXXXXXXXXX.ts`: decoded output segments.
- `GET /health`: health, dimension, input kind, layout, and private provider request counters. Check that embed, playlist, and segment counters are positive to establish that the decoder really read the provider.

The `/demo` routes are available only for the synthetic test source. The service does not accept caller-supplied player URLs or remote requests via HTTP parameters. Native HLS playback is intended for Safari. Higher latency is expected due to the two live HLS stages in this local prototype.

## Owner-provided media

Put an authorized local video into the media directory; use `python3 service.py --input example.mp4` or set `LOCAL_VIDEO=example.mp4`. The simulated provider loops the file, preserves audio if present, and feeds it through the same internal HTTP pipeline. Its source demo routes are disabled in this mode. The output remains accessible to anyone who can reach the service; place it behind authentication before serving private media.

Set `PWA_ORIGIN` to the PWA's exact HTTPS origin when deploying. The default host is loopback; the Dockerfile sets the public listening host for the output service. The source provider always listens only on loopback. Output size defaults to a maximum of 960x540, 24 fps, with aspect ratio preserved. Output configuration from the existing Render service is a maximum of 874x402, not a forced stereo aspect ratio.
