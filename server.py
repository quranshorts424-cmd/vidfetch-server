#!/usr/bin/env python3
"""VidFetch server - backend for the VidFetch Blogger downloader page.

Runs on Render (free web service) or anywhere Python runs. The Blogger page
is a static page: it cannot extract videos from YouTube / TikTok /
Instagram / Facebook / X links by itself. This small server does that one
job with yt-dlp (free, open source) + ffmpeg, and the page calls it.

Endpoints:
  GET  /               tiny status page (for humans)
  GET  /api/health     {"ok": true, ...}  (Render health check)
  POST /api/info       {"url": "..."} -> title, duration, quality choices
  POST /api/download   {"url": "...", "format": "..."} -> video file bytes

Env vars:
  PORT                  port to listen on (Render sets this; default 10000)
  VIDFETCH_COOKIES_B64  optional base64 Netscape cookies.txt, used only
                        when a video needs login (private / age-gated).
                        Never commit cookies into the repo.

Only download videos you own or have permission to download.
"""
import base64
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "10000"))
HERE = os.path.dirname(os.path.abspath(__file__))

# The only web page allowed to call this API from a browser. The Blogger
# page lives here; everything else gets no CORS access.
ALLOWED_ORIGIN = "https://vidfetchdownloader.blogspot.com"

# Free-tier guard: very long videos are slow and can fill the small
# ephemeral disk. 2 hours is generous for social videos.
MAX_DURATION_SECONDS = 7200

# ---------------------------------------------------------------- cookies ---

def _install_env_cookies():
    b64 = os.environ.get("VIDFETCH_COOKIES_B64", "").strip()
    if not b64:
        return None
    try:
        path = os.path.join(tempfile.gettempdir(), "vidfetch_cookies.txt")
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(b64))
        return path
    except Exception:
        return None


COOKIES_FILE = _install_env_cookies() or os.path.join(HERE, "cookies.txt")

# ---------------------------------------------------------------- yt-dlp ---

def find_ytdlp():
    override = os.environ.get("YTDLP_PATH", "").strip()
    if override and os.path.isfile(override):
        return override
    for name in ("yt-dlp.exe", "yt-dlp"):
        p = os.path.join(HERE, name)
        if os.path.isfile(p):
            return p
    found = shutil.which("yt-dlp")
    if found:
        return found
    return None


def run_ytdlp(args, timeout=1500):
    exe = find_ytdlp()
    if not exe:
        raise RuntimeError("yt-dlp not found on this server.")
    cmd = [exe, "--no-warnings", "--no-playlist"] + args
    if os.path.isfile(COOKIES_FILE):
        cmd += ["--cookies", COOKIES_FILE]
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, errors="replace")


SAFE_URL = re.compile(r"^https?://", re.I)


def check_url_public(url):
    """Block URLs that directly name a private / internal address (SSRF
    guard). Only literal IP hostnames and known metadata names are
    rejected: no DNS lookup is done, because some networks (proxies,
    sandboxes) answer every name with a local-looking address, which
    would block every real video site."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host:
        raise ValueError("Bad link.")
    if host in ("localhost", "metadata", "metadata.google.internal"):
        raise ValueError("That link is not a public video page.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # ordinary public hostname: yt-dlp fetches it, and a
        # non-video page simply yields no downloadable formats.
    if (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
        raise ValueError("That link is not a public video page.")


# ------------------------------------------------------------- formats ---

HEIGHTS = [2160, 1440, 1080, 720, 480, 360, 240, 144]


def _size(f):
    return f.get("filesize") or f.get("filesize_approx")


def _is_video(f):
    return f.get("vcodec") not in (None, "none")


def _is_audio(f):
    return f.get("acodec") not in (None, "none")


def build_choices(info):
    """Curate one entry per height: combined file if available, else a
    video+audio merge spec. Plus Best-auto and audio-only entries."""
    formats = [f for f in info.get("formats", []) if _is_video(f)]
    choices = []

    for h in HEIGHTS:
        same = [f for f in formats if f.get("height") == h]
        if not same:
            continue
        combined = [f for f in same if _is_audio(f)]
        best = None
        spec = None
        if combined:
            combined.sort(key=lambda f: (f.get("ext") == "mp4", _size(f) or 0))
            best = combined[-1]
            spec = best["format_id"]
        else:
            same.sort(key=lambda f: (_size(f) or 0))
            best = same[-1]
            spec = "bv*[height<=%d]+ba/b[height<=%d]" % (h, h)
        size = _size(best)
        if spec.startswith("bv*"):
            audios = [f for f in info.get("formats", [])
                      if _is_audio(f) and not _is_video(f)]
            if audios:
                audios.sort(key=lambda f: _size(f) or 0)
                size = (size or 0) + (_size(audios[-1]) or 0)
        choices.append({
            "id": spec,
            "label": "%dp %s" % (h, (best.get("ext") or "mp4").upper()),
            "height": h,
            "ext": "mp4",
            "size": size,
            "merge": spec.startswith("bv*"),
        })
    if info.get("formats"):
        choices.insert(0, {
            "id": "bv*[height<=1080]+ba/b[height<=1080]",
            "label": "Best quality (up to 1080p)",
            "height": 1080, "ext": "mp4", "size": None, "merge": True,
        })
    choices.append({
        "id": "ba/b",
        "label": "Audio only",
        "height": 0, "ext": "mp3", "size": None, "merge": False,
        "audio_only": True,
    })
    return choices


def info_for(url):
    check_url_public(url)
    # One retry: Instagram/Facebook/X sometimes return a timeout or a
    # degraded "empty media" response to anonymous requests, then succeed
    # on the next try.
    last_error = None
    r = None
    info = None
    for attempt in (1, 2):
        r = run_ytdlp(["-J", url], timeout=120)
        if r.returncode == 0:
            try:
                info = json.loads(r.stdout)
            except ValueError:
                info = None
            if info and info.get("formats"):
                has_video = any(
                    f.get("vcodec") not in (None, "none")
                    for f in info["formats"])
                if has_video or attempt == 2:
                    break
                last_error = "degraded media response"
            else:
                last_error = "empty media response"
        else:
            tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
            last_error = " ".join(tail)
        if attempt == 1:
            time.sleep(3)
    if r.returncode != 0 or not info:
        raise RuntimeError("Could not read that video. " + str(last_error))
    if not info.get("formats"):
        raise RuntimeError(
            "No downloadable video was found for this link. The post may "
            "be private, removed, or need login.")
    duration = info.get("duration")
    if duration and duration > MAX_DURATION_SECONDS:
        raise RuntimeError(
            "This video is too long for the free server (over 2 hours). "
            "Try a shorter video or a lower quality.")
    thumb = info.get("thumbnail")
    thumbs = info.get("thumbnails") or []
    if thumbs:
        thumb = thumbs[-1].get("url") or thumb
    return {
        "title": info.get("title") or "Video",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": duration,
        "thumbnail": thumb,
        "platform": info.get("extractor_key") or info.get("extractor") or "",
        "url": info.get("webpage_url") or url,
        "choices": build_choices(info),
    }

# -------------------------------------------------------------- server ---

STATUS_HTML = (b"<!doctype html><title>VidFetch server</title>"
               b"<h1>VidFetch server is running.</h1>"
               b"<p>This server only answers the VidFetch downloader page.</p>")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        sys.stderr.write("%s - %s\n" % (self.address_string(),
                                        " ".join(str(x) for x in a)))

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin == ALLOWED_ORIGIN:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(STATUS_HTML)))
            self.end_headers()
            self.wfile.write(STATUS_HTML)
        elif path == "/api/health":
            self._json({"ok": True, "ytdlp": bool(find_ytdlp()),
                        "cookies": os.path.isfile(COOKIES_FILE),
                        "ffmpeg": bool(shutil.which("ffmpeg"))})
        else:
            self.send_error(404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self._read_json()
        url = (data.get("url") or "").strip()
        if path == "/api/info":
            if not SAFE_URL.match(url):
                self._json({"error": "Paste a full video link starting with http:// or https://"}, 400)
                return
            try:
                self._json(info_for(url))
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                self._json({"error": str(e)[:400]}, 400)
            return
        if path == "/api/download":
            if not SAFE_URL.match(url):
                self._json({"error": "Paste a full video link starting with http:// or https://"}, 400)
                return
            spec = data.get("format") or "bv*[height<=1080]+ba/b[height<=1080]"
            if not re.fullmatch(r"[A-Za-z0-9_\.\+\*\[\]<>=/bva-]+", spec):
                self._json({"error": "Bad quality choice."}, 400)
                return
            try:
                check_url_public(url)
                fname, tmpdir = self._download(url, spec)
            except Exception as e:  # noqa: BLE001
                self._json({"error": str(e)[:400]}, 400)
                return
            try:
                # Stream the file in chunks: the free server has only
                # 512 MB of RAM, so never hold a whole video in memory.
                size = os.path.getsize(fname)
                safe = os.path.basename(fname)
                disp = ("attachment; filename*=UTF-8''"
                        + urllib.parse.quote(safe))
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type",
                                 "application/octet-stream")
                self.send_header("Content-Disposition", disp)
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with open(fname, "rb") as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)
            return
        self.send_error(404)

    def _download(self, url, spec):
        tmp = tempfile.mkdtemp(prefix="vidfetch_")
        try:
            out = os.path.join(tmp, "%(title)s.%(ext)s")
            args = ["-f", spec, "-o", out, "--no-part",
                    "--restrict-filenames", url]
            if "+" in spec:
                args += ["--merge-output-format", "mp4"]
            if spec in ("ba/b",):
                args += ["--extract-audio", "--audio-format", "mp3"]
            r = run_ytdlp(args)
            if r.returncode != 0 and spec not in ("b", "ba/b"):
                # Sites like TikTok/Instagram serve one combined file, so a
                # video+audio merge spec is "not available" there. Fall back
                # to the site's own best single file.
                args2 = ["-f", "b", "-o", out, "--no-part",
                         "--restrict-filenames", url]
                r = run_ytdlp(args2)
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
                raise RuntimeError("Download failed. " + " ".join(tail))
            files = [os.path.join(tmp, f) for f in os.listdir(tmp)
                     if os.path.isfile(os.path.join(tmp, f))]
            if not files:
                raise RuntimeError("Download finished but no file was made.")
            final = max(files, key=os.path.getsize)
            return final, tmp
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise


def main():
    if not find_ytdlp():
        print("WARNING: yt-dlp not found. Set YTDLP_PATH or install it.",
              file=sys.stderr)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("VidFetch server listening on %s:%d" % (HOST, PORT))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
