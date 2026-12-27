"""Integration test in one Linux process namespace."""
import urllib.request, urllib.error, time, json, subprocess, tempfile, pathlib, sys, socket
with socket.socket() as s:
    s.bind(("127.0.0.1",0));port=s.getsockname()[1]
base=f"http://127.0.0.1:{port}"
def get(path):return urllib.request.urlopen(base+path,timeout=2).read()
with subprocess.Popen([sys.executable,"-u","service.py","--port",str(port)]) as proc:
    try:
        for i in range(60):
            if proc.poll() is not None:raise RuntimeError("Decoder stopped")
            try:
                health=json.loads(get("/health"))
                if health["ready"]:break
            except OSError:pass
            time.sleep(.5)
        else:raise RuntimeError("Service did not become ready")
        assert health["layout"]=="mono"
        print("Health:",health,flush=True)
        first=get("/live.m3u8").decode()
        seg=[l for l in first.splitlines() if l.endswith(".ts")][-1]
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/"sample.ts";p.write_bytes(get("/"+seg))
            out=subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0","-show_entries","stream=codec_name,width,height,r_frame_rate","-of","json",str(p)])
            q=json.loads(out)["streams"][0]
            assert (q["codec_name"],q["width"],q["height"])==("h264",960,540)
            print("Segment:",q,flush=True)
        for i in range(30):
            if get("/live.m3u8").decode()!=first:break
            time.sleep(.5)
        else:raise AssertionError("Playlist did not update")
        print("PASS: live playlist advances and H.264 segment matches monoscopic resolution",flush=True)
    finally:proc.terminate()
