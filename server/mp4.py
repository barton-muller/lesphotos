"""
Just enough of the MP4/MOV container format to (1) read a video's date, size
and length without ffmpeg, and (2) serve a video with its index first.

An MP4 is a list of boxes: [4-byte size][4-byte type][body]. The index
("moov") says where every frame is; the frames are in "mdat". Phones often
write moov at the end, which makes a player download the whole file before
it can start. play_layout() describes the same file with moov moved to the
front (and its frame offsets shifted), without changing the file itself.
"""

import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=timezone.utc)
MAX_MOOV = 32 << 20


def boxes(f, start: int, end: int):
    """(type, offset, size) of each box between start and end."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, kind = struct.unpack(">I4s", f.read(8))
        header = 8
        if size == 1:
            size = struct.unpack(">Q", f.read(8))[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise ValueError("bad box")
        yield kind, pos, size, header
        pos += size


def _child(f, start, end, kind):
    for k, pos, size, header in boxes(f, start, end):
        if k == kind:
            return pos + header, pos + size
    return None


def probe(path: Path) -> dict | None:
    """
    {taken_utc, width, height, duration} from moov, or None if this is not an
    MP4/MOV we understand. Width/height are as displayed (rotation applied).
    """
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            moov = _child(f, 0, size, b"moov")
            if not moov:
                return None
            out = {}
            mvhd = _child(f, *moov, b"mvhd")
            if mvhd:
                f.seek(mvhd[0])
                version = f.read(1)[0]
                f.read(3)
                if version == 1:
                    created, _, scale, dur = struct.unpack(">QQIQ", f.read(28))
                else:
                    created, _, scale, dur = struct.unpack(">IIII", f.read(16))
                if created:
                    out["taken_utc"] = _EPOCH_1904 + timedelta(seconds=created)
                if scale:
                    out["duration"] = round(dur / scale, 3)
            for kind, pos, tsize, header in boxes(f, *moov):
                if kind != b"trak":
                    continue
                dims = _video_track_dims(f, pos + header, pos + tsize)
                if dims:
                    out["width"], out["height"] = dims
                    break
            return out
    except (OSError, ValueError, struct.error, IndexError):
        return None


def _video_track_dims(f, start, end):
    mdia = _child(f, start, end, b"mdia")
    if not mdia:
        return None
    hdlr = _child(f, *mdia, b"hdlr")
    if not hdlr:
        return None
    f.seek(hdlr[0] + 8)
    if f.read(4) != b"vide":
        return None
    tkhd = _child(f, start, end, b"tkhd")
    if not tkhd:
        return None
    f.seek(tkhd[0])
    version = f.read(1)[0]
    # Skip to the 3x3 matrix: version 0 has 32-bit times, version 1 64-bit.
    f.seek(tkhd[0] + (40 if version == 0 else 52))
    a, b = struct.unpack(">ii", f.read(8))
    f.seek(tkhd[0] + (76 if version == 0 else 88))
    w, h = struct.unpack(">II", f.read(8))
    w, h = w >> 16, h >> 16
    if a == 0 and b != 0:  # rotated by 90 or 270 degrees
        w, h = h, w
    return (w, h) if w and h else None


def _shift(moov: bytearray, start: int, end: int, lo: int, hi: int, by: int):
    """Adds `by` to every chunk offset in moov that points into [lo, hi)."""
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", moov, pos)
        if size < 8 or pos + size > end:
            raise ValueError("bad box in moov")
        if kind in _CONTAINERS:
            _shift(moov, pos + 8, pos + size, lo, hi, by)
        elif kind in (b"stco", b"co64"):
            fmt, width = (">I", 4) if kind == b"stco" else (">Q", 8)
            count = struct.unpack_from(">I", moov, pos + 12)[0]
            for i in range(count):
                at = pos + 16 + i * width
                offset = struct.unpack_from(fmt, moov, at)[0]
                if lo <= offset < hi:
                    struct.pack_into(fmt, moov, at, offset + by)
        elif kind == b"cmov":
            raise ValueError("compressed moov")
        pos += size


def play_layout(path: Path, moov_cache: Path):
    """
    The parts of a playback-friendly version of this file, as a list of
    (file, offset, length). The shifted moov is written once to moov_cache
    and reused, so serving holds no more than one read buffer in memory.
    Returns None when the file is already playable as it is (or unknown).
    """
    try:
        end = path.stat().st_size
        with open(path, "rb") as f:
            found = {}
            for kind, pos, size, _ in boxes(f, 0, end):
                found.setdefault(kind, (pos, size))
            if b"moov" not in found or b"mdat" not in found:
                return None
            (moov_at, moov_len), (mdat_at, _) = found[b"moov"], found[b"mdat"]
            if moov_at < mdat_at or moov_len > MAX_MOOV:
                return None
            if not (moov_cache.is_file() and moov_cache.stat().st_size == moov_len):
                f.seek(moov_at)
                moov = bytearray(f.read(moov_len))
                header = 16 if struct.unpack_from(">I", moov)[0] == 1 else 8
                _shift(moov, header, moov_len, mdat_at, moov_at, moov_len)
                moov_cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = moov_cache.with_suffix(".tmp")
                tmp.write_bytes(moov)
                tmp.replace(moov_cache)
                del moov
    except (OSError, ValueError, struct.error):
        return None
    after = moov_at + moov_len
    return [
        (path, 0, mdat_at),
        (moov_cache, 0, moov_len),
        (path, mdat_at, moov_at - mdat_at),
        (path, after, end - after),
    ]
