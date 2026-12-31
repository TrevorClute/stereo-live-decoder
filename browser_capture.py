"""Reference for an iframe-only player, using an owned, silent HLS fixture.

No remote URLs, network interception, hidden media enumeration or authenticated
sessions are accepted. Capture the rendered surface of the local fixture.
"""
import pathlib
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

WIDTH, HEIGHT, CAPTURE_FPS = 640, 360, 12
HOST_PAGE = b"""<!doctype html><meta charset="utf-8"><style>
html,body,iframe{width:100%;height:100%;margin:0;border:0;display:block;background:#000}
</style><iframe title="Owned player" src="/embed/movie/1" allow="autoplay"></iframe>"""
PLAYER_PAGE = b"""<!doctype html><meta charset="utf-8"><style>
html,body,video{width:100%;height:100%;margin:0;display:block;background:#000;object-fit:contain}
</style><video muted autoplay playsinline loop></video><script src="/player.js" defer></script>"""
PLAYER_JS = rb"""
(async () => {
  const video = document.querySelector('video');
  const ms = new MediaSource();
  video.src = URL.createObjectURL(ms);
  await new Promise(resolve => ms.addEventListener('sourceopen', resolve, {once:true}));
  const sb = ms.addSourceBuffer('video/mp4; codecs="avc1.42C01E"');
  // This is the mock provider's own player; the decoder does not inspect these
  // requests or read this script. It only sees the rendered iframe.
  const base = '/media/';
  const manifest = await (await fetch(base + 'index.m3u8')).text();
  const init = manifest.match(/#EXT-X-MAP:URI="([^"]+)"/)[1];
  const segments = manifest.split(/\r?\n/).filter(line => line.endsWith('.m4s'));
  for (const name of [init, ...segments]) {
    const bytes = await (await fetch(base + name)).arrayBuffer();
    await new Promise((resolve, reject) => {
      sb.addEventListener('updateend', resolve, {once:true});
      sb.addEventListener('error', reject, {once:true});
      sb.appendBuffer(bytes);
    });
  }
  ms.endOfStream();
  await video.play();
})().catch(error => { document.body.dataset.playerError = String(error); });
"""
MEDIA_TYPES = {
    "index.m3u8": "application/vnd.apple.mpegurl",
    "init.mp4": "video/mp4",
}


class OwnedIframeFixture:
    """Generate and serve a tiny silent VOD HLS player on loopback."""
    def __init__(self, workspace):
        self.folder = pathlib.Path(workspace) / "browser-fixture"
        self.folder.mkdir()
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            f"testsrc2=size={WIDTH}x{HEIGHT}:rate=24", "-t", "6",
            "-an", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.0",
            "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "48", "-keyint_min", "48", "-sc_threshold", "0", "-f", "hls",
            "-hls_time", "2", "-hls_playlist_type", "vod",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", str(self.folder / "part%03d.m4s"),
            str(self.folder / "index.m3u8")
        ], check=True, timeout=30)
        self.lock = threading.Lock()
        self.requests = {"page": 0, "embed": 0, "media": 0}
        self.frames = 0
        self.error = None
        self.stop = threading.Event()
        self.capture_thread = None
        self.proc = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                status, body, mime, counter = owner.response(path)
                if counter and status == 200:
                    with owner.lock:
                        owner.requests[counter] += 1
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def response(self, path):
        if path == "/host":
            return 200, HOST_PAGE, "text/html; charset=utf-8", "page"
        if path == "/embed/movie/1":
            return 200, PLAYER_PAGE, "text/html; charset=utf-8", "embed"
        if path == "/player.js":
            return 200, PLAYER_JS, "application/javascript", None
        if path.startswith("/media/"):
            name = path.removeprefix("/media/")
            mime = MEDIA_TYPES.get(name)
            if mime is None and re.fullmatch(r"part[0-9]{3}\.m4s", name):
                mime = "video/mp4"
            if mime is not None:
                try:
                    return 200, (self.folder / name).read_bytes(), mime, "media"
                except FileNotFoundError:
                    pass
        return 404, b"Not found", "text/plain", None

    def stats(self):
        with self.lock:
            return {**self.requests, "captured_frames": self.frames, "capture_error": self.error}

    def capture_to(self, proc, chromium_path="/usr/bin/chromium"):
        """Only the known fixture can be rendered. No URL is accepted from callers."""
        from playwright.sync_api import sync_playwright
        self.proc = proc

        def render():
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        executable_path=chromium_path, headless=True,
                        args=["--disable-dev-shm-usage", "--mute-audio"]
                    )
                    try:
                        page = browser.new_page(viewport={"width": WIDTH, "height": HEIGHT},
                                                device_scale_factor=1)
                        # Block every request not addressed to this process's fixture.
                        def route_request(route):
                            u = urlsplit(route.request.url)
                            if f"{u.scheme}://{u.netloc}" == self.origin:
                                route.continue_()
                            else:
                                route.abort()

                        page.route("**/*", route_request)
                        page.goto(self.origin + "/host", wait_until="domcontentloaded")
                        page.wait_for_function("""() => {
                            const d = document.querySelector('iframe')?.contentDocument;
                            const v = d?.querySelector('video');
                            return v && v.readyState >= 2 && !v.paused;
                        }""", timeout=20000)
                        # Captures the rendered viewport, not a media URL or a
                        # protected frame buffer. The fixture is already sized to fill it.
                        interval = 1 / CAPTURE_FPS
                        deadline = time.monotonic()
                        while not self.stop.is_set() and proc.poll() is None:
                            frame = page.screenshot(type="jpeg", quality=82, timeout=5000)
                            proc.stdin.write(frame)
                            proc.stdin.flush()
                            with self.lock:
                                self.frames += 1
                            deadline = max(deadline + interval, time.monotonic())
                            self.stop.wait(max(0, deadline - time.monotonic()))
                    finally:
                        browser.close()
            except Exception as exc:
                with self.lock:
                    self.error = type(exc).__name__
                print("Owned iframe capture failed:", type(exc).__name__, flush=True)
            finally:
                if proc.stdin and not proc.stdin.closed:
                    try:
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass

        self.capture_thread = threading.Thread(target=render, daemon=True)
        self.capture_thread.start()

    def ready(self):
        return self.frames > 0 and self.error is None and self.capture_thread.is_alive()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        if self.capture_thread and self.capture_thread.is_alive():
            self.capture_thread.join(timeout=5)


def start_frame_encoder(output, width=WIDTH, height=HEIGHT):
    """Decode the browser JPEG feed and re-encode monoscopic HLS inside FFmpeg."""
    output = pathlib.Path(output)
    output.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        "-f", "image2pipe", "-framerate", str(CAPTURE_FPS), "-c:v", "mjpeg", "-i", "pipe:0",
        "-an", "-filter_threads", "1", "-vf", f"scale={width}:{height},setsar=1,format=yuv420p",
        "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-tune", "zerolatency",
        "-crf", "21", "-g", str(CAPTURE_FPS*2), "-keyint_min", str(CAPTURE_FPS*2),
        "-sc_threshold", "0", "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
        "-hls_delete_threshold", "2", "-hls_flags", "delete_segments+independent_segments+temp_file",
        "-hls_segment_filename", str(output / "segment%09d.ts"), str(output / "live.m3u8"),
    ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)
