#!/usr/bin/env python3
"""Start an approved iframe capture on demand and serve its HLS output."""

import hmac
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from browser_capture import OwnedIframeFixture
from service import HandlerBase, HLS_TYPE, OUTPUT_PAGE, SEGMENT, encode, media_response, stop_process


TITLE = re.compile(r"(?:movie/[1-9][0-9]{0,9}|tv/[1-9][0-9]{0,9}/(?:0|[1-9][0-9]{0,3})/[1-9][0-9]{0,3})")
HOST = re.compile(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+")
STREAM = re.compile(r"/streams/([0-9a-f]{32})/(live\.m3u8|segment[0-9]{9,}\.ts)")
SAMPLE_KEY = "movie/105158"
SAMPLE = "https://upload.wikimedia.org/wikipedia/commons/7/70/Record_of_a_sneeze.ogv"
PLAYLIST = "live.m3u8"
IDLE_SECONDS = 50
PREVIEW_SCRIPT = b"""<p id="captureStatus" role="status">Preparing Chromium capture&hellip;</p>
<script>
(async () => {
    const status = document.getElementById('captureStatus');
    try {
        let response;
        do { response = await fetch('/api/capture/movie/105158', {cache:'no-store'}); }
        while (response.status === 202);
        if (!response.ok) throw new Error('The browser capture could not start.');
        document.querySelector('video').src = (await response.json()).playlist;
        status.remove();
    } catch (error) { status.textContent = error.message; }
})();
</script>"""


def load_sources(raw):
    sources = json.loads(raw or "{}")
    if not isinstance(sources, dict):
        raise ValueError("CAPTURE_IFRAME_SOURCES must be a JSON object")
    for key, source in sources.items():
        if not TITLE.fullmatch(key) or key == SAMPLE_KEY or not isinstance(source, str):
            raise ValueError("Invalid or reserved capture title key")
        url = urlsplit(source)
        if (url.scheme != "https" or not HOST.fullmatch(url.hostname or "") or url.username is not None
                or url.password is not None or url.port not in (None, 443) or url.fragment
                or any(char.isspace() for char in source)):
            raise ValueError("Capture URLs must be operator-configured HTTPS iframe pages")
    return sources


class CaptureSession:
    def __init__(self, title, iframe, hosts, fps):
        self.title = title
        self.id = uuid4().hex
        self.last_access = time.monotonic()
        self.folder = None
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(iframe, hosts, fps), daemon=True)
        self.thread.start()

    def run(self, iframe, hosts, fps):
        try:
            with tempfile.TemporaryDirectory(prefix="stereo-capture-") as work:
                workspace = Path(work)
                self.folder = workspace / "hls"
                sample = None
                size = (640, 360)
                if not iframe:
                    size = (480, 360)
                    sample = workspace / "fred-ott.ogv"
                    with urlopen(Request(SAMPLE, headers={"User-Agent": "StereoCinema/1.0 (public-domain playback test)"}), timeout=15) as response:
                        data = response.read(2_000_001)
                    if len(data) > 2_000_000 or not data.startswith(b"OggS"):
                        raise ValueError("The public-domain test clip was unavailable")
                    sample.write_bytes(data)
                capture = OwnedIframeFixture(workspace, media_file=sample, iframe_url=iframe, media_hosts=hosts, size=size)
                proc = None
                try:
                    inputs = capture.capture_inputs(os.getenv("CHROMIUM_PATH", "/usr/bin/chromium"), fps)
                    proc = encode(inputs, self.folder, PLAYLIST, *size, fps=fps, audio_map="1:a:0")
                    while not self.stop.wait(.2) and capture.ready() and proc.poll() is None:
                        if time.monotonic() - self.last_access > IDLE_SECONDS:
                            break
                        if (self.folder / PLAYLIST).is_file():
                            self.ready.set()
                finally:
                    stop_process(proc)
                    capture.close()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Capture {self.title} failed ({type(exc).__name__})", flush=True)
        finally:
            self.finished.set()
            self.ready.set()


def main():
    sources = load_sources(os.getenv("CAPTURE_IFRAME_SOURCES", ""))
    hosts = tuple(host.strip() for host in os.getenv("CAPTURE_MEDIA_HOSTS", "").split(",") if host.strip())
    if any(not HOST.fullmatch(host) for host in hosts):
        raise ValueError("CAPTURE_MEDIA_HOSTS must contain exact hostnames")
    token = os.getenv("CAPTURE_ACCESS_TOKEN", "")
    if sources and len(token) < 24:
        raise ValueError("Configure CAPTURE_ACCESS_TOKEN for operator-provided sources")
    authorization = ("Bearer " + token).encode()
    allowed_origin = os.getenv("PWA_ORIGIN", "")
    fps = int(os.getenv("OUTPUT_FPS", "30"))
    if fps not in (24, 30, 60):
        raise ValueError("Unsupported output FPS")
    lock = threading.Lock()
    active = None

    class Handler(HandlerBase):
        def extra_headers(self):
            self.send_header("Referrer-Policy", "no-referrer")
            if allowed_origin and self.headers.get("Origin") == allowed_origin:
                self.send_header("Access-Control-Allow-Origin", allowed_origin)
                self.send_header("Vary", "Origin")

        def do_OPTIONS(self):
            if self.headers.get("Origin") != allowed_origin or not allowed_origin:
                return self.respond(403, b"", "text/plain")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization")
            self.extra_headers()
            self.end_headers()

        def log_request(self, code="-", size="-"):
            if STREAM.fullmatch(urlsplit(self.path).path):
                self.log_message("HLS stream request: %s", code)
            else:
                super().log_request(code, size)

        def json(self, status, payload):
            return self.respond(status, json.dumps(payload).encode(), "application/json")

        def select_title(self, title):
            nonlocal active
            if not TITLE.fullmatch(title) or (title != SAMPLE_KEY and title not in sources):
                return 404, {"error": "No iframe capture is configured for this title."}
            if title != SAMPLE_KEY and not hmac.compare_digest(self.headers.get("Authorization", "").encode(), authorization):
                return 401, {"error": "A capture access key is required."}
            with lock:
                if not active or active.finished.is_set():
                    active = CaptureSession(title, sources.get(title), hosts, fps)
                if active.title != title:
                    return 409, {"error": "The capture server is busy with another title."}
                session = active
                session.last_access = time.monotonic()
            if not session.ready.wait(24):
                return 202, {"status": "preparing"}
            if session.finished.is_set():
                return 502, {"error": "The iframe did not produce a playable capture."}
            return 200, {"playlist": f"/streams/{session.id}/{PLAYLIST}"}

        def do_GET(self):
            path = urlsplit(self.path).path
            if path.startswith("/api/capture/"):
                title = path.removeprefix("/api/capture/")
                if title != SAMPLE_KEY:
                    return self.json(404, {"error": "Only Fred Ott's Sneeze (TMDB 105158) is available."})
                return self.json(*self.select_title(title))
            if path == "/health":
                return self.json(200, {"ready": True, "layout": "mono", "fps": fps, "input_kind": "rendered-iframe"})
            if path == "/":
                description = b"Live Chromium capture of the public-domain Fred Ott clip. Unmute to hear the test tone."
                page = OUTPUT_PAGE.replace(b"{description}", description).replace(b' src="/live.m3u8"', b'')
                return self.respond(200, page.replace(b"</html>", PREVIEW_SCRIPT + b"</html>"), "text/html; charset=utf-8")
            if path == "/" + PLAYLIST:
                status, selection = self.select_title(SAMPLE_KEY)
                if status != 200:
                    return self.json(503 if status == 202 else status, selection)
                prefix = selection["playlist"].removesuffix(PLAYLIST).encode()
                with lock:
                    if active is None or active.title != SAMPLE_KEY:
                        return self.respond(503, b"Capture restarting", "text/plain")
                    status, body, mime = media_response(active.folder, PLAYLIST, PLAYLIST)
                if status == 200:
                    body = b"\n".join(prefix + line if SEGMENT.fullmatch(line.decode()) else line
                                      for line in body.splitlines()) + b"\n"
                return self.respond(status, body, mime)
            stream = STREAM.fullmatch(path)
            if stream:
                session_id, name = stream.groups()
                with lock:
                    if active and active.id == session_id and not active.finished.is_set() and active.ready.is_set():
                        active.last_access = time.monotonic()
                        response = media_response(active.folder, name, PLAYLIST)
                    else:
                        response = 404, b"Capture expired", "text/plain"
                return self.respond(*response)
            return self.respond(404, b"Not found", "text/plain")

    with ThreadingHTTPServer((os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "8090"))), Handler) as server:
        def shutdown(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        print(f"Iframe capture API listening on port {server.server_port}", flush=True)
        try:
            server.serve_forever()
        finally:
            with lock:
                session = active
                if session:
                    session.stop.set()
            if session:
                session.thread.join(timeout=8)


if __name__ == "__main__":
    main()
