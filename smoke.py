"""End-to-end test: independent iframe provider -> HLS decoder -> output HLS."""
import argparse
import json
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from provider_api import Selection

parser = argparse.ArgumentParser()
parser.add_argument("--width", type=int, default=960)
parser.add_argument("--height", type=int, default=540)
parser.add_argument("--fps", type=int, choices=(24, 30, 60), default=30)
parser.add_argument("--kind", choices=("movie", "tv"), default="movie")
parser.add_argument("--title-id", type=int, default=1)
parser.add_argument("--season", type=int)
parser.add_argument("--episode", type=int)
args = parser.parse_args()
selection = Selection(args.kind, args.title_id, args.season, args.episode)
title_args = ["--kind", args.kind, "--title-id", str(args.title_id)]
if args.kind == "tv":
    title_args += ["--season", str(args.season), "--episode", str(args.episode)]
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
base = f"http://127.0.0.1:{port}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def get(path):
    return opener.open(base + path, timeout=3).read()

with subprocess.Popen([sys.executable, "-u", "service.py", "--port", str(port),
                       "--width", str(args.width), "--height", str(args.height), "--fps", str(args.fps), *title_args]) as proc:
    try:
        for _ in range(90):
            if proc.poll() is not None:
                raise RuntimeError("Decoder stopped")
            try:
                health = json.loads(get("/health"))
                if health["ready"]:
                    break
            except OSError:
                pass
            time.sleep(.5)
        else:
            raise RuntimeError("Service did not become ready")
        assert health["layout"] == "mono"
        assert health["fps"] == args.fps
        assert health["audio"] == "aac-if-present"
        assert health["input_kind"] == "provider-api-hls"
        assert health["source"] == "owned-iframe-demo"
        assert health["provider_running"]
        assert health["title"] == selection.suffix
        assert all(health["provider_requests"][k] > 0 for k in (
            "api_requests", "playlist_requests", "segment_requests"
        )), health
        print("Health:", health, flush=True)
        assert b'<iframe' in get("/demo/")
        assert b'rel="media-source"' in get("/demo" + selection.embed_path)
        source = get("/demo/media/index.m3u8").decode()
        result = get("/live.m3u8").decode()
        assert "#EXTM3U" in source and "#EXTM3U" in result
        with tempfile.TemporaryDirectory() as d:
            for prefix, playlist, dims in [
                ("/demo/media", source, (960, 540)),
                ("", result, (health["width"], health["height"]))
            ]:
                seg = [line for line in playlist.splitlines() if line.endswith(".ts")][-1]
                p = pathlib.Path(d) / ("input.ts" if prefix else "output.ts")
                p.write_bytes(get(prefix + "/" + seg))
                info = json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height,r_frame_rate",
                    "-of", "json", str(p)
                ]))["streams"][0]
                assert (info["codec_name"], info["width"], info["height"]) == ("h264", *dims)
                assert info["r_frame_rate"] == f"{args.fps}/1"
                audio = json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", "a:0",
                    "-show_entries", "stream=codec_name,sample_rate", "-of", "json", str(p)
                ]))["streams"][0]
                assert audio["codec_name"] == "aac"
                print("Audio:", audio, flush=True)
                print("Input:" if prefix else "Output:", info, flush=True)
        factor = min(1, args.width / 960, args.height / 540)
        assert (health["width"], health["height"]) == (
            max(2, int(960 * factor / 2) * 2), max(2, int(540 * factor / 2) * 2)
        )
        for _ in range(40):
            if get("/live.m3u8").decode() != result and get("/demo/media/index.m3u8").decode() != source:
                break
            time.sleep(.5)
        else:
            raise AssertionError("Both playlists must advance")
        later = json.loads(get("/health"))
        assert later["provider_requests"]["segment_requests"] > health["provider_requests"]["segment_requests"]
        try:
            get("/demo/media/not-a-segment")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("Unrecognized media path should be rejected")
        print("PASS: server read owned playback API, received HLS segments, and transcoded advancing monoscopic output", flush=True)
    finally:
        proc.terminate()
        proc.wait(timeout=15)
