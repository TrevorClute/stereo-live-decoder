# Stereo Live Decoder
Standalone continuous monoscopic FFmpeg + HLS service. Lens correction and stereo duplication happen in the PWA. Test source: a silent generated video pattern. The service may also loop an owner-provided local video. It does not capture remote web players, proxy URLs, or access VidKing.

## Start on Linux
Docker and Docker Compose:
```sh
docker compose up -d --build
curl http://127.0.0.1:8090/health
```
Without Docker: Python 3.10+ and FFmpeg with libx264:
```sh
python3 service.py
```
Open http://127.0.0.1:8090 on the host in a native HLS-capable browser.
- GET /health: readiness, decoder status, stream path, resolution.
- GET /live.m3u8: rolling HLS playlist; 2-second segments.
- GET /segmentXXXXXXXXX.ts: video transport stream segments.
- HLS retains roughly 12 seconds in the public playlist; actual playback latency depends on buffering.
- One decoder session per service instance; this is live, not video-on-demand seeking.

## Use your own video
Put a video you are authorized to process into media/ (for Docker, ensure the container UID can read it). Run:
```sh
LOCAL_VIDEO=example.mp4 docker compose up -d --build
```
Or use `python3 service.py --input example.mp4`. The source loops continuously. Source audio is preserved if present. Files are chosen at startup, not through HTTP.

## Private remote access
The default host and port mapping are loopback-only. Run on an owned Linux host with an authenticated HTTPS reverse proxy or private VPN; never expose the unauthenticated service directly to the public Internet. Set PWA_ORIGIN to the exact HTTPS origin of the PWA if cross-origin playback is required, and configure credentials/access via your proxy. The PWA must pass the monoscopic HLS video through its stereo shader; the server no longer performs optical correction. Native Safari HLS is supported as the target, but iPhone playback requires a reachable host and has not been tested.

Defaults to a maximum of 960x540 at 24fps, retaining the source aspect ratio. Use --width 640 --height 360 on a CPU-constrained host. No head tracking, no true depth conversion.

## Integration test

Run `python3 smoke.py` to verify health, H.264 monoscopic dimensions, and a progressing HLS playlist.
