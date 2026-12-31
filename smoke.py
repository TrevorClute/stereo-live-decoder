"""End-to-end test: independent iframe provider -> HLS decoder -> output HLS."""
import json
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
base = f"http://127.0.0.1:{port}"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def get(path):
    return opener.open(base + path, timeout=3).read()

with subprocess.Popen([sys.executable, "-u", "service.py", "--port", str(port)]) as proc:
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
        assert health["input_kind"] == "iframe-declared-hls"
        assert health["source"] == "owned-iframe-demo"
        assert health["provider_running"]
        assert all(health["provider_requests"][k] > 0 for k in (
            "embed_requests", "playlist_requests", "segment_requests"
        )), health
        print("Health:", health, flush=True)
        assert b'<iframe' in get("/demo/")
        assert b'rel="media-source"' in get("/demo/embed")
        source = get("/demo/media/index.m3u8").decode()
        result = get("/live.m3u8").decode()
        assert "#EXTM3U" in source and "#EXTM3U" in result
        buffer_seconds = health["playback_buffer_seconds"]
        assert "#EXT-X-START" not in source
        if buffer_seconds:
            assert f"#EXT-X-START:TIME-OFFSET=-{buffer_seconds},PRECISE=NO" in result
            duration = sum(
                float(line.removeprefix("#EXTINF:").split(",")[0])
                for line in result.splitlines()
                if line.startswith("#EXTINF:")
            )
            assert duration >= buffer_seconds, (duration, buffer_seconds)
        else:
            assert "#EXT-X-START" not in result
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
                assert info["r_frame_rate"] == "24/1"
                print("Input:" if prefix else "Output:", info, flush=True)
        assert (health["width"], health["height"]) == (960, 540)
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
        print("PASS: server read owned iframe metadata, received HLS segments, and transcoded advancing monoscopic output", flush=True)
    finally:
        proc.terminate()
        proc.wait(timeout=15)
