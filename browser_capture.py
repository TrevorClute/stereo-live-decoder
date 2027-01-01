"""Record an owned iframe player running on a private virtual display.

The fixture supplies video and a test tone through MediaSource. FFmpeg sees
only the virtual display and the browser's private audio output device.
"""
import os
import pathlib
import re
import select
import subprocess
import threading
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

WIDTH, HEIGHT = 640, 360
HOST_PAGE = b"""<!doctype html><meta charset="utf-8"><style>
html,body,iframe{width:100%;height:100%;margin:0;border:0;display:block;background:#000}
</style><iframe title="Owned player" src="/embed/movie/1" allow="autoplay"></iframe>"""
REMOTE_HOST_PAGE = b"""<!doctype html><meta charset="utf-8"><style>
html,body,iframe{width:100%;height:100%;margin:0;border:0;display:block;background:#000}
</style><iframe title="Owned player" src="{src}" allow="autoplay"{sandbox}></iframe>
<script src="/remote-player.js" defer></script>"""
REMOTE_PLAYER_JS = rb"""
const frame = document.querySelector('iframe');
const origin = new URL(frame.src).origin;
window.addEventListener('message', event => {
  if (event.source !== frame.contentWindow || event.origin !== origin) return;
  let message = event.data;
  if (typeof message === 'string') {
    try { message = JSON.parse(message); } catch { return; }
  }
  if (message?.type === 'PLAYER_EVENT' && ['play', 'timeupdate'].includes(message.data?.event)) {
    fetch('/playing').catch(() => {});
  }
});
"""
PLAYER_PAGE = b"""<!doctype html><meta charset="utf-8"><style>
html,body,video{width:100%;height:100%;margin:0;display:block;background:#000;object-fit:contain}
</style><video autoplay playsinline loop></video><script src="/player.js" defer></script>"""
PLAYER_JS = rb"""
(async () => {
  const video = document.querySelector('video');
  const ms = new MediaSource();
  video.src = URL.createObjectURL(ms);
  await new Promise(resolve => ms.addEventListener('sourceopen', resolve, {once:true}));
  const sb = ms.addSourceBuffer('video/mp4; codecs="avc1.42C01E,mp4a.40.2"');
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
  video.requestVideoFrameCallback(() => { fetch('/playing').catch(() => {}); });
})().catch(error => { document.body.dataset.playerError = String(error); });
"""
MEDIA_TYPES = {
    "index.m3u8": "application/vnd.apple.mpegurl",
    "init.mp4": "video/mp4",
}


class OwnedIframeFixture:
    """Generate and serve a tiny VOD HLS player on loopback."""
    def __init__(self, workspace, *, media_file=None, iframe_url=None, media_hosts=(),
                 size=(WIDTH, HEIGHT), sandbox=True):
        self.folder = pathlib.Path(workspace) / "browser-fixture"
        self.folder.mkdir()
        self.iframe_url = iframe_url
        self.media_hosts = media_hosts
        self.sandbox = sandbox
        self.width, self.height = size
        if not iframe_url:
            source = (["-i", str(media_file)] if media_file else
                      ["-f", "lavfi", "-i", f"testsrc2=size={WIDTH}x{HEIGHT}:rate=24"])
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", *source, "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000", "-t", "6", "-shortest",
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:a", "aac", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.0",
                "-threads", "2", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-g", "48", "-keyint_min", "48", "-sc_threshold", "0", "-f", "hls",
                "-hls_time", "2", "-hls_playlist_type", "vod",
                "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                "-hls_segment_filename", str(self.folder / "part%03d.m4s"),
                str(self.folder / "index.m3u8")
            ], check=True, timeout=30)
        self.lock = threading.Lock()
        self.requests = {"page": 0, "embed": 0, "media": 0}
        self.playing = threading.Event()
        self.processes = []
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
            if self.iframe_url:
                sandbox = b' sandbox="allow-scripts allow-same-origin"' if self.sandbox else b""
                body = REMOTE_HOST_PAGE.replace(b"{sandbox}", sandbox)
                body = body.replace(b"{src}", escape(self.iframe_url, quote=True).encode())
            else:
                body = HOST_PAGE
            return 200, body, "text/html; charset=utf-8", "page"
        if path == "/remote-player.js" and self.iframe_url:
            return 200, REMOTE_PLAYER_JS, "application/javascript", None
        if path == "/embed/movie/1":
            return 200, PLAYER_PAGE, "text/html; charset=utf-8", "embed"
        if path == "/player.js":
            return 200, PLAYER_JS, "application/javascript", None
        if path == "/playing":
            self.playing.set()
            return 204, b"", "text/plain", None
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
            return {**self.requests, "browser_playing": self.playing.is_set()}

    def capture_inputs(self, chromium_path, fps):
        """Launch the loopback fixture and return only screen and audio inputs."""
        read_fd, write_fd = os.pipe()
        try:
            try:
                display = subprocess.Popen([
                    "Xvfb", "-displayfd", str(write_fd), "-screen", "0",
                    f"{self.width}x{self.height}x24", "-nolisten", "tcp",
                ], pass_fds=(write_fd,))
                self.processes.append(display)
            finally:
                os.close(write_fd)
            if not select.select([read_fd], [], [], 10)[0]:
                raise RuntimeError("The capture display did not initialize")
            number = os.read(read_fd, 32).decode("ascii").strip()
            if not number.isdecimal():
                raise RuntimeError("Xvfb did not provide a capture display")
        finally:
            os.close(read_fd)

        display_name = f":{number}"
        pulse_socket = self.folder / "pulse.sock"
        pulse_server = f"unix:{pulse_socket}"
        sink = "browser_capture"
        runtime = self.folder / "pulse"
        runtime.mkdir(mode=0o700)
        env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TZ") if key in os.environ}
        env.update(DISPLAY=display_name, PULSE_RUNTIME_PATH=str(runtime), PULSE_SERVER=pulse_server, PULSE_SINK=sink)
        audio = subprocess.Popen([
            "pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1", "--disable-shm=yes",
            "--log-level=error", "--load", f"module-null-sink sink_name={sink} rate=48000",
            "--load", f"module-native-protocol-unix socket={pulse_socket}",
        ], env=env)
        self.processes.append(audio)
        deadline = time.monotonic() + 5
        while not pulse_socket.is_socket():
            if audio.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("The browser's capture audio device did not initialize")
            time.sleep(.05)

        hosts = ["127.0.0.1"]
        if self.iframe_url:
            hosts += [urlsplit(self.iframe_url).hostname, *self.media_hosts]
        resolver = ", ".join(["MAP * ~NOTFOUND", *(f"EXCLUDE {host}" for host in hosts)])
        browser = subprocess.Popen([
            chromium_path, "--ozone-platform=x11", "--no-sandbox", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking", "--disable-dev-shm-usage",
            "--no-proxy-server", f"--host-resolver-rules={resolver}",
            "--autoplay-policy=no-user-gesture-required", "--kiosk",
            f"--user-data-dir={self.folder / 'chromium'}", self.origin + "/host",
        ], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.processes.append(browser)
        deadline = time.monotonic() + 35
        while not self.playing.wait(.2):
            if browser.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("The iframe did not start video playback")

        return [
            "-thread_queue_size", "128", "-f", "x11grab", "-framerate", str(fps),
            "-draw_mouse", "0", "-video_size", f"{self.width}x{self.height}", "-i", display_name,
            "-thread_queue_size", "128", "-f", "pulse", "-server", pulse_server, "-i", f"{sink}.monitor",
        ]

    def ready(self):
        return self.playing.is_set() and all(proc.poll() is None for proc in self.processes)

    def close(self):
        for proc in reversed(self.processes):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        self.server.shutdown()
        self.server.server_close()
