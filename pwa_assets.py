"""Package and serve the static Stereo Cinema viewer for the decoder."""

import argparse
import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import zipfile


CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}
REQUIRED = {"index.html", "app.js", "sw.js", "manifest.webmanifest"}


def validate_names(names):
    unique_names = set(names)
    if not REQUIRED <= unique_names or len(unique_names) != len(names):
        raise ValueError("PWA bundle is incomplete or contains duplicate entries")
    for name in names:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.[a-z]+", name) or Path(name).suffix not in CONTENT_TYPES:
            raise ValueError(f"Unsupported PWA asset name: {name}")


def load_assets(encoded):
    if not encoded:
        return {}
    with zipfile.ZipFile(BytesIO(base64.b64decode(encoded, validate=True))) as archive:
        names = archive.namelist()
        validate_names(names)
        return {"/" + name: (archive.read(name), CONTENT_TYPES[Path(name).suffix]) for name in names}


def package_assets(directory, catalog_token=""):
    paths = sorted(directory.iterdir())
    validate_names([path.name for path in paths])
    assets = {path.name: path.read_bytes() for path in paths}

    app, count = re.subn(
        rb"const LIVE_URL='[^'\r\n]+';",
        b"const LIVE_URL=new URL('/live.m3u8',location.origin).href;",
        assets["app.js"],
    )
    if count != 1:
        raise ValueError("Could not configure the viewer for same-origin static hosting")
    assets["app.js"] = app
    if catalog_token:
        catalog = assets["catalog.js"]
        local_url = b"new URL('/api/catalog/'+path,location.origin)"
        accept_header = b"headers:{Accept:'application/json'}"
        if catalog.count(local_url) != 1 or catalog.count(accept_header) != 1:
            raise ValueError("Could not configure the browser catalog to call TMDB directly")
        authorization = json.dumps("Bearer " + catalog_token).encode()
        assets["catalog.js"] = catalog.replace(
            local_url, b"new URL('https://api.themoviedb.org/3/'+path)"
        ).replace(
            accept_header, b"headers:{Accept:'application/json',Authorization:" + authorization + b"}"
        )
    else:
        catalog_constructor = b"const catalog=new MovieCatalog("
        catalog_open = b'id="catalogSection">'
        if app.count(catalog_constructor) != 1 or assets["index.html"].count(catalog_open) != 1:
            raise ValueError("Could not locate the optional metadata catalog")
        assets["app.js"] = app.replace(
            catalog_constructor, b"const catalog=$('catalogSection').hidden?null:new MovieCatalog("
        )
        assets["index.html"] = assets["index.html"].replace(catalog_open, b'id="catalogSection" hidden>')

    revision = hashlib.sha256(b"".join(assets.values())).hexdigest()[:12].encode()
    for name in ("index.html", "sw.js"):
        assets[name] = re.sub(rb"\?v=[0-9]+", b"?v=" + revision, assets[name])
    assets["sw.js"] = re.sub(rb"stereo-cinema-v[0-9]+", b"stereo-cinema-" + revision, assets["sw.js"])
    bundle = BytesIO()
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in assets.items():
            archive.writestr(name, content)
    return base64.b64encode(bundle.getvalue()).decode("ascii")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public_dir", type=Path, help="Path to stereo-cinema-pwa/public")
    args = parser.parse_args()
    try:
        print(package_assets(args.public_dir, os.getenv("TMDB_PUBLIC_READ_TOKEN", "").strip()))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
