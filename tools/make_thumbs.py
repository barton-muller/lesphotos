#!/usr/bin/env python3
"""
Make the thumbnails the server could not get for free, on a computer that
can decode (a Mac), and send them to the server.

The server never decodes images (it runs on a small NAS). Photos uploaded by
the phone app come with thumbnails; photos the NAS made thumbnails for get
those. Anything else is listed by GET /api/pending. This tool works through
that list: download the original, decode it here, PUT thumb and preview.

    uv run --group dev python tools/make_thumbs.py http://raye:8001 alice
    (asks for the password; or set LESPHOTOS_PASSWORD)

Needs Pillow and pillow-heif (both server dependencies), and ffmpeg for videos.
"""

import getpass
import io
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

THUMB, PREVIEW = 400, 1400  # 1400, not 1600: see CLAUDE.md on Image.draft


def _request(url, token, method="GET", data=None):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return r.read()


def _encode(im, box) -> bytes:
    im = im.copy()
    im.thumbnail((box, box), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=80, method=4)
    return buf.getvalue()


def _decode(path: Path, is_video: bool):
    if is_video:
        frame = path.with_suffix(".jpg")
        for seek in ("00:00:01", "00:00:00"):
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", seek, "-i", str(path),
                                "-frames:v", "1", "-f", "mjpeg", str(frame)], capture_output=True)
            if r.returncode == 0 and frame.is_file() and frame.stat().st_size:
                return Image.open(frame).convert("RGB")
        raise RuntimeError("ffmpeg could not read a frame")
    im = Image.open(path)
    im.draft("RGB", (PREVIEW, PREVIEW))
    im = ImageOps.exif_transpose(im)
    return im.convert("RGB")


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    import pillow_heif
    pillow_heif.register_heif_opener()
    base, user = sys.argv[1].rstrip("/") + "/api", sys.argv[2]
    password = os.environ.get("LESPHOTOS_PASSWORD") or getpass.getpass(f"password for {user}: ")
    req = urllib.request.Request(f"{base}/login", method="POST",
                                 data=json.dumps({"username": user, "password": password}).encode(),
                                 headers={"Content-Type": "application/json"})
    token = json.loads(urllib.request.urlopen(req).read())["token"]
    done = failed = 0
    skip = set()
    with tempfile.TemporaryDirectory() as tmp:
        while True:
            todo = [p for p in json.loads(_request(f"{base}/pending?limit=100", token))["pending"]
                    if p["id"] not in skip]
            if not todo:
                break
            for p in todo:
                src = Path(tmp) / f"src{Path(p['name']).suffix.lower()}"
                try:
                    src.write_bytes(_request(f"{base}/photos/{p['id']}/original", token))
                    im = _decode(src, bool(p["video"]))
                    _request(f"{base}/photos/{p['id']}/preview", token, "PUT", _encode(im, PREVIEW))
                    _request(f"{base}/photos/{p['id']}/thumb", token, "PUT", _encode(im, THUMB))
                    done += 1
                except Exception as e:
                    print(f"  {p['name']}: {e}", file=sys.stderr)
                    skip.add(p["id"])
                    failed += 1
            print(f"{done} made, {failed} failed", file=sys.stderr)


if __name__ == "__main__":
    main()
