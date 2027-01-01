import json
import subprocess
import tempfile
import unittest
from urllib.request import build_opener, ProxyHandler

from browser_capture import OwnedIframeFixture, WIDTH, HEIGHT, PLAYER_JS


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
                    "ffprobe", "-v", "error",
                    "-show_entries", "stream=codec_type,codec_name,width,height",
                    "-of", "json", str(source)
                ])
                streams = {info["codec_type"]: info for info in json.loads(probe)["streams"]}
                info = streams["video"]
                self.assertEqual((info["codec_name"], info["width"], info["height"]),
                                 ("h264", WIDTH, HEIGHT))
                self.assertEqual(streams["audio"]["codec_name"], "aac")
                with tempfile.NamedTemporaryFile(suffix=".js") as script:
                    script.write(PLAYER_JS)
                    script.flush()
                    subprocess.run(["node", "--check", script.name], check=True)
            finally:
                fixture.close()

if __name__ == "__main__":
    unittest.main()
