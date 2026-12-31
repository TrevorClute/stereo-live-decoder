"""Exercise the full direct-HLS service with an independent generated source."""
import functools
import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from service import direct_hls_playback, encode, stop_process


class DirectSourceTests(unittest.TestCase):
    def test_rejects_non_hls_and_unsafe_urls(self):
        for url in ("file:///tmp/index.m3u8", "https://example.invalid/player",
                    "http://example.invalid/index.m3u8",
                    "https://user:pass@example.invalid/index.m3u8",
                    "https://example.invalid/index.m3u8#fragment",
                    "https://example.invalid:99999/index.m3u8"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                direct_hls_playback(url, "live")

    def test_direct_vod_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=320x180:rate=30", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000", "-t", "4",
                "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                "-g", "60", "-c:a", "aac", "-f", "hls", "-hls_time", "2",
                "-hls_playlist_type", "vod", str(root / "index.m3u8")
            ], check=True)
            requests = []

            class SourceHandler(http.server.SimpleHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    super().do_GET()

                def log_message(self, *_):
                    pass

            upstream = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(SourceHandler, directory=tmp))
            thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            thread.start()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                output_port = sock.getsockname()[1]
            source_url = f"http://127.0.0.1:{upstream.server_port}/index.m3u8"
            output_url = f"http://127.0.0.1:{output_port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            env = dict(os.environ, HLS_SOURCE_URL=source_url, HLS_SOURCE_MODE="vod",
                       LOCAL_VIDEO="", OWNED_PROVIDER_ORIGIN="", OUTPUT_FPS="30",
                       TITLE_KIND="movie", TITLE_ID="1", TITLE_SEASON="", TITLE_EPISODE="")
            proc = subprocess.Popen([
                sys.executable, "-u", "service.py", "--host", "127.0.0.1",
                "--port", str(output_port), "--width", "160", "--height", "100"
            ], env=env)
            try:
                def read(path):
                    with opener.open(output_url + path, timeout=2) as response:
                        return response.read()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        self.fail("Decoder exited before VOD was available")
                    try:
                        raw = read("/health")
                        health = json.loads(raw)
                        if health["complete"]:
                            break
                    except (OSError, urllib.error.HTTPError):
                        pass
                    time.sleep(.25)
                else:
                    self.fail("Direct HLS decoder did not finish")
                self.assertTrue(health["ready"])
                self.assertEqual(health["input_kind"], "direct-hls")
                self.assertEqual(health["fps"], 30)
                self.assertEqual((health["width"], health["height"]), (160, 90))
                self.assertNotIn(source_url.encode(), raw)
                playlist = read("/live.m3u8").decode()
                self.assertIn("#EXT-X-ENDLIST", playlist)
                self.assertGreaterEqual(playlist.count("#EXTINF"), 2)
                segment = root / "decoded.ts"
                segment.write_bytes(read("/segment000000000.ts"))
                streams = json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_entries",
                    "stream=codec_type,codec_name,r_frame_rate,width,height",
                    "-of", "json", str(segment)
                ]))["streams"]
                video = next(s for s in streams if s["codec_type"] == "video")
                audio = next(s for s in streams if s["codec_type"] == "audio")
                self.assertEqual((video["codec_name"], video["r_frame_rate"]), ("h264", "30/1"))
                self.assertEqual(audio["codec_name"], "aac")
                self.assertTrue(requests)
                self.assertTrue(all(path == "/index.m3u8" or path.endswith(".ts") for path in requests), requests)
            finally:
                proc.terminate()
                proc.wait(timeout=15)
                upstream.shutdown()
                upstream.server_close()
                thread.join()

    def test_direct_live_source_keeps_advancing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            producer = encode(["-re", "-f", "lavfi", "-i",
                               "testsrc2=size=320x180:rate=30[out0];sine=frequency=440:sample_rate=48000[out1]"],
                              root, "index.m3u8", 320, 180)
            class Quiet(http.server.SimpleHTTPRequestHandler):
                def log_message(self, *_):
                    pass
            upstream = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(Quiet, directory=tmp))
            thread = threading.Thread(target=upstream.serve_forever, daemon=True)
            thread.start()
            proc = None
            try:
                deadline = time.monotonic() + 15
                while not (root / "index.m3u8").exists():
                    if time.monotonic() > deadline or producer.poll() is not None:
                        self.fail("Live fixture did not start")
                    time.sleep(.2)
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                env = dict(os.environ, LOCAL_VIDEO="", OWNED_PROVIDER_ORIGIN="",
                           HLS_SOURCE_URL=f"http://127.0.0.1:{upstream.server_port}/index.m3u8",
                           HLS_SOURCE_MODE="live", OUTPUT_FPS="30",
                           TITLE_KIND="movie", TITLE_ID="1", TITLE_SEASON="", TITLE_EPISODE="")
                proc = subprocess.Popen([
                    sys.executable, "-u", "service.py", "--host", "127.0.0.1",
                    "--port", str(port), "--width", "160", "--height", "100"
                ], env=env)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                first = None
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        self.fail("Live decoder exited")
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/live.m3u8", timeout=2) as response:
                            manifest = response.read()
                        self.assertNotIn(b"#EXT-X-ENDLIST", manifest)
                        if first is None:
                            first = manifest
                        elif manifest != first:
                            with opener.open(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                                info = json.load(response)
                            self.assertTrue(info["ready"])
                            self.assertEqual(info["input_kind"], "direct-hls")
                            self.assertEqual(info["stream_mode"], "live")
                            self.assertFalse(info["complete"])
                            return
                    except (OSError, urllib.error.HTTPError):
                        pass
                    time.sleep(.4)
                self.fail("Live output did not advance")
            finally:
                stop_process(proc)
                upstream.shutdown()
                upstream.server_close()
                thread.join()
                stop_process(producer)


if __name__ == "__main__":
    unittest.main()
