#!/usr/bin/env python3
"""Serve on-demand HLS streams keyed by IMDb movie or episode identifiers."""

import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from service import (
    DEFAULT_BUFFER_SECONDS, HLS_TYPE, SEGMENT, SEGMENT_SECONDS, SNEEZE_TMDB_ID,
    HandlerBase, buffered_playlist, capture_input, encode, media_response,
    select_source_file, source_input, stop_process, virtual_browser,
)

MOVIE_ID = re.compile(r"tt[0-9]+")
CATALOG_KEY = re.compile(r"tt[0-9]+(?:/(?:0|[1-9][0-9]*)/[1-9][0-9]*)?")
SEGMENT_PATH = re.compile(r"/streams/([0-9a-f]{32})/(segment[0-9]{9,}\.ts)")
PLAYLIST = "live.m3u8"


def load_catalog(path):
    catalog = {"tt0000008": None}
    if not path:
        return catalog
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, dict):
        raise ValueError("IMDb catalog must be a JSON object")
    for key, source in entries.items():
        if not CATALOG_KEY.fullmatch(key) or not isinstance(source, str) or not source:
            raise ValueError(f"Invalid IMDb catalog entry: {key}")
        url = urlsplit(source)
        if url.scheme and (url.scheme not in {"http", "https"} or not url.hostname
                           or url.username is not None or url.password is not None):
            raise ValueError(f"Expected a local media filename or HTTP(S) URL for {key}")
        catalog[key] = source
    return catalog


def requested_title(params, catalog):
    if set(params) - {"imdb", "season", "episode"} or any(len(v) != 1 for v in params.values()):
        raise ValueError("Use one imdb parameter and, for TV, season and episode parameters")
    imdb = params.get("imdb", [""])[0]
    if not MOVIE_ID.fullmatch(imdb):
        raise ValueError("imdb must be an IMDb title ID such as tt0000008")
    season = params.get("season", [""])[0]
    episode = params.get("episode", [""])[0]
    if "season" in params or "episode" in params:
        if not re.fullmatch(r"0|[1-9][0-9]*", season) or not re.fullmatch(r"[1-9][0-9]*", episode):
            raise ValueError("Supply a nonnegative season and a positive episode")
        return f"{imdb}/{season}/{episode}"
    return imdb if imdb in catalog else f"{imdb}/1/1"


class Stream:
    def __init__(self, title, source, args, audio_mode=None):
        self.token = uuid4().hex
        self.folder = None
        self.last_access = time.monotonic()
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(title, source, args, audio_mode), daemon=True)
        self.thread.start()

    def run(self, title, source, args, audio_mode):
        try:
            with tempfile.TemporaryDirectory(prefix="stereo-imdb-") as tmp, ExitStack() as stack:
                self.folder = Path(tmp)
                browser = None
                crop = None
                if source and urlsplit(source).scheme:
                    capture = argparse.Namespace(
                        browser_url=source, browser_size=args.browser_size,
                        browser_warmup=args.browser_warmup, capture_window=None,
                        capture_fps=args.capture_fps, crop=args.crop,
                    )
                    capture.capture_display, browser = stack.enter_context(virtual_browser(capture, self.folder))
                    input_args, width, height, crop = capture_input(capture)
                else:
                    local = argparse.Namespace(
                        input=source or "", tmdb_id=SNEEZE_TMDB_ID if source is None else None,
                        tmdb_catalog="", media_root=args.media_root,
                    )
                    path = select_source_file(local, self.folder)
                    input_args, sw, sh = source_input(path)
                    if min(sw, sh) < 2:
                        raise ValueError("Video must be at least two pixels wide and tall")
                    width, height = int(sw // 2) * 2, int(sh // 2) * 2

                buffer_segments = (args.buffer_seconds + SEGMENT_SECONDS - 1) // SEGMENT_SECONDS
                if audio_mode:
                    audio = ("sine=frequency=440:sample_rate=48000,volume=0.5"
                             if audio_mode == "tone" else "anullsrc=r=48000:cl=stereo")
                    input_args.extend(["-re", "-f", "lavfi", "-i", audio])
                encoder = encode(input_args, self.folder, PLAYLIST, width, height,
                                 playlist_segments=6 + buffer_segments, crop=crop,
                                 audio_input=1 if audio_mode else 0)
                stack.callback(stop_process, encoder)
                while not self.stop.wait(.25):
                    if encoder.poll() is not None or (browser is not None and browser.poll() is not None):
                        raise RuntimeError("Capture or encoder exited")
                    if time.monotonic() - self.last_access >= args.idle_seconds:
                        return
                    if not self.ready.is_set() and self.playlist(args.buffer_seconds) is not None:
                        self.ready.set()
        except (OSError, ValueError, RuntimeError, IndexError, KeyError, subprocess.SubprocessError) as exc:
            print(f"IMDb stream {title} failed: {exc}", file=sys.stderr, flush=True)
        finally:
            self.finished.set()
            self.ready.set()

    def playlist(self, buffer_seconds):
        return buffered_playlist(self.folder / PLAYLIST, buffer_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", default=os.getenv("IMDB_CATALOG", ""))
    parser.add_argument("--media-root", default=os.getenv("MEDIA_ROOT", "media"))
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.getenv("PORT", "8090"))
    parser.add_argument("--origin", default=os.getenv("PWA_ORIGIN", ""))
    parser.add_argument("--buffer-seconds", type=int,
                        default=os.getenv("PLAYBACK_BUFFER_SECONDS", str(DEFAULT_BUFFER_SECONDS)))
    parser.add_argument("--idle-seconds", type=int, default=120)
    parser.add_argument("--startup-timeout", type=int, default=45)
    parser.add_argument("--browser-size", default="1920x1080")
    parser.add_argument("--browser-warmup", type=int, default=5)
    parser.add_argument("--capture-fps", type=int, default=60)
    parser.add_argument("--crop", choices=("auto", "none"), default="auto")
    args = parser.parse_args()
    if args.buffer_seconds < 0 or args.browser_warmup < 0:
        parser.error("Buffer and warmup must be nonnegative")
    if args.idle_seconds <= args.startup_timeout or min(args.startup_timeout, args.capture_fps) <= 0:
        parser.error("Idle timeout must exceed the positive startup timeout, and capture FPS must be positive")
    if not re.fullmatch(r"[1-9][0-9]*x[1-9][0-9]*", args.browser_size):
        parser.error("Browser size must be WIDTHxHEIGHT")
    try:
        catalog = load_catalog(args.catalog)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    streams = {}
    lock = threading.Lock()
    stopping = threading.Event()

    class Handler(HandlerBase):
        def extra_headers(self):
            if args.origin and self.headers.get("Origin") == args.origin:
                self.send_header("Access-Control-Allow-Origin", args.origin)
                self.send_header("Vary", "Origin")

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/health":
                return self.respond(200, b'{"ready":true}', "application/json")
            if url.path == "/" + PLAYLIST:
                return self.serve_playlist(url.query)
            match = SEGMENT_PATH.fullmatch(url.path)
            if match:
                token, segment = match.groups()
                with lock:
                    stream = next((s for s in streams.values() if s.token == token and not s.finished.is_set()), None)
                    if stream is not None:
                        stream.last_access = time.monotonic()
                if stream is not None and stream.folder is not None:
                    return self.respond(*media_response(stream.folder, segment, PLAYLIST))
            return self.respond(404, b"Not found", "text/plain")

        def serve_playlist(self, query):
            try:
                params = parse_qs(query, keep_blank_values=True, max_num_fields=4)
                audio = params.pop("audio", None)
                title = requested_title(params, catalog)
                if audio is not None and (audio not in (["silence"], ["tone"]) or title != "tt0000008"
                                          or catalog.get(title) is not None):
                    raise ValueError("audio=silence and audio=tone are only available for the built-in sample")
            except ValueError as exc:
                return self.respond(400, str(exc).encode(), "text/plain")
            if title not in catalog:
                return self.respond(404, b"No source configured for this title or episode", "text/plain")
            with lock:
                if stopping.is_set():
                    return self.respond(503, b"Service is shutting down", "text/plain")
                for key, stream in list(streams.items()):
                    if stream.finished.is_set():
                        del streams[key]
                audio_mode = audio[0] if audio else None
                key = title, audio_mode
                if key not in streams:
                    streams[key] = Stream(title, catalog[title], args, audio_mode)
                stream = streams[key]
                stream.last_access = time.monotonic()
            if not stream.ready.wait(args.startup_timeout):
                return self.respond(503, b"Buffering the stream. Retry shortly.", "text/plain")
            if stream.finished.is_set():
                return self.respond(502, b"The configured source did not produce a stream", "text/plain")
            playlist = stream.playlist(args.buffer_seconds)
            if playlist is None:
                return self.respond(503, b"Buffering the stream. Retry shortly.", "text/plain")
            prefix = f"/streams/{stream.token}/".encode("ascii")
            body = b"\n".join(
                prefix + line if SEGMENT.fullmatch(line.decode("ascii")) else line
                for line in playlist.splitlines()
            ) + b"\n"
            return self.respond(200, body, HLS_TYPE)

    with ThreadingHTTPServer((args.host, args.port), Handler) as server:
        def stop(signum, frame):
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        print(f"IMDb HLS API listening on {args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        finally:
            with lock:
                active = list(streams.values())
                for stream in active:
                    stream.stop.set()
            for stream in active:
                stream.thread.join()


if __name__ == "__main__":
    main()
