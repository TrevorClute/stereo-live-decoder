#!/usr/bin/env python3
"""Controlled iframe/HLS provider + one continuous monoscopic FFmpeg decoder."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import re
import signal
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit
import zipfile
from provider_api import OwnedPlaybackAPI, Selection, Playback, HLS_TYPE
from browser_capture import OwnedIframeFixture, WIDTH as CAPTURE_WIDTH, HEIGHT as CAPTURE_HEIGHT
from pwa_assets import load_assets

SEGMENT = re.compile(r"segment[0-9]{9,}\.ts")
EMBED = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owned media demo player</title>
<link rel="media-source" type="application/vnd.apple.mpegurl" href="/media/index.m3u8">
<style>html,body,video{margin:0;background:#000;width:100%;height:100%}video{object-fit:contain}</style>
<video controls playsinline autoplay muted src="/media/index.m3u8"></video></html>'''
DEMO = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Embedded HLS demo</title>
<style>body{font:16px system-ui;background:#10141e;color:white;max-width:900px;margin:30px auto;padding:16px}iframe{width:100%;aspect-ratio:16/9;border:0;background:#000}a{color:#a5daff}</style>
<h1>Embedded HLS demo</h1><iframe title="Demo video player" src="/demo/embed/movie/1" allow="autoplay; fullscreen" allowfullscreen></iframe>
<p>Original generated test pattern and quiet test tone. This is the independent source player, before the decoder. Native HLS playback requires a compatible browser.</p>
<p><a href="/">Decoded output</a> &middot; <a href="/health">Decoder health</a></p></html>'''
OUTPUT_PAGE = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Stereo Live Decoder</title>
<style>body{font:16px system-ui;background:#10141e;color:white;max-width:1000px;margin:40px auto;padding:20px}video{width:100%;background:#000}a{color:#a5daff}</style>
<h1>Stereo Live Decoder</h1><video controls playsinline autoplay muted src="/live.m3u8"></video>
<p>{description} <a href="/health">Health</a></p></html>'''
CAPTURE_DESCRIPTION = b"Chromium is recording a test pattern and tone. Unmute the player to hear the tone."
DECODER_DESCRIPTION = b'Monoscopic output; lens correction runs in the PWA. <a href="/demo/">Source iframe demo</a> &middot;'


def positive(v):
    n = int(v)
    if n <= 0 or n % 2:
        raise argparse.ArgumentTypeError("must be a positive even integer")
    return n


def fit(sw, sh, mw, mh):
    scale = min(1, mw / sw, mh / sh)
    return max(2, int(sw * scale / 2) * 2), max(2, int(sh * scale / 2) * 2)


def stop_process(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def source_input(args):
    if not args.input:
        return ["-re", "-f", "lavfi", "-i",
                f"testsrc2=size=960x540:rate={args.fps}[out0];sine=frequency=440:sample_rate=48000,volume=0.05[out1]"], 960, 540
    root = pathlib.Path(args.media_root).resolve()
    src = (root / args.input).resolve()
    if not src.is_relative_to(root) or not src.is_file() or src.suffix.lower() not in {
        ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"
    }:
        raise ValueError("Input must be a video file inside the local media folder")
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "v:0", "-show_entries", "stream=width,height,sample_aspect_ratio",
        "-of", "json", str(src)
    ]))["streams"][0]
    sw, sh = probe["width"], probe["height"]
    ratio = probe.get("sample_aspect_ratio", "1:1")
    if ratio not in ("N/A", "0:1"):
        a, b = map(int, ratio.split(":"))
        sw = sw * a / b if b else sw
    return ["-re", "-stream_loop", "-1", "-protocol_whitelist", "file,pipe", "-i", str(src)], sw, sh


def playback_input(playback, *, loopback=False):
    """Ingest only the provider's explicitly exported media, never its embed HTML."""
    args = [
        "-protocol_whitelist", "http,tcp" if loopback else "https,tls,tcp",
        "-rw_timeout", "15000000",
    ]
    if not loopback:
        args += ["-tls_verify", "1"]
    if playback.content_type == HLS_TYPE and playback.stream_mode == "live":
        args += ["-live_start_index", "-1"]
    # Live HLS is paced by its producer. VOD is paced in real time.
    if playback.stream_mode == "vod":
        args += ["-re"]
    return args + ["-i", playback.media_url]


def direct_hls_playback(url, stream_mode):
    """Resolve a trusted, operator-configured HLS URL; no player or API needed."""
    if stream_mode not in ("live", "vod"):
        raise ValueError("HLS source mode must be live or vod")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
        if (any(c.isspace() or ord(c) < 32 for c in url)
                or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment
                or not parsed.path.lower().endswith(".m3u8")
                or "\\" in parsed.netloc):
            raise ValueError()
        loopback = parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
        if parsed.scheme != "https" and not loopback:
            raise ValueError()
    except ValueError:
        raise ValueError("HLS source must be an HTTPS .m3u8 URL (HTTP only on 127.0.0.1), without userinfo or fragment") from None

    flags = ["-protocol_whitelist", "http,tcp" if loopback else "https,tls,tcp",
             "-rw_timeout", "15000000"]
    if not loopback:
        flags += ["-tls_verify", "1"]
    if stream_mode == "live":
        flags += ["-live_start_index", "-1"]
    # ffprobe reads the HLS stream metadata; it does not use an embed page.
    # Do not include source URLs or subprocess stderr in public error messages.
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", *flags, "-f", "hls",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height,sample_aspect_ratio",
            "-of", "json", "-i", url,
        ], capture_output=True, check=True, timeout=35)
        data = json.loads(result.stdout)["streams"][0]
        width, height = data["width"], data["height"]
        if not (2 <= width <= 7680 and 2 <= height <= 7680):
            raise ValueError("Unsupported dimensions")
        ratio = data.get("sample_aspect_ratio", "1:1")
        if ratio not in ("N/A", "0:1", "1:1"):
            a, b = map(int, ratio.split(":"))
            if a > 0 and b > 0:
                width = max(2, min(7680, round(width * a / b)))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError, TypeError):
        raise ValueError("Unable to probe a playable video stream from the configured HLS source") from None
    return Playback("", url, width, height, HLS_TYPE, stream_mode), loopback


def encode(input_args, directory, filename, width, height, *, fps=30, stream_mode="live", audio_map="0:a:0?"):
    directory.mkdir(parents=True, exist_ok=True)
    flags = "independent_segments+temp_file"
    if stream_mode == "vod":
        # Keep earlier segments available for starting at the beginning and seeking.
        playlist_args = ["-hls_playlist_type", "event", "-hls_list_size", "0"]
    else:
        flags += "+delete_segments"
        playlist_args = ["-hls_list_size", "6", "-hls_delete_threshold", "2"]
    gop = str(fps * 2)
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", *input_args,
        "-filter_threads", "1", "-vf", f"scale={width}:{height},setsar=1,fps={fps},format=yuv420p",
        "-map", "0:v:0", "-map", audio_map, "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency",
        "-crf", "21", "-g", gop, "-keyint_min", gop, "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "128k", "-f", "hls", "-hls_time", "2",
        *playlist_args, "-hls_flags", flags,
        "-hls_segment_filename", str(directory / "segment%09d.ts"),
        str(directory / filename),
    ]
    return subprocess.Popen(cmd)


def media_response(folder, filename, playlist):
    if filename == playlist:
        mime = HLS_TYPE
    elif SEGMENT.fullmatch(filename):
        mime = "video/mp2t"
    else:
        return 404, b"Not found", "text/plain"
    try:
        return 200, (folder / filename).read_bytes(), mime
    except FileNotFoundError:
        return 404, b"Not ready or segment expired", "text/plain"


class HandlerBase(BaseHTTPRequestHandler):
    def respond(self, status, body, mime, *, cache_control="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.extra_headers()
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def extra_headers(self):
        pass

    def do_HEAD(self):
        self.do_GET()


class DemoProvider:
    """Private, loopback-only provider with its own encoder, player, and HLS resources."""
    def __init__(self, args, workspace):
        self.folder = workspace / "provider"
        self.args = args
        self.selection = Selection(args.kind, args.title_id, args.season, args.episode)
        self.proc = None
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.reads = {"embed_requests": 0, "api_requests": 0, "playlist_requests": 0, "segment_requests": 0}
        inp, sw, sh = source_input(args)
        self.width, self.height = fit(sw, sh, 960, 540)
        try:
            self.proc = encode(inp, self.folder, "index.m3u8", self.width, self.height, fps=args.fps)
            provider = self

            class Handler(HandlerBase):
                def do_GET(self):
                    self.respond(*provider.response(urlsplit(self.path).path, count=True))

                def log_message(self, format, *args):
                    # Provider traffic totals are visible in /health instead.
                    pass

            self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
            self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        except Exception:
            self.close()
            raise

    def response(self, path, count=False):
        if path == self.selection.embed_path or path == "/embed":
            result = (200, EMBED, "text/html; charset=utf-8")
            key = "embed_requests"
        elif path == self.selection.playback_path:
            data = {
                "embed_path": self.selection.embed_path,
                "media_path": "/media/index.m3u8",
                "hls_path": "/media/index.m3u8",
                "stream_mode": "live",
                "content_type": HLS_TYPE,
                "transcode_allowed": True,
                "width": self.width, "height": self.height,
            }
            result = (200, json.dumps(data).encode(), "application/json")
            key = "api_requests"
        elif path.startswith("/media/"):
            name = path.removeprefix("/media/")
            result = media_response(self.folder, name, "index.m3u8")
            key = "playlist_requests" if name == "index.m3u8" else "segment_requests"
        else:
            return 404, b"Not found", "text/plain"
        if count and result[0] == 200:
            with self.lock:
                self.reads[key] += 1
        return result

    def ready(self):
        return self.proc.poll() is None and (self.folder / "index.m3u8").is_file()

    def wait_ready(self, timeout=25):
        end = time.monotonic() + timeout
        while time.monotonic() < end and self.proc.poll() is None:
            if self.ready():
                return
            time.sleep(.25)
        raise RuntimeError("Owned demo provider did not initialize")

    def stats(self):
        with self.lock:
            return dict(self.reads)

    def close(self):
        if self.server:
            if self.thread and self.thread.is_alive():
                self.server.shutdown()
            self.server.server_close()
        stop_process(self.proc)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", default=os.getenv("LOCAL_VIDEO", ""))
    p.add_argument("--media-root", default=os.getenv("MEDIA_ROOT", "media"))
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8090")))
    p.add_argument("--width", type=positive, default=960)
    p.add_argument("--height", type=positive, default=540)
    p.add_argument("--fps", type=int, choices=(24, 30, 60), default=int(os.getenv("OUTPUT_FPS", "30")))
    p.add_argument("--origin", default=os.getenv("PWA_ORIGIN", ""))
    p.add_argument("--provider-origin", default=os.getenv("OWNED_PROVIDER_ORIGIN", ""))
    p.add_argument("--hls-source-url", default=os.getenv("HLS_SOURCE_URL", ""),
                   help="Trusted operator-configured direct .m3u8 source")
    p.add_argument("--hls-source-mode", choices=("live", "vod"),
                   default=os.getenv("HLS_SOURCE_MODE", "live"))
    p.add_argument("--iframe-capture-demo", action="store_true", help="Render and capture the bundled iframe-only fixture")
    p.add_argument("--chromium-path", default=os.getenv("CHROMIUM_PATH", "/usr/bin/chromium"))
    p.add_argument("--kind", choices=("movie", "tv"), default=os.getenv("TITLE_KIND", "movie"))
    p.add_argument("--title-id", type=int, default=int(os.getenv("TITLE_ID", "1")))
    p.add_argument("--season", type=int, default=os.getenv("TITLE_SEASON") or None)
    p.add_argument("--episode", type=int, default=os.getenv("TITLE_EPISODE") or None)
    args = p.parse_args()
    try:
        pwa_assets = load_assets(os.getenv("PWA_ASSETS_B64", ""))
    except (ValueError, zipfile.BadZipFile, NotImplementedError):
        p.error("Invalid PWA_ASSETS_B64 deployment bundle")
    selection = Selection(args.kind, args.title_id, args.season, args.episode)
    if sum(bool(x) for x in (args.input, args.provider_origin, args.hls_source_url, args.iframe_capture_demo)) > 1:
        p.error("Choose local media, a direct HLS source, an owned API provider, or the iframe capture demo")

    with tempfile.TemporaryDirectory(prefix="stereo-live-") as tmp:
        workspace = pathlib.Path(tmp)
        capture = OwnedIframeFixture(workspace) if args.iframe_capture_demo else None
        provider = None if args.provider_origin or args.hls_source_url or capture else DemoProvider(args, workspace)
        proc = None
        server = None
        try:
            hls = workspace / "hls"
            playback = None
            stream_mode = "live"
            fps = args.fps
            if capture:
                width, height = fit(CAPTURE_WIDTH, CAPTURE_HEIGHT, args.width, args.height)
                proc = encode(capture.capture_inputs(args.chromium_path, fps), hls, "live.m3u8",
                              width, height, fps=fps, audio_map="1:a:0")
                print("Started owned iframe video and audio capture", flush=True)
            elif args.hls_source_url:
                playback, loopback = direct_hls_playback(args.hls_source_url, args.hls_source_mode)
                width, height = fit(playback.width, playback.height, args.width, args.height)
                stream_mode = playback.stream_mode
                # Force HLS rather than sniffing unrelated content formats.
                ingress = playback_input(playback, loopback=loopback)
                ingress[-2:-2] = ["-f", "hls"]
                proc = encode(ingress, hls, "live.m3u8", width, height,
                              fps=fps, stream_mode=stream_mode)
                print("Started direct HLS source", flush=True)
            else:
                if provider:
                    provider.wait_ready()
                    api = OwnedPlaybackAPI(provider.origin, allow_loopback=True)
                else:
                    api = OwnedPlaybackAPI(args.provider_origin)
                playback = api.get_playback(selection)
                print("Resolved owned provider playback API", flush=True)
                width, height = fit(playback.width, playback.height, args.width, args.height)
                stream_mode = playback.stream_mode
                proc = encode(playback_input(playback, loopback=bool(provider)),
                              hls, "live.m3u8", width, height,
                              fps=fps, stream_mode=stream_mode)

            class Handler(HandlerBase):
                def extra_headers(self):
                    if args.origin and self.headers.get("Origin") == args.origin:
                        self.send_header("Access-Control-Allow-Origin", args.origin)
                        self.send_header("Vary", "Origin")

                def do_GET(self):
                    path = urlsplit(self.path).path
                    if path == "/health":
                        running = proc.poll() is None
                        complete = stream_mode == "vod" and proc.poll() == 0
                        ready = (not capture or capture.ready()) and (not provider or provider.ready()) and (hls / "live.m3u8").is_file() and (running or complete)
                        data = {
                            "ready": ready, "ffmpeg_running": running, "complete": complete,
                            "fps": fps, "stream_mode": stream_mode,
                            "audio": "aac" if capture else "aac-if-present",
                            "width": width, "height": height, "layout": "mono",
                            "source": "direct-hls" if args.hls_source_url else "owned-iframe-capture" if capture else (("local" if args.input else "owned-iframe-demo") if provider else "owned-playback-api"),
                            "stream": "/live.m3u8", "input_kind": "direct-hls" if args.hls_source_url else "rendered-iframe" if capture else ("provider-api-hls" if playback.content_type == HLS_TYPE else "provider-api-mp4"),
                            "provider_running": provider.proc.poll() is None if provider else None,
                            "provider_requests": capture.stats() if capture else (provider.stats() if provider else None),
                            "title": None if args.hls_source_url else "movie/1" if capture else selection.suffix,
                        }
                        return self.respond(200 if ready else 503, json.dumps(data).encode(), "application/json")
                    asset_path = "/index.html" if path == "/" else path
                    if asset_path in pwa_assets:
                        body, mime = pwa_assets[asset_path]
                        cache = "no-cache" if asset_path in {"/index.html", "/sw.js"} else "public, max-age=3600"
                        return self.respond(200, body, mime, cache_control=cache)
                    if path == "/":
                        description = CAPTURE_DESCRIPTION if capture else DECODER_DESCRIPTION
                        page = OUTPUT_PAGE.replace(b"{description}", description)
                        return self.respond(200, page, "text/html; charset=utf-8")
                    # Only the synthetic provider is public; local-file input remains
                    # on the private provider. The output is still public unless
                    # the operator places it behind authentication.
                    if provider and not args.input and path in ("/demo", "/demo/"):
                        page = DEMO.replace(b"/demo/embed/movie/1", ("/demo" + selection.embed_path).encode())
                        return self.respond(200, page, "text/html; charset=utf-8")
                    if provider and not args.input and path.startswith("/demo/"):
                        code, body, mime = provider.response(path.removeprefix("/demo"))
                        if mime.startswith("text/html"):
                            body = body.replace(b'"/media/', b'"/demo/media/')
                        return self.respond(code, body, mime)
                    return self.respond(*media_response(hls, path.removeprefix("/"), "live.m3u8"))

            server = ThreadingHTTPServer((args.host, args.port), Handler)

            def stop(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)

            def monitor():
                while proc.poll() is None and (not capture or capture.ready()) and (not provider or provider.proc.poll() is None):
                    time.sleep(.5)
                if stream_mode == "vod" and proc.poll() == 0:
                    # Serve the complete VOD until the operator stops the service.
                    return
                server.shutdown()

            threading.Thread(target=monitor, daemon=True).start()
            print(f"HTTP service on {args.host}:{args.port}; provider and decoder running", flush=True)
            server.serve_forever()
        finally:
            if server:
                server.server_close()
            stop_process(proc)
            if capture:
                capture.close()
            if provider:
                provider.close()


if __name__ == "__main__":
    main()
