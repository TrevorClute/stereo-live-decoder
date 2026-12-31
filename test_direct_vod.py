"""Direct MP4 / HLS VOD ingress tests using exclusively generated media."""
import json
import pathlib
import subprocess
import tempfile
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from provider_api import HLS_TYPE, MP4_TYPE, Playback
from service import encode, playback_input


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


class DirectVODTests(unittest.TestCase):
    def test_hls_and_mp4_keep_audio_and_all_segments(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            media = root / "media"
            media.mkdir()
            # Original synthetic video with a test tone, no external content.
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                "testsrc2=size=320x180:rate=60", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000", "-t", "3",
                "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                "-g", "120", "-c:a", "aac", "-movflags", "+faststart",
                str(media / "sample.mp4"),
            ], check=True)
            subprocess.run([
                "ffmpeg", "-v", "error", "-i", str(media / "sample.mp4"),
                "-c", "copy", "-f", "hls", "-hls_time", "2",
                "-hls_playlist_type", "vod", str(media / "sample.m3u8"),
            ], check=True)
            server = ThreadingHTTPServer(("127.0.0.1", 0),
                                        partial(QuietHandler, directory=d))
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                for extension, mime, fps in (("mp4", MP4_TYPE, 60),
                                             ("m3u8", HLS_TYPE, 24)):
                    with self.subTest(extension=extension, fps=fps):
                        playback = Playback(base + "/embed/movie/1",
                                            base + "/media/sample." + extension,
                                            320, 180, mime, "vod")
                        out = root / extension
                        proc = encode(playback_input(playback, loopback=True),
                                      out, "live.m3u8", 320, 180,
                                      fps=fps, stream_mode="vod")
                        self.assertEqual(proc.wait(timeout=25), 0)
                        manifest = (out / "live.m3u8").read_text()
                        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", manifest)
                        self.assertIn("#EXT-X-ENDLIST", manifest)
                        self.assertIn("segment000000000.ts", manifest)
                        self.assertGreaterEqual(manifest.count("#EXTINF:"), 2)
                        info = json.loads(subprocess.check_output([
                            "ffprobe", "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name,r_frame_rate",
                            "-of", "json", str(out / "segment000000000.ts")
                        ]))["streams"]
                        self.assertEqual(next(x for x in info if x["codec_type"] == "video")["r_frame_rate"], f"{fps}/1")
                        self.assertEqual(next(x for x in info if x["codec_type"] == "audio")["codec_name"], "aac")
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
