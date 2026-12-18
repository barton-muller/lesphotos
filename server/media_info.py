"""
Facts about a file read from its header only: never decodes pixels.

A photo's header is a few KB (Pillow's Image.open reads only that, also for
HEIC once pillow-heif is registered). A video's facts come from its MP4
index (mp4.py); other video containers fall back to `ffmpeg -i`, which
prints stream info without decoding when given no output.
"""

import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import motion

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".3gp", ".mkv", ".wmv", ".mpg", ".mpeg"}

# Video containers store UTC; photos store local wall time with no zone. Videos
# are converted to this zone so both sort the same way.
LOCAL_TZ = ZoneInfo(os.environ.get("LESPHOTOS_TZ", "Europe/Amsterdam"))

_heif_ready = False


def _open_image(path: Path):
    global _heif_ready
    from PIL import Image
    if not _heif_ready and path.suffix.lower() in (".heic", ".heif"):
        import pillow_heif
        pillow_heif.register_heif_opener()
        _heif_ready = True
    return Image.open(path)


def is_media(path: Path) -> bool:
    ext = path.suffix.lower()
    return ext in PHOTO_EXTS or ext in VIDEO_EXTS


def is_video(path: Path) -> bool:
    return path.suffix.lower() in VIDEO_EXTS


def _exif_date(exif) -> str | None:
    """DateTimeOriginal, else DateTimeDigitized. Not DateTime (306): that is
    when the file was last edited, e.g. an export date."""
    try:
        sub = exif.get_ifd(0x8769)
    except Exception:
        return None
    for tag in (36867, 36868):
        raw = sub.get(tag)
        if raw and len(str(raw)) >= 19 and not str(raw).startswith("0000"):
            s = str(raw)
            return f"{s[0:4]}-{s[5:7]}-{s[8:10]}T{s[11:19]}"
    return None


def _mtime_local(path: Path) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(path.stat().st_mtime))


def probe(path: Path) -> dict:
    """
    {taken_at, width, height, is_video, duration, motion_kind, motion_offset}.
    Never raises for an unreadable header: the date falls back to the file's
    modification time, which upload sets to the phone's own date.
    """
    out = {"taken_at": None, "width": None, "height": None, "is_video": 0,
           "duration": None, "motion_kind": None, "motion_offset": None}
    if is_video(path):
        out["is_video"] = 1
        info = _probe_video(path)
        if info.get("taken_utc"):
            out["taken_at"] = info["taken_utc"].astimezone(LOCAL_TZ).strftime("%Y-%m-%dT%H:%M:%S")
        out["width"], out["height"] = info.get("width"), info.get("height")
        out["duration"] = info.get("duration")
    else:
        try:
            with _open_image(path) as im:
                w, h = im.size
                exif = im.getexif()
                out["taken_at"] = _exif_date(exif)
                if exif.get(0x0112) in (5, 6, 7, 8):  # stored sideways
                    w, h = h, w
                out["width"], out["height"] = w, h
        except Exception:
            pass
        offset = motion.google_motion_offset(path)
        if offset is not None:
            out["motion_kind"], out["motion_offset"] = "google", offset
    out["taken_at"] = out["taken_at"] or _mtime_local(path)
    return out


def _probe_video(path: Path) -> dict:
    import mp4
    info = mp4.probe(path)
    if info is not None:
        return info
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return {}
    err, out = r.stderr, {}
    if m := re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", err):
        out["width"], out["height"] = int(m.group(1)), int(m.group(2))
    if m := re.search(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", err):
        out["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    if m := re.search(r"creation_time\s*:\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", err):
        out["taken_utc"] = datetime.fromisoformat(m.group(1) + "+00:00")
    return out


def details(path: Path) -> dict:
    """Camera and place, for the info panel. Header only."""
    out = {"maker": None, "camera": None, "lens": None, "iso": None, "exposure": None,
           "aperture": None, "focalLength": None, "coordinates": None}
    if is_video(path):
        return out
    try:
        with _open_image(path) as im:
            exif = im.getexif()
            out["maker"], out["camera"] = exif.get(0x010F), exif.get(0x0110)
            sub = exif.get_ifd(0x8769)
            out["lens"], out["iso"] = sub.get(0xA434), sub.get(0x8827)
            for key, tag in (("exposure", 0x829A), ("aperture", 0x829D), ("focalLength", 0x920A)):
                v = sub.get(tag)
                out[key] = float(v) if v is not None else None
            gps = exif.get_ifd(0x8825)
            lat, lon = _gps(gps.get(2), gps.get(1)), _gps(gps.get(4), gps.get(3))
            if lat is not None and lon is not None:
                out["coordinates"] = {"latitude": lat, "longitude": lon}
    except Exception:
        pass
    for k, v in out.items():
        if isinstance(v, bytes):
            out[k] = v.decode(errors="replace").strip("\x00 ")
        elif k in ("maker", "camera", "lens") and v is not None:
            out[k] = str(v).strip("\x00 ")
    if isinstance(out["iso"], tuple):
        out["iso"] = out["iso"][0]
    return out


def _gps(dms, ref):
    try:
        d, m, s = (float(x) for x in dms)
        value = d + m / 60 + s / 3600
        return -value if ref in ("S", "W", b"S", b"W") else value
    except (TypeError, ValueError):
        return None
