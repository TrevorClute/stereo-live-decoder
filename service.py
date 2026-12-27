#!/usr/bin/env python3
"""One continuous, owner-controlled FFmpeg pipeline. No URL ingestion/proxy."""
import argparse, json, os, pathlib, re, signal, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from optics import maps

def positive(v):
    n=int(v)
    if n<=0 or n%2:raise argparse.ArgumentTypeError("must be a positive even integer")
    return n

def start(args, workspace):
    if args.input:
        root=pathlib.Path(args.media_root).resolve()
        src=(root/args.input).resolve()
        if not src.is_relative_to(root) or not src.is_file() or src.suffix.lower() not in {".mp4",".mov",".mkv",".webm",".avi",".m4v"}:
            raise ValueError("Input must be a video file inside the local media folder")
        input_args=["-re","-stream_loop","-1","-protocol_whitelist","file,pipe","-i",str(src)]
        probe=json.loads(subprocess.check_output(["ffprobe","-v","error","-protocol_whitelist","file,pipe","-select_streams","v:0","-show_entries","stream=width,height,sample_aspect_ratio","-of","json",str(src)]))["streams"][0]
        sw,sh=probe["width"],probe["height"]
        ratio=probe.get("sample_aspect_ratio","1:1")
        if ratio not in ("N/A","0:1"):
            a,b=map(int,ratio.split(":")); sw=sw*a/b if b else sw
        scale=min(1,1280/max(sw,sh))
        sw,sh=max(2,round(sw*scale/2)*2),max(2,round(sh*scale/2)*2)
    else:
        sw,sh=960,540
        input_args=["-re","-f","lavfi","-i","testsrc2=size=960x540:rate=24"]
    x,y=maps(workspace,sw,sh,w=args.width,h=args.height)
    filtergraph=f"[0:v]scale={sw}:{sh},setsar=1,fps=24,format=rgb24[src];[1:v]format=gray16le[x];[2:v]format=gray16le[y];[src][x][y]remap=fill=black,format=yuv420p[vr]"
    hls=workspace/"hls"; hls.mkdir()
    cmd=["ffmpeg","-nostdin","-hide_banner","-loglevel","warning",*input_args,"-i",str(x),"-i",str(y),"-filter_complex_threads","1","-filter_complex",filtergraph,"-map","[vr]","-map","0:a:0?","-c:v","libx264","-threads","4","-preset","ultrafast","-tune","zerolatency","-crf","22","-g","48","-keyint_min","48","-sc_threshold","0","-c:a","aac","-b:a","128k","-f","hls","-hls_time","2","-hls_list_size","6","-hls_delete_threshold","2","-hls_flags","delete_segments+independent_segments+temp_file","-hls_segment_filename",str(hls/"segment%09d.ts"),str(hls/"live.m3u8")]
    return subprocess.Popen(cmd),hls

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--input",default=os.getenv("LOCAL_VIDEO",""))
    p.add_argument("--media-root",default=os.getenv("MEDIA_ROOT","media"))
    p.add_argument("--host",default=os.getenv("HOST","127.0.0.1"))
    p.add_argument("--port",type=int,default=int(os.getenv("PORT","8090")))
    p.add_argument("--width",type=positive,default=1748)
    p.add_argument("--height",type=positive,default=804)
    p.add_argument("--origin",default=os.getenv("PWA_ORIGIN",""))
    args=p.parse_args()
    with tempfile.TemporaryDirectory(prefix="stereo-live-") as tmp:
        proc,hls=start(args,pathlib.Path(tmp))
        class Handler(BaseHTTPRequestHandler):
            def respond(self,status,body,mime):
                self.send_response(status)
                self.send_header("Content-Type",mime)
                self.send_header("Content-Length",str(len(body)))
                self.send_header("Cache-Control","no-store")
                self.send_header("X-Content-Type-Options","nosniff")
                if args.origin and self.headers.get("Origin")==args.origin:
                    self.send_header("Access-Control-Allow-Origin",args.origin)
                    self.send_header("Vary","Origin")
                self.end_headers()
                if self.command!="HEAD":
                    try:self.wfile.write(body)
                    except (BrokenPipeError,ConnectionResetError):pass
            def do_HEAD(self):self.do_GET()
            def do_GET(self):
                path=urlsplit(self.path).path
                if path=="/health":
                    ready=(hls/"live.m3u8").is_file() and proc.poll() is None
                    return self.respond(200 if ready else 503,json.dumps({"ready":ready,"ffmpeg_running":proc.poll() is None,"width":args.width,"height":args.height,"source":"local" if args.input else "test-pattern","stream":"/live.m3u8"}).encode(),"application/json")
                if path=="/":
                    return self.respond(200,b'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Stereo Live Decoder</title><style>body{font:16px system-ui;background:#10141e;color:white;max-width:1000px;margin:40px auto;padding:20px}video{width:100%;background:#000}a{color:#a5daff}</style><h1>Stereo Live Decoder</h1><video controls playsinline autoplay muted src="/live.m3u8"></video><p>Native HLS playback (Safari). <a href="/live.m3u8">HLS playlist</a> &middot; <a href="/health">Health</a></p></html>',"text/html; charset=utf-8")
                if path=="/live.m3u8":mime="application/vnd.apple.mpegurl"
                elif re.fullmatch(r"/segment[0-9]{9,}\.ts",path):mime="video/mp2t"
                else:return self.respond(404,b"Not found","text/plain")
                try:body=(hls/path[1:]).read_bytes()
                except FileNotFoundError:return self.respond(404,b"Not ready or segment expired","text/plain")
                return self.respond(200,body,mime)
        try:
            server=ThreadingHTTPServer((args.host,args.port),Handler)
            def stop(signum,frame):threading.Thread(target=server.shutdown,daemon=True).start()
            signal.signal(signal.SIGTERM,stop)
            signal.signal(signal.SIGINT,stop)
            def monitor():
                proc.wait()
                server.shutdown()
            threading.Thread(target=monitor,daemon=True).start()
            print(f"HTTP service on {args.host}:{args.port}; FFmpeg PID {proc.pid}",flush=True)
            server.serve_forever()
            server.server_close()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()

if __name__=="__main__":main()
