"""
End-to-end checks of the v2 server through its HTTP API, on small generated
libraries. Every photo is a distinct image (identical bytes would collapse
into one row, which is correct behaviour but makes counts misleading).
"""

import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image
from starlette.testclient import TestClient

import auth
import config
import store


def jpeg(seed: int, date: str | None = None, size=(64, 48)) -> bytes:
    """A distinct small JPEG, with an EXIF capture date if given ("2024:06:12 10:00:00")."""
    im = Image.new("RGB", size, ((seed * 37) % 256, (seed * 91) % 256, (seed * 13) % 256))
    im.putpixel((seed % size[0], 0), (255, 255, 255))
    buf = io.BytesIO()
    exif = Image.Exif()
    if date:
        exif.get_ifd(0x8769)[36867] = date
    im.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def webp(seed: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (seed % 256, 0, 0)).save(buf, "WEBP")
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path):
    """Two users with their own libraries, a client logged in as each."""
    config.DATA_DIR = tmp_path / "data"
    config.AUTH_DB_PATH = config.DATA_DIR / "auth.sqlite3"
    roots = {}
    conn = auth.connect()
    for name in ("alice", "bob"):
        root = tmp_path / name
        (root / "2024" / "2024-06-12-leeds").mkdir(parents=True)
        (root / "2024" / "2024-07").mkdir(parents=True)
        auth.create_user(conn, name, "pw-" + name, root)
        roots[name] = root
    conn.close()
    a = roots["alice"]
    for i in range(3):
        (a / "2024" / "2024-06-12-leeds" / f"IMG_{i}.jpg").write_bytes(jpeg(i, "2024:06:12 10:00:0%d" % i))
    for i in range(3, 5):
        (a / "2024" / "2024-07" / f"IMG_{i}.jpg").write_bytes(jpeg(i, "2024:07:0%d 09:00:00" % i))
    # One photo the NAS already made thumbnails for.
    ea = a / "2024" / "2024-07" / "@eaDir" / "IMG_3.jpg"
    ea.mkdir(parents=True)
    (ea / "SYNOPHOTO_THUMB_M.jpg").write_bytes(jpeg(100))
    (ea / "SYNOPHOTO_THUMB_XL.jpg").write_bytes(jpeg(101))
    (roots["bob"] / "2024" / "2024-07" / "B.jpg").write_bytes(jpeg(50, "2024:07:01 09:00:00"))

    import app as app_module
    import ingest
    for root in roots.values():
        ingest.scan(config.Library(root))
    clients = {}
    for name in roots:
        c = TestClient(app_module.app)
        r = c.post("/api/login", json={"username": name, "password": "pw-" + name})
        assert r.status_code == 200
        clients[name] = c
    return roots, clients


def feed(c, since=0, limit=1000):
    rows, epoch = {}, None
    while True:
        r = c.get(f"/api/changes?since={since}&limit={limit}").json()
        epoch = r["epoch"]
        for row in r["rows"]:
            rows[row["id"]] = row
        since = r["next"]
        if not r["more"]:
            return rows, since, epoch


def live(rows):
    return {k: v for k, v in rows.items() if not v.get("gone")}


def by_name(rows):
    return {Path(v["path"]).name: v for v in live(rows).values()}


def test_scan_and_feed(env):
    roots, c = env
    rows, seq, _ = feed(c["alice"])
    named = by_name(rows)
    assert set(named) == {f"IMG_{i}.jpg" for i in range(5)}
    assert named["IMG_3.jpg"]["thumb"] == 1 and named["IMG_0.jpg"]["thumb"] == 0
    assert named["IMG_0.jpg"]["label"] == "leeds" and named["IMG_0.jpg"]["mdate"] == "2024-06-12"
    assert named["IMG_4.jpg"]["mdate"] == "2024-07-31"  # month folder: end of month
    assert named["IMG_1.jpg"]["taken"] == "2024-06-12T10:00:01"
    # Every row has its own seq, and paging one at a time loses nothing.
    seqs = [r["seq"] for r in rows.values()]
    assert len(seqs) == len(set(seqs))
    small, _, _ = feed(c["alice"], limit=1)
    assert small.keys() == rows.keys()
    head = c["alice"].get("/api/changes/head").json()
    assert head["seq"] == seq and head["count"] == 5


def test_other_users_photos_are_unreachable(env):
    roots, c = env
    alice_id = next(iter(live(feed(c["alice"])[0])))
    for kind in ("original", "info", "thumb"):
        assert c["bob"].get(f"/api/photos/{alice_id}/{kind}").status_code == 404
    assert c["bob"].post("/api/photos/favorite", json={"ids": [alice_id], "value": True}).status_code == 409


def test_bearer_token_and_logout_everywhere(env):
    roots, c = env
    import app as app_module
    fresh = TestClient(app_module.app)
    token = fresh.post("/api/login", json={"username": "alice", "password": "pw-alice"}).json()["token"]
    bare = TestClient(app_module.app)
    assert bare.get("/api/changes/head").status_code == 401
    assert bare.get("/api/changes/head", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    conn = auth.connect()
    auth.revoke_tokens(conn, "alice")
    conn.close()
    assert bare.get("/api/changes/head", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_upload_with_phone_made_thumbnails(env):
    roots, c = env
    data = jpeg(200, "2023:03:04 05:06:07")
    sha = hashlib.sha256(data).hexdigest()
    assert c["alice"].post("/api/upload/check", json={"hashes": [sha]}).json()["have"] == {}
    assert c["alice"].put(f"/api/upload/{sha}/thumb", content=webp(1)).status_code == 200
    assert c["alice"].put(f"/api/upload/{sha}/preview", content=webp(2)).status_code == 200
    r = c["alice"].put(f"/api/upload/{sha}?name=PXL_1.jpg&device=phone1&local=42", content=data)
    assert r.status_code == 200, r.text
    up = r.json()
    assert up["path"] == "2023/2023-03/PXL_1.jpg" and not up["duplicate"]
    assert (roots["alice"] / up["path"]).read_bytes() == data
    rows = live(feed(c["alice"])[0])
    assert rows[up["id"]]["thumb"] == 1
    assert c["alice"].get(f"/api/photos/{up['id']}/thumb").content == webp(1)
    # Same bytes again (another phone): nothing new is stored.
    again = c["alice"].put(f"/api/upload/{sha}?name=other.jpg&device=phone2&local=7", content=data).json()
    assert again == {"id": up["id"], "path": up["path"], "duplicate": True}
    check = c["alice"].post("/api/upload/check", json={"hashes": [sha], "device": "phone2", "local": ["7"]}).json()
    assert check["have"] == {sha: up["id"]} and check["uploaded"] == {"7": up["id"]}
    # Wrong hash: refused, nothing left behind.
    bad = c["alice"].put(f"/api/upload/{'0' * 64}?name=x.jpg", content=data)
    assert bad.status_code == 422
    assert not list((roots["alice"] / ".lesphotos" / "incoming").glob("*.upload*"))
    # A name that is not a photo, or tries to escape: refused.
    assert c["alice"].put(f"/api/upload/{sha}?name=../../x.sh", content=data).status_code == 400


def test_upload_check_by_name_and_time(env):
    """A phone original whose bytes differ from the library's copy (Takeout)."""
    roots, c = env
    named = by_name(feed(c["alice"])[0])
    want = named["IMG_1.jpg"]["id"]  # taken 2024-06-12 10:00:01
    def check(name, taken, local="9"):
        r = c["alice"].post("/api/upload/check", json={
            "device": "phone3", "named": [{"local": local, "name": name, "taken": taken}]})
        assert r.status_code == 200, r.text
        return r.json()["named"]
    assert check("IMG_1.jpg", "2024-06-12T11:00:01") == {"9": want}          # another zone
    assert check("img_1.JPG", "2024-06-12T10:00:01", "10") == {"10": want}   # case
    assert check("IMG_1.jpg", "2024-06-20T10:00:01", "11") == {}             # a different day
    assert check("IMG_10.jpg", "2024-06-12T10:00:01", "12") == {}            # a different name
    assert check("IMG_1.jpg", "not a date", "13") == {}
    # Remembered for this phone: next time the cheap check answers.
    again = c["alice"].post("/api/upload/check", json={"device": "phone3", "local": ["9"]}).json()
    assert again["uploaded"] == {"9": want}


def test_moments_moves_and_trash(env):
    roots, c = env
    named = by_name(feed(c["alice"])[0])
    ids = [named["IMG_0.jpg"]["id"], named["IMG_4.jpg"]["id"]]
    r = c["alice"].post("/api/moments", json={"ids": ids, "date": "2024-06-20", "label": "fort william"})
    assert r.json()["folder"] == "2024/2024-06-20-fort-william"
    named = by_name(feed(c["alice"])[0])
    assert named["IMG_0.jpg"]["path"] == "2024/2024-06-20-fort-william/IMG_0.jpg"
    assert named["IMG_0.jpg"]["id"] == ids[0]  # ids survive moves
    assert (roots["alice"] / "2024/2024-06-20-fort-william/IMG_4.jpg").is_file()

    r = c["alice"].post("/api/moments/rename", json={"folder": "2024/2024-06-20-fort-william",
                                                    "label": "scotland", "date": "2025-01-02"})
    assert r.json()["folder"] == "2025/2025-01-02-scotland"
    named = by_name(feed(c["alice"])[0])
    assert named["IMG_4.jpg"]["path"] == "2025/2025-01-02-scotland/IMG_4.jpg"
    assert named["IMG_4.jpg"]["label"] == "scotland"

    r = c["alice"].post("/api/moments/merge", json={"folders": ["2024/2024-06-12-leeds", "2025/2025-01-02-scotland"],
                                                   "label": "trip"})
    assert r.json()["folder"] == "2024/2024-06-12-trip"
    assert not (roots["alice"] / "2025").exists()  # emptied folders go

    _, seq, _ = feed(c["alice"])
    c["alice"].post("/api/photos/favorite", json={"ids": [ids[0]], "value": True})
    c["alice"].post("/api/photos/trash", json={"ids": [ids[1]]})
    delta, _, _ = feed(c["alice"], since=seq)
    assert delta[ids[0]]["fav"] == 1
    assert delta[ids[1]] == {"id": ids[1], "seq": delta[ids[1]]["seq"], "gone": 1}
    assert ids[1] not in live(feed(c["alice"])[0])


def test_moves_never_overwrite_and_stay_inside(env):
    roots, c = env
    a = roots["alice"]
    (a / "2024" / "2024-07" / "IMG_0.jpg").write_bytes(jpeg(300))  # same name, other photo
    import ingest
    ingest.scan(config.Library(a))
    named_dup = [v for v in live(feed(c["alice"])[0]).values() if v["path"].endswith("IMG_0.jpg")]
    assert len(named_dup) == 2
    c["alice"].post("/api/photos/move", json={"ids": [v["id"] for v in named_dup], "folder": "2024/2024-07"})
    names = sorted(p.name for p in (a / "2024" / "2024-07").glob("IMG_0*"))
    assert names == ["IMG_0-1.jpg", "IMG_0.jpg"]
    some = named_dup[0]["id"]
    for bad in ("../escape", "/etc", ".lesphotos/x", "trash/2024", "2024/../../x", "@eaDir/x"):
        r = c["alice"].post("/api/photos/move", json={"ids": [some], "folder": bad})
        assert r.status_code == 409, bad


def test_changes_outside_the_app(env):
    roots, c = env
    a = roots["alice"]
    named = by_name(feed(c["alice"])[0])
    import ingest
    lib = config.Library(a)
    # Moved in Finder: same id, new path. Deleted: a tombstone.
    shutil.move(a / "2024/2024-06-12-leeds/IMG_1.jpg", a / "2024/2024-07/IMG_1.jpg")
    (a / "2024/2024-06-12-leeds/IMG_2.jpg").unlink()
    _, seq, _ = feed(c["alice"])
    ingest.scan(lib)
    delta, _, _ = feed(c["alice"], since=seq)
    assert delta[named["IMG_1.jpg"]["id"]]["path"] == "2024/2024-07/IMG_1.jpg"
    assert delta[named["IMG_2.jpg"]["id"]].get("gone") == 1
    # A byte-identical copy is listed as a duplicate, not a second photo.
    shutil.copy(a / "2024/2024-07/IMG_1.jpg", a / "2024/2024-07/copy.jpg")
    ingest.scan(lib)
    assert len(live(feed(c["alice"])[0])) == 4
    with store.reading(lib) as conn:
        assert conn.execute("SELECT path FROM duplicates").fetchall()[0][0] == "2024/2024-07/copy.jpg"


def test_missing_thumbnails_can_be_supplied(env):
    roots, c = env
    pend = c["alice"].get("/api/pending").json()["pending"]
    assert len(pend) == 4
    pid = pend[0]["id"]
    assert c["alice"].put(f"/api/photos/{pid}/thumb", content=b"not an image").status_code == 400
    assert c["alice"].put(f"/api/photos/{pid}/thumb", content=webp(9)).json()["stored"] is True
    assert c["alice"].put(f"/api/photos/{pid}/thumb", content=webp(10)).json()["stored"] is False
    assert len(c["alice"].get("/api/pending").json()["pending"]) == 3
    shards = c["alice"].get("/api/thumbs/shards").json()["shards"]
    assert sum(s["member_count"] for s in shards) == 2  # the borrowed one and this one


def test_shards_list_members_and_catch_up(env):
    import zipfile
    import app as app_module
    roots, c = env
    lib = config.Library(roots["alice"])
    pend = c["alice"].get("/api/pending").json()["pending"]
    for i, p in enumerate(pend):
        c["alice"].put(f"/api/photos/{p['id']}/thumb", content=webp(20 + i))
    # A thumbnail made by old code that skipped the zips.
    with store.writing(lib) as conn:
        conn.execute("DELETE FROM thumb_shard_members WHERE photo_id = ?", (pend[0]["id"],))
    shards = c["alice"].get("/api/thumbs/shards?members=1").json()["shards"]
    assert pend[0]["id"] not in {i for s in shards for i in s["ids"]}
    assert "ids" not in c["alice"].get("/api/thumbs/shards").json()["shards"][0]

    app_module._shards_complete.discard(str(lib.photos_root))
    app_module._catch_up_shards(lib)
    shards = c["alice"].get("/api/thumbs/shards?members=1").json()["shards"]
    ids = [i for s in shards for i in s["ids"]]
    assert len(ids) == len(set(ids)) == 5 and pend[0]["id"] in ids
    z = c["alice"].get(f"/api/thumbs/shards/{shards[0]['shard']}")
    with zipfile.ZipFile(io.BytesIO(z.content)) as zf:
        assert set(zf.namelist()) == set(shards[0]["ids"])
    assert str(lib.photos_root) in app_module._shards_complete


def test_watcher_inbox(env, tmp_path):
    roots, c = env
    a = roots["alice"]
    import ingest
    lib = config.Library(a)
    new = a / "2024" / "2024-07" / "NEW.jpg"
    new.write_bytes(jpeg(400, "2024:07:20 10:00:00"))
    dup = a / "2024" / "2024-07" / "DUP.jpg"
    shutil.copy(a / "2024/2024-06-12-leeds/IMG_0.jpg", dup)
    (lib.sidecar / "inbox").mkdir()
    (lib.sidecar / "inbox" / "1.txt").write_text(f"{new}\n{dup}\n/etc/passwd\n")
    assert ingest.process_inbox(lib) == 1
    assert "NEW.jpg" in by_name(feed(c["alice"])[0])
    assert not dup.exists() and list((a / "trash" / "duplicates").rglob("DUP.jpg"))


def test_video_play_layout(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg to make a test video")
    import mp4
    src = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=1",
                    "-metadata", "creation_time=2024-05-06T07:08:09Z", "-c:v", "mpeg4", str(src)], check=True)
    info = mp4.probe(src)
    assert (info["width"], info["height"]) == (64, 48) and 0.9 < info["duration"] < 1.1
    assert info["taken_utc"].isoformat().startswith("2024-05-06T07:08:09")
    parts = mp4.play_layout(src, tmp_path / "moov")
    assert parts is not None  # ffmpeg writes moov last by default
    virtual = b"".join(open(p, "rb").read()[o:o + n] if p == src else Path(p).read_bytes()[o:o + n]
                       for p, o, n in parts)
    out = tmp_path / "fast.mp4"
    out.write_bytes(virtual)
    assert len(virtual) == src.stat().st_size
    assert mp4.play_layout(out, tmp_path / "moov2") is None  # already moov-first
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-f", "null", "-"],
                             capture_output=True, text=True)
    assert decoded.returncode == 0 and not decoded.stderr


def test_migrates_a_v1_database(tmp_path):
    root = tmp_path / "lib"
    (root / "2024" / "2024-07").mkdir(parents=True)
    lib = config.Library(root)
    lib.ensure_dirs()
    db = sqlite3.connect(lib.db_path)
    db.executescript(
        "CREATE TABLE photos (content_hash TEXT PRIMARY KEY, path TEXT UNIQUE, favorite INT, photo_id TEXT);"
        "CREATE TABLE media (content_hash TEXT PRIMARY KEY, mtime_ns INT NOT NULL, size INT NOT NULL, "
        "taken_at TEXT NOT NULL, width INT, height INT, is_video INT NOT NULL DEFAULT 0, duration REAL, "
        "derived INT NOT NULL DEFAULT 0, changed_seq INT NOT NULL DEFAULT 0);"
    )
    for i in range(4):
        db.execute("INSERT INTO photos VALUES (?, ?, ?, ?)",
                   (f"h{i}", f"{root}/2024/2024-07/p{i}.jpg", i % 2, str(uuid.uuid4())))
        db.execute("INSERT INTO media (content_hash, mtime_ns, size, taken_at, changed_seq) VALUES (?, 0, 1, ?, ?)",
                   (f"h{i}", "2024-07-01T00:00:00", 5 if i else 0))
    db.commit()
    db.close()
    conn = store.connect(lib)
    paths = [r[0] for r in conn.execute("SELECT path FROM photos ORDER BY path")]
    assert paths == [f"2024/2024-07/p{i}.jpg" for i in range(4)]
    seqs = sorted(r[0] for r in conn.execute("SELECT changed_seq FROM media"))
    assert seqs == [1, 2, 3, 4] and store.head(conn)["seq"] == 4
    assert conn.execute("SELECT DISTINCT folder FROM media").fetchall()[0][0] == "2024/2024-07"
    assert (lib.sidecar / "ids.json").is_file() and (lib.sidecar / "stars.json").is_file()
