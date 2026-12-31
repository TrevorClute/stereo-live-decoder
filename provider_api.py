"""Client for a documented, owner-authorized playback API.

The embed URL is for a web UI; FFmpeg only receives the media path returned by
the provider's explicit playback API. No scraping or session capture.
"""

from dataclasses import dataclass
import json
import re
from urllib.parse import urlsplit
from urllib.request import (
    build_opener, ProxyHandler, HTTPRedirectHandler, Request
)

HLS_TYPE = "application/vnd.apple.mpegurl"
MP4_TYPE = "video/mp4"
MEDIA_PATH = re.compile(r"/media/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:m3u8|mp4)")
MAX_RESPONSE = 32768


@dataclass(frozen=True)
class Selection:
    kind: str
    title_id: int
    season: int | None = None
    episode: int | None = None

    def __post_init__(self):
        if type(self.title_id) is not int or not 1 <= self.title_id <= 999999999:
            raise ValueError("title_id must be a positive integer")
        if self.kind == "movie" and self.season is None and self.episode is None:
            return
        if self.kind == "tv" and type(self.season) is int and type(self.episode) is int:
            if 0 <= self.season <= 9999 and 1 <= self.episode <= 9999:
                return
        raise ValueError("Use movie + title ID or tv + title ID/season/episode")

    @property
    def suffix(self):
        if self.kind == "movie":
            return f"movie/{self.title_id}"
        return f"tv/{self.title_id}/{self.season}/{self.episode}"

    @property
    def embed_path(self):
        return "/embed/" + self.suffix

    @property
    def playback_path(self):
        return "/api/playback/" + self.suffix


@dataclass(frozen=True)
class Playback:
    embed_url: str
    media_url: str
    width: int
    height: int
    content_type: str
    stream_mode: str

    @property
    def hls_url(self):
        if self.content_type != HLS_TYPE:
            raise ValueError("Not an HLS source")
        return self.media_url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_origin(origin, *, allow_loopback=False):
    """Accept an operator-configured origin, never a caller-selected URL."""
    u = urlsplit(origin)
    if (
        not u.hostname or u.username or u.password or u.query or u.fragment
        or u.path not in ("", "/") or not u.netloc
    ):
        raise ValueError("Configure only the provider's origin, without a path or credentials")
    if u.scheme != "https" and not (
        allow_loopback and u.scheme == "http" and u.hostname == "127.0.0.1"
    ):
        raise ValueError("External playback providers must use HTTPS")
    # Ensure an invalid explicit port fails at initialization.
    _ = u.port
    return f"{u.scheme}://{u.netloc}"


class OwnedPlaybackAPI:
    """API contract for a provider operated by the person deploying this service."""

    def __init__(self, origin, *, allow_loopback=False):
        self.origin = validate_origin(origin, allow_loopback=allow_loopback)
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def get_playback(self, selection):
        request = Request(
            self.origin + selection.playback_path,
            headers={"Accept": "application/json"},
        )
        with self.opener.open(request, timeout=8) as response:
            if response.headers.get_content_type() != "application/json":
                raise ValueError("Missing documented playback API response")
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("Playback API response exceeds limit")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Playback API must return a JSON object")
        if data.get("embed_path") != selection.embed_path:
            raise ValueError("Playback selection does not match the requested title")
        mime = data.get("content_type")
        if mime not in (HLS_TYPE, MP4_TYPE) or data.get("transcode_allowed") is not True:
            raise ValueError("Provider must explicitly permit HLS or MP4 transcoding")
        path = data.get("media_path", data.get("hls_path", ""))
        extension = ".m3u8" if mime == HLS_TYPE else ".mp4"
        if not isinstance(path, str) or not MEDIA_PATH.fullmatch(path) or not path.endswith(extension):
            raise ValueError("Expected an explicit same-origin media path matching content_type")
        stream_mode = data.get("stream_mode", "live" if mime == HLS_TYPE else "vod")
        if stream_mode not in ("live", "vod") or (mime == MP4_TYPE and stream_mode != "vod"):
            raise ValueError("Expected live or vod mode; MP4 must be vod")
        w, h = data.get("width"), data.get("height")
        if type(w) is not int or type(h) is not int or not (2 <= w <= 7680 and 2 <= h <= 7680):
            raise ValueError("Provider must declare valid source dimensions")
        return Playback(self.origin + selection.embed_path, self.origin + path, w, h, mime, stream_mode)
