"""
Things a particular NAS has already made for us, so we never decode anything.

Synology's own Photos app (Image Assistant) writes, beside every photo and
video it indexes, a folder @eaDir/<filename>/ holding JPEG thumbnails
(SYNOPHOTO_THUMB_M.jpg ~320px, SYNOPHOTO_THUMB_XL.jpg ~1280px, already
rotated) and, for videos, an H.264 copy (SYNOPHOTO_FILM_H.mp4) that every
browser can play. We copy the two JPEGs into our cache once, and serve the
H.264 copy as a fallback for browsers that cannot play HEVC.

Detection is by looking for the file, never by asking "is this Synology?":
a library copied off a Synology keeps its @eaDir and still benefits.
Porting to another host means editing this file only.
"""

from pathlib import Path

_DSM = "@eaDir"
IGNORED_DIRNAMES = frozenset({_DSM, "#recycle", "#snapshot"})


def _artifact(src: Path, name: str) -> Path | None:
    f = src.parent / _DSM / src.name / name
    try:
        # Empty files are DSM's markers for a failed generation.
        if f.is_file() and f.stat().st_size > 0:
            return f
    except OSError:
        pass
    return None


def existing_thumbs(src: Path) -> tuple[Path, Path] | None:
    """(thumbnail, preview) JPEGs the host already made, or None."""
    small = _artifact(src, "SYNOPHOTO_THUMB_M.jpg") or _artifact(src, "SYNOPHOTO_THUMB_SM.jpg")
    large = _artifact(src, "SYNOPHOTO_THUMB_XL.jpg")
    if small and large:
        return small, large
    if large:
        return large, large
    return None


def existing_compat_video(src: Path) -> Path | None:
    """An H.264 copy of this video (lower resolution) for browsers without HEVC."""
    return _artifact(src, "SYNOPHOTO_FILM_H.mp4")
