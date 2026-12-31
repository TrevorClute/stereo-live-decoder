import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest

from provider_api import HLS_TYPE, MP4_TYPE, OwnedPlaybackAPI, Selection, validate_origin


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.selection = Selection("tv", 42, 2, 3)
        self.data = {
            "embed_path": "/embed/tv/42/2/3",
            "hls_path": "/media/42/index.m3u8",
            "content_type": HLS_TYPE,
            "transcode_allowed": True,
            "width": 1920, "height": 1080,
        }
        self.status = 200
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.path = self.path
                self.send_response(test.status)
                if test.status == 302:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(test.data).encode())

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.api = OwnedPlaybackAPI(self.origin, allow_loopback=True)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_movie_and_episode_paths(self):
        self.assertEqual(Selection("movie", 7).embed_path, "/embed/movie/7")
        result = self.api.get_playback(self.selection)
        self.assertEqual(self.path, "/api/playback/tv/42/2/3")
        self.assertEqual(result.hls_url, self.origin + "/media/42/index.m3u8")
        self.assertEqual((result.width, result.height), (1920, 1080))

    def test_mp4_vod(self):
        self.data.update(media_path="/media/42/movie.mp4", content_type=MP4_TYPE,
                         stream_mode="vod")
        result = self.api.get_playback(self.selection)
        self.assertEqual(result.media_url, self.origin + "/media/42/movie.mp4")
        self.assertEqual(result.content_type, MP4_TYPE)
        self.assertEqual(result.stream_mode, "vod")
        self.data["stream_mode"] = "live"
        with self.assertRaises(ValueError):
            self.api.get_playback(self.selection)

    def test_hls_vod_and_content_type_validation(self):
        self.data.update(media_path="/media/42/index.m3u8", stream_mode="vod")
        self.assertEqual(self.api.get_playback(self.selection).stream_mode, "vod")
        self.data["media_path"] = "/media/42/movie.mp4"
        with self.assertRaises(ValueError):
            self.api.get_playback(self.selection)

    def test_requires_explicit_permission(self):
        self.data["transcode_allowed"] = False
        with self.assertRaises(ValueError):
            self.api.get_playback(self.selection)

    def test_rejects_nonlocal_paths(self):
        for invalid in ("https://other.example/video.m3u8", "//other.example/media/a.m3u8",
                        "/media/../a.m3u8", "/media/a.m3u8?foo=bar", "/media/a.mp4"):
            with self.subTest(path=invalid):
                self.data["hls_path"] = invalid
                with self.assertRaises(ValueError):
                    self.api.get_playback(self.selection)

    def test_rejects_mismatched_title(self):
        self.data["embed_path"] = "/embed/movie/1"
        with self.assertRaises(ValueError):
            self.api.get_playback(self.selection)

    def test_rejects_redirect(self):
        self.status = 302
        with self.assertRaises(OSError):
            self.api.get_playback(self.selection)

    def test_rejects_unsafe_origins_and_titles(self):
        with self.assertRaises(ValueError):
            validate_origin("http://example.com")
        with self.assertRaises(ValueError):
            validate_origin("https://user:secret@example.com")
        with self.assertRaises(ValueError):
            Selection("tv", 42)
        with self.assertRaises(ValueError):
            Selection("movie", -1)


if __name__ == "__main__":
    unittest.main()
