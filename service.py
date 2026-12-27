#!/usr/bin/env python3
"""Controlled iframe/HLS provider + one continuous monoscopic FFmpeg decoder."""
import argparse
from html.parser import HTMLParser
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
from urllib.parse import urljoin, urlsplit
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

HLS_TYPE = "application/vnd.apple.mpegurl"
SEGMENT = re.compile(r"segment[0-9]{9,}\.ts")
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
<h1>Stereo Live Decoder</h1><video controls playsinline autoplay muted src="/live.m3u8"></video>
<p>Monoscopic output; lens correction runs in the PWA. <a href="/demo/">Source iframe demo</a> &middot; <a href="/health">Health</a></p></html>'''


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
        return ["-re", "-f", "lavfi", "-i", "testsrc2=size=960x540:rate=24"], 960, 540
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


def encode(input_args, directory, filename, width, height):
    directory.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", *input_args,
        "-filter_threads", "1", "-vf", f"scale={width}:{height},setsar=1,fps=24,format=yuv420p",
        "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency",
        "-crf", "21", "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "128k", "-f", "hls", "-hls_time", "2",
        "-hls_list_size", "6", "-hls_delete_threshold", "2",
        "-hls_flags", "delete_segments+independent_segments+temp_file",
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
    def __init__(self, args, workspace):
        self.folder = workspace / "provider"
        self.args = args
        self.proc = None
        self.server = None
        self.thread = None
        self.lock = threading.Lock()
        self.reads = {"embed_requests": 0, "playlist_requests": 0, "segment_requests": 0}
        inp, sw, sh = source_input(args)
        self.width, self.height = fit(sw, sh, 960, 540)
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
    p.add_argument("--media-root", default=os.getenv("MEDIA_ROOT", "media"))
    p.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("PORT", "8090")))
    p.add_argument("--width", type=positive, default=960)
    p.add_argument("--height", type=positive, default=540)
    p.add_argument("--origin", default=os.getenv("PWA_ORIGIN", ""))
    args = p.parse_args()

    with tempfile.TemporaryDirectory(prefix="stereo-live-") as tmp:
        workspace = pathlib.Path(tmp)
        provider = DemoProvider(args, workspace)
        proc = None
        server = None
        try:
            provider.wait_ready()
            source = resolve_owned_embed(provider)
            print("Resolved owned embed's declared HLS source", flush=True)
            width, height = fit(provider.width, provider.height, args.width, args.height)
            hls = workspace / "hls"
            # FFmpeg directly demuxes/decompresses HLS and re-encodes the frames.
            # The optical correction and stereo duplication remain in the PWA.
            proc = encode([
                "-protocol_whitelist", "http,tcp",
                "-rw_timeout", "15000000", "-live_start_index", "-1", "-i", source,
            ], hls, "live.m3u8", width, height)

            class Handler(HandlerBase):
                def extra_headers(self):
                    if args.origin and self.headers.get("Origin") == args.origin:
                        self.send_header("Access-Control-Allow-Origin", args.origin)
                        self.send_header("Vary", "Origin")

                def do_GET(self):
                    path = urlsplit(self.path).path
                    if path == "/health":
                        ready = provider.ready() and (hls / "live.m3u8").is_file() and proc.poll() is None
                        data = {
                            "ready": ready, "ffmpeg_running": proc.poll() is None,
                            "width": width, "height": height, "layout": "mono",
                            "source": "local" if args.input else "owned-iframe-demo",
                            "stream": "/live.m3u8", "input_kind": "iframe-declared-hls",
                            "provider_running": provider.proc.poll() is None,
                            "provider_requests": provider.stats(),
                        }
                        return self.respond(200 if ready else 503, json.dumps(data).encode(), "application/json")
                    if path == "/":
                        return self.respond(200, OUTPUT_PAGE, "text/html; charset=utf-8")
                    # Only the synthetic provider is public; local-file input remains
                    # on the private provider. The output is still public unless
                    # the operator places it behind authentication.
                    if not args.input and path in ("/demo", "/demo/"):
                        return self.respond(200, DEMO, "text/html; charset=utf-8")
                    if not args.input and path.startswith("/demo/"):
                        return self.respond(*provider.response(path.removeprefix("/demo")))
                    return self.respond(*media_response(hls, path.removeprefix("/"), "live.m3u8"))

            server = ThreadingHTTPServer((args.host, args.port), Handler)

            def stop(signum, frame):
                threading.Thread(target=server.shutdown, daemon=True).start()

            signal.signal(signal.SIGTERM, stop)
            signal.signal(signal.SIGINT, stop)

            def monitor():
                while proc.poll() is None and provider.proc.poll() is None:
                    time.sleep(.5)
                server.shutdown()

            threading.Thread(target=monitor, daemon=True).start()
            print(f"HTTP service on {args.host}:{args.port}; provider and decoder running", flush=True)
            server.serve_forever()
        finally:
            if server:
                server.server_close()
            stop_process(proc)
            provider.close()


if __name__ == "__main__":
    main()
