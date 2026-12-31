import json
import pathlib
import subprocess
import tempfile
import unittest
from urllib.request import build_opener, ProxyHandler

from browser_capture import OwnedIframeFixture, start_frame_encoder, WIDTH, HEIGHT, CAPTURE_FPS, PLAYER_JS


class CaptureFixtureTests(unittest.TestCase):
    def test_owned_iframe_and_fmp4_source(self):
        with tempfile.TemporaryDirectory() as d:
            fixture = OwnedIframeFixture(d)
            opener = build_opener(ProxyHandler({}))
            try:
                with opener.open(fixture.origin + "/host") as r:
                    self.assertIn(b'<iframe', r.read())
                with opener.open(fixture.origin + "/embed/movie/1") as r:
                    page = r.read()
                    self.assertNotIn(b'media-source', page)
                    self.assertNotIn(b'.m3u8', page)
                    self.assertIn(b'/player.js', page)
                with opener.open(fixture.origin + "/media/index.m3u8") as r:
                    manifest = r.read()
                    self.assertIn(b'#EXT-X-MAP', manifest)
                    self.assertIn(b'part000.m4s', manifest)
                source = fixture.folder / "index.m3u8"
                probe = subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height",
                    "-of", "json", str(source)
                ])
                info = json.loads(probe)["streams"][0]
                self.assertEqual((info["codec_name"], info["width"], info["height"]),
                                 ("h264", WIDTH, HEIGHT))
                with tempfile.NamedTemporaryFile(suffix=".js") as script:
                    script.write(PLAYER_JS)
                    script.flush()
                    subprocess.run(["node", "--check", script.name], check=True)
            finally:
                fixture.close()

    def test_ffmpeg_frame_ingress(self):
        with tempfile.TemporaryDirectory() as d:
            # Deterministic simulated capture feed; not a Chromium runtime test.
            output = pathlib.Path(d) / "hls"
            samples = subprocess.check_output([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                "-i", f"testsrc2=size={WIDTH}x{HEIGHT}:rate={CAPTURE_FPS}",
                "-t", "4", "-c:v", "mjpeg", "-threads", "1",
                "-q:v", "5", "-f", "image2pipe", "pipe:1"
            ])
            proc = start_frame_encoder(output)
            proc.communicate(samples, timeout=30)
            self.assertEqual(proc.returncode, 0)
            self.assertTrue((output / "live.m3u8").is_file())
            self.assertGreaterEqual(len(list(output.glob("segment*.ts"))), 2)
            info = json.loads(subprocess.check_output([
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,width,height,r_frame_rate",
                "-of", "json", str(next(output.glob("segment*.ts")))
            ]))["streams"][0]
            self.assertEqual((info["codec_name"], info["width"], info["height"]),
                             ("h264", WIDTH, HEIGHT))
            self.assertEqual(info["r_frame_rate"], f"{CAPTURE_FPS}/1")


if __name__ == "__main__":
    unittest.main()
