#!/usr/bin/env python3
"""Controlled iframe/HLS provider + one continuous monoscopic FFmpeg decoder."""
import argparse
from contextlib import contextmanager, ExitStack
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import pathlib
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler, Request

HLS_TYPE = "application/vnd.apple.mpegurl"
SEGMENT_SECONDS = 2
DEFAULT_BUFFER_SECONDS = 12
SEGMENT = re.compile(r"segment[0-9]{9,}\.ts")
SNEEZE_TMDB_ID = 105158
SNEEZE_VIDEO = "https://upload.wikimedia.org/wikipedia/commons/7/70/Record_of_a_sneeze.ogv"
EMBED = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owned media demo player</title>
<link rel="media-source" type="application/vnd.apple.mpegurl" href="media/index.m3u8">
<style>html,body,video{margin:0;background:#000;width:100%;height:100%}video{object-fit:contain}</style>
<video controls playsinline autoplay muted src="media/index.m3u8"></video></html>'''
DEMO = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Embedded HLS demo</title>
<style>body{font:16px system-ui;background:#10141e;color:white;max-width:900px;margin:30px auto;padding:16px}iframe{width:100%;aspect-ratio:16/9;border:0;background:#000}a{color:#a5daff}</style>
<h1>Embedded HLS demo</h1><iframe title="Demo video player" src="/demo/embed" allow="autoplay; fullscreen" allowfullscreen></iframe>
<p>Original generated test pattern. This is the independent source player, before the decoder. Native HLS playback requires a compatible browser.</p>
<p><a href="/">Decoded output</a> &middot; <a href="/health">Decoder health</a></p></html>'''
OUTPUT_PAGE = b'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Stereo Live Decoder</title>
<style>body{font:16px system-ui;background:#10141e;color:white;max-width:1000px;margin:40px auto;padding:20px}video{width:100%;background:#000}a{color:#a5daff}</style>
<h1>Stereo Live Decoder</h1><video controls playsinline autoplay muted></video>
<p id="startup" role="status">Buffering the stream&hellip;</p>
<p>Monoscopic output; lens correction runs in the PWA. <a href="/demo/">Source iframe demo</a> &middot; <a href="/health">Health</a></p>
<script>
async function startStream() {
    try {
        const response = await fetch("/live.m3u8", { method: "HEAD" });
        if (response.ok) {
            document.querySelector("video").src = "/live.m3u8";
            document.querySelector("#startup").hidden = true;
            return;
        }
    } catch (error) {
        // Try again if the decoder is temporarily unreachable.
    }
    setTimeout(startStream, 1000);
}
startStream();
</script></html>'''


def stop_process(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def select_source_file(args, workspace):
    filename = args.input
    if args.tmdb_id is not None:
        if args.tmdb_catalog:
            catalog = json.loads(pathlib.Path(args.tmdb_catalog).read_text(encoding="utf-8"))
            if not isinstance(catalog, dict):
                raise ValueError("TMDB catalog must be a JSON object mapping movie IDs to filenames")
            filename = catalog.get(str(args.tmdb_id))
            if not isinstance(filename, str) or not filename:
                raise ValueError(f"No video configured for TMDB movie {args.tmdb_id}")
        elif args.tmdb_id == SNEEZE_TMDB_ID:
            request = Request(SNEEZE_VIDEO, headers={
                "User-Agent": "StereoLiveDecoder/1.0 (https://github.com/TrevorClute/stereo-live-decoder)",
            })
            with build_opener(NoRedirect()).open(request, timeout=10) as response:
                video = response.read(320001)
            if not video.startswith(b"OggS") or len(video) > 320000:
                raise ValueError("Unexpected response for the public-domain TMDB sample")
            src = workspace / "sample.ogv"
            src.write_bytes(video)
            return src
        else:
            raise ValueError(f"No video configured for TMDB movie {args.tmdb_id}; use --tmdb-catalog")
    if not filename:
        return None
    root = pathlib.Path(args.media_root).resolve()
    src = (root / filename).resolve()
    if not src.is_relative_to(root) or not src.is_file() or src.suffix.lower() not in {
        ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ogv"
    }:
        raise ValueError("Input must be a video file inside the local media folder")
    return src


def source_input(src):
    if src is None:
        return ["-re", "-f", "lavfi", "-i", "testsrc2=size=960x540:rate=24"], 960, 540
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


@contextmanager
def virtual_browser(args, workspace):
    xvfb = shutil.which(os.getenv("XVFB_BINARY", "Xvfb"))
    chromium = shutil.which(os.getenv("CHROMIUM_BINARY", "google-chrome")) or shutil.which("chromium")
    if not xvfb or not chromium:
        raise ValueError("Browser capture requires Xvfb and Chromium or Google Chrome")
    display = None
    browser = None
    try:
        read_fd, write_fd = os.pipe()
        try:
            try:
                display = subprocess.Popen([
                    xvfb, "-displayfd", str(write_fd), "-screen", "0",
                    f"{args.browser_size}x24", "-nolisten", "tcp",
                ], pass_fds=(write_fd,))
            finally:
                os.close(write_fd)
            if not select.select([read_fd], [], [], 10)[0]:
                raise ValueError("Xvfb did not initialize")
            display_number = os.read(read_fd, 32).decode("ascii").strip()
            if not display_number.isdecimal():
                raise ValueError("Xvfb did not report a display number")
        finally:
            os.close(read_fd)

        display_name = f":{display_number}"
        env = os.environ.copy()
        env["DISPLAY"] = display_name
        with (workspace / "chromium.log").open("wb") as log:
            browser = subprocess.Popen([
                chromium, "--ozone-platform=x11", "--no-first-run", "--no-default-browser-check",
                f"--user-data-dir={workspace / 'chromium'}", "--kiosk", args.browser_url,
            ], env=env, stdout=log, stderr=log)
        deadline = time.monotonic() + args.browser_warmup
        while time.monotonic() < deadline and browser.poll() is None:
            time.sleep(.2)
        if browser.poll() is not None:
            details = (workspace / "chromium.log").read_text(errors="replace").strip().splitlines()
            reason = details[-1] if details else f"exit status {browser.returncode}"
            raise ValueError(f"Chromium stopped during startup: {reason}")
        yield display_name, browser
    finally:
        stop_process(browser)
        stop_process(display)


def capture_input(args):
    capture = ["-f", "x11grab", "-framerate", str(args.capture_fps), "-draw_mouse", "0"]
    if args.capture_window is not None:
        capture.extend(["-window_id", str(args.capture_window)])
    capture.extend(["-i", args.capture_display])
    stream = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", *capture, "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "json",
    ], timeout=10))["streams"][0]
    width, height = stream["width"], stream["height"]
    crop = None
    crop_mode = args.crop or "auto"
    if crop_mode == "auto":
        probe = subprocess.run([
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", *capture,
            "-t", "2", "-an", "-vf", "format=yuv420p,cropdetect=round=2",
            "-f", "null", "-",
        ], stderr=subprocess.PIPE, text=True, timeout=12, check=True)
        candidates = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", probe.stderr)
        if candidates:
            w, h, x, y = map(int, candidates[-1])
            # Crop only centered, bounded bars. Dark or off-center content can
            # otherwise be mistaken for padding.
            if (w >= width / 2 and h >= height / 2
                    and x + w <= width and y + h <= height
                    and abs(width - w - 2 * x) <= 4 and abs(height - h - 2 * y) <= 4
                    and (width - w >= 8 or height - h >= 8)):
                crop = (w, h, x, y)
        if crop is None:
            print("No centered letterbox detected; capturing the full frame", flush=True)
    elif crop_mode != "none":
        crop = tuple(map(int, crop_mode.split(":")))
        w, h, x, y = crop
        if w < 2 or h < 2 or w % 2 or h % 2 or x + w > width or y + h > height:
            raise ValueError("Crop must have even dimensions and fit within the captured frame")
    if crop:
        width, height = crop[:2]
    return capture, width // 2 * 2, height // 2 * 2, crop


def encode(input_args, directory, filename, width, height, playlist_segments=6, crop=None, audio_input=0):
    directory.mkdir(parents=True, exist_ok=True)
    filters = [f"scale={width}:{height}", "setsar=1", "format=yuv420p"]
    if crop:
        filters.insert(0, "crop=" + ":".join(map(str, crop)))
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", *input_args,
        "-filter_threads", "1", "-vf", ",".join(filters),
        "-fps_mode", "passthrough",
        "-map", "0:v:0", "-map", f"{audio_input}:a:0?", "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency",
        "-crf", "21", "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
        "-c:a", "aac", "-b:a", "128k", "-f", "hls", "-hls_time", str(SEGMENT_SECONDS),
        "-hls_list_size", str(playlist_segments), "-hls_delete_threshold", "2",
        "-hls_flags", "delete_segments+independent_segments+temp_file",
        "-hls_segment_filename", str(directory / "segment%09d.ts"),
        str(directory / filename),
    ]
    return subprocess.Popen(cmd)


def buffered_playlist(path, buffer_seconds):
    try:
        playlist = path.read_bytes()
    except FileNotFoundError:
        return None
    if not buffer_seconds:
        return playlist
    duration = sum(
        float(line.removeprefix(b"#EXTINF:").partition(b",")[0])
        for line in playlist.splitlines()
        if line.startswith(b"#EXTINF:")
    )
    if duration < buffer_seconds:
        return None
    header, newline, body = playlist.partition(b"\n")
    start = f"#EXT-X-START:TIME-OFFSET=-{buffer_seconds},PRECISE=NO\n".encode("ascii")
    return header + newline + start + body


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
    def respond(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
    def __init__(self, source_file, workspace):
        self.folder = workspace / "provider"
        self.proc = None
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.reads = {"embed_requests": 0, "playlist_requests": 0, "segment_requests": 0}
        inp, sw, sh = source_input(source_file)
        self.width, self.height = max(2, int(sw / 2) * 2), max(2, int(sh / 2) * 2)
        try:
            self.proc = encode(inp, self.folder, "index.m3u8", self.width, self.height)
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
        if path == "/embed":
            result = (200, EMBED, "text/html; charset=utf-8")
            key = "embed_requests"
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


class MediaLinkParser(HTMLParser):
    """Read the explicitly published media-source declaration, not hidden player data."""
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link" and a.get("rel") == "media-source" and a.get("type") == HLS_TYPE:
            self.links.append(a.get("href", ""))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def resolve_owned_embed(provider):
    # Only the service-created provider is permitted. No caller-supplied host,
    # arbitrary URLs, JavaScript/network inspection, credentials, or redirections.
    embed_url = provider.origin + "/embed"
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(embed_url, timeout=5) as response:
        if response.headers.get_content_type() != "text/html":
            raise ValueError("Provider must return an HTML embed document")
        body = response.read(32769)
    if len(body) > 32768:
        raise ValueError("Provider embed exceeds declared size limit")
    parser = MediaLinkParser()
    parser.feed(body.decode("utf-8"))
    if len(parser.links) != 1:
        raise ValueError("Expected one published HLS media-source link")
    source = urljoin(embed_url, parser.links[0])
    if source != provider.origin + "/media/index.m3u8":
        raise ValueError("Media source must be the owned provider's HLS playlist")
    return source


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", default=os.getenv("LOCAL_VIDEO", ""))
    p.add_argument("--tmdb-id", type=int, default=os.getenv("TMDB_ID"),
                   help="TMDB movie ID to stream")
    p.add_argument("--tmdb-catalog", default=os.getenv("TMDB_CATALOG", ""),
                   help="JSON object mapping TMDB movie IDs to filenames under --media-root")
    p.add_argument("--media-root", default=os.getenv("MEDIA_ROOT", "media"))
    capture_options = p.add_argument_group("X11 browser capture")
    capture_options.add_argument("--capture-display", help="Local X11 display, such as :99")
    capture_options.add_argument("--browser-url", help="Render this HTTP(S) page on a private virtual display")
    capture_options.add_argument("--browser-size", default="1920x1080", help="Virtual display dimensions")
    capture_options.add_argument("--browser-warmup", type=int, default=5, help="Seconds before sampling the browser")
    capture_options.add_argument("--capture-window", type=lambda value: int(value, 0),
                                 help="Capture only this X11 window ID")
    capture_options.add_argument("--capture-fps", type=int, default=60, help="Display sampling rate")
    capture_options.add_argument("--crop", help="auto (default), none, or WIDTH:HEIGHT:X:Y")
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8090")))
    p.add_argument("--buffer-seconds", type=int,
                   default=os.getenv("PLAYBACK_BUFFER_SECONDS", str(DEFAULT_BUFFER_SECONDS)),
                   help="Target seconds behind the output live edge at startup, or 0 to disable")
    p.add_argument("--origin", default=os.getenv("PWA_ORIGIN", ""))
    args = p.parse_args()
    if args.tmdb_id is not None and (args.tmdb_id < 1 or args.input):
        p.error("--tmdb-id must be positive and cannot be combined with --input or LOCAL_VIDEO")
    if args.tmdb_catalog and args.tmdb_id is None:
        p.error("--tmdb-catalog requires --tmdb-id")
    if args.buffer_seconds < 0:
        p.error("--buffer-seconds cannot be negative")
    if args.browser_url:
        url = urlsplit(args.browser_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None:
            p.error("--browser-url must be an HTTP(S) URL without credentials")
        if args.capture_display or args.capture_window is not None:
            p.error("--browser-url starts its own display; omit --capture-display and --capture-window")
        if not re.fullmatch(r"[1-9]\d*x[1-9]\d*", args.browser_size) or args.browser_warmup < 0:
            p.error("--browser-size must be WIDTHxHEIGHT and --browser-warmup cannot be negative")
    if args.capture_display or args.browser_url:
        if args.input or args.tmdb_id is not None:
            p.error("Browser capture cannot be combined with --input or --tmdb-id")
        if args.capture_display and not re.fullmatch(r":\d+(?:\.\d+)?", args.capture_display):
            p.error("--capture-display must name a local X11 display, such as :99")
        if args.capture_fps <= 0 or (args.capture_window is not None and args.capture_window <= 0):
            p.error("--capture-fps and --capture-window must be positive")
        if args.crop and args.crop not in {"auto", "none"} and not re.fullmatch(r"\d+:\d+:\d+:\d+", args.crop):
            p.error("--crop must be auto, none, or WIDTH:HEIGHT:X:Y")
    elif args.capture_window is not None or args.crop:
        p.error("--capture-window requires --capture-display, and --crop requires a capture input")

    def stop_startup(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_startup)
    with tempfile.TemporaryDirectory(prefix="stereo-live-") as tmp, ExitStack() as stack:
        workspace = pathlib.Path(tmp)
        try:
            source_file = select_source_file(args, workspace)
        except (OSError, ValueError) as exc:
            p.error(str(exc))
        source_kind = "owned-iframe-demo" if source_file is None else "local"
        if args.tmdb_id is not None:
            source_kind = "tmdb"
        provider = None
        browser = None
        proc = None
        server = None
        try:
            crop = None
            if args.capture_display or args.browser_url:
                try:
                    if args.browser_url:
                        args.capture_display, browser = stack.enter_context(virtual_browser(args, workspace))
                    input_args, width, height, crop = capture_input(args)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    p.error(f"Cannot prepare X11 capture: {exc}")
                source_kind = "browser"
                input_kind = "headless-browser" if browser is not None else "x11-capture"
            else:
                provider = DemoProvider(source_file, workspace)
                provider.wait_ready()
                source = resolve_owned_embed(provider)
                print("Resolved owned embed's declared HLS source", flush=True)
                width, height = provider.width, provider.height
                input_args = [
                    "-protocol_whitelist", "http,tcp",
                    "-rw_timeout", "15000000", "-live_start_index", "-1", "-i", source,
                ]
                input_kind = "iframe-declared-hls"
            hls = workspace / "hls"
            output_playlist = hls / "live.m3u8"
            buffer_segments = (args.buffer_seconds + SEGMENT_SECONDS - 1) // SEGMENT_SECONDS
            proc = encode(input_args, hls, output_playlist.name, width, height,
                          playlist_segments=6 + buffer_segments, crop=crop)

            class Handler(HandlerBase):
                def extra_headers(self):
                    if args.origin and self.headers.get("Origin") == args.origin:
                        self.send_header("Access-Control-Allow-Origin", args.origin)
                        self.send_header("Vary", "Origin")

                def do_GET(self):
                    path = urlsplit(self.path).path
                    if path == "/health":
                        ready = ((provider is None or provider.ready())
                                 and (browser is None or browser.poll() is None) and proc.poll() is None
                                 and buffered_playlist(output_playlist, args.buffer_seconds) is not None)
                        data = {
                            "ready": ready, "ffmpeg_running": proc.poll() is None,
                            "width": width, "height": height, "layout": "mono",
                            "source": source_kind,
                            "stream": "/live.m3u8", "input_kind": input_kind,
                            "playback_buffer_seconds": args.buffer_seconds,
                        }
                        if provider is not None:
                            data["provider_running"] = provider.proc.poll() is None
                            data["provider_requests"] = provider.stats()
                        else:
                            data["crop"] = crop
                        if args.tmdb_id is not None:
                            data["tmdb_id"] = args.tmdb_id
                        return self.respond(200 if ready else 503, json.dumps(data).encode(), "application/json")
                    if path == "/":
                        return self.respond(200, OUTPUT_PAGE, "text/html; charset=utf-8")
                    if path == "/live.m3u8":
                        playlist = buffered_playlist(output_playlist, args.buffer_seconds)
                        if playlist is None:
                            return self.respond(503, b"Buffering the stream", "text/plain")
                        return self.respond(200, playlist, HLS_TYPE)
                    # Only the synthetic provider is public; local-file input remains
                    # on the private provider. The output is still public unless
                    # the operator places it behind authentication.
                    if provider is not None and source_file is None and path in ("/demo", "/demo/"):
                        return self.respond(200, DEMO, "text/html; charset=utf-8")
                    if provider is not None and source_file is None and path.startswith("/demo/"):
                        return self.respond(*provider.response(path.removeprefix("/demo")))
                    return self.respond(*media_response(hls, path.removeprefix("/"), "live.m3u8"))

            server = ThreadingHTTPServer((args.host, args.port), Handler)

            def stop(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)

            def monitor():
                while (proc.poll() is None and (provider is None or provider.proc.poll() is None)
                       and (browser is None or browser.poll() is None)):
                    time.sleep(.5)
                server.shutdown()

            threading.Thread(target=monitor, daemon=True).start()
            print(f"HTTP service on {args.host}:{args.port}; {input_kind} decoder running", flush=True)
            server.serve_forever()
        finally:
            if server:
                server.server_close()
            stop_process(proc)
            if provider is not None:
                provider.close()


if __name__ == "__main__":
    main()
