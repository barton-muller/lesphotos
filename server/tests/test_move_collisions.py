"""Moving a photo must never replace another file that has the same name."""

import pytest
from PIL import Image

import config
import indexer
import reorganize


def test_move_refuses_to_overwrite(tmp_path):
    root = tmp_path.resolve()
    files = []
    for folder, colour in [("2026/2026-01-01-a", (255, 0, 0)), ("2026/2026-02-02-b", (0, 255, 0))]:
        (root / folder).mkdir(parents=True)
        files.append(root / folder / "IMG_0001.jpg")
        Image.new("RGB", (64, 48), colour).save(files[-1])
    library = config.Library(root)
    indexer.index(library)
    before = [f.read_bytes() for f in files]

    with pytest.raises(FileExistsError):
        reorganize.move_photos(library, [files[0]], files[1].parent)
    with pytest.raises(FileExistsError):  # two same-named files in one batch
        reorganize.move_photos(library, files, root / "2026/2026-03-03-new")
    assert [f.read_bytes() for f in files] == before

    reorganize.move_photos(library, [files[0]], files[0].parent)  # onto itself is fine
    assert files[0].read_bytes() == before[0]


def make(root, spec):
    for i, name in enumerate(spec):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), (i * 80, 40, 40)).save(root / name)
    library = config.Library(root)
    indexer.index(library)
    return library


def photos(root):
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*.jpg") if ".lesphotos" not in p.parts
    )


A, B = "2026/2026-01-01-madrid", "2026/2026-01-05-bcn"


def test_merge_into_one_of_the_sources_keeps_everything(tmp_path):
    root = tmp_path.resolve()
    library = make(root, [f"{A}/1.jpg", f"{B}/2.jpg"])
    (root / A / ".DS_Store").write_bytes(b"x")
    (root / B / ".DS_Store").write_bytes(b"y")
    reorganize.merge_moments(library, [root / A, root / B], "madrid")
    assert photos(root) == [f"{A}/1.jpg", f"{A}/2.jpg"]
    assert not (root / B).exists()


def test_merge_refuses_same_names(tmp_path):
    root = tmp_path.resolve()
    library = make(root, [f"{A}/IMG.jpg", f"{B}/IMG.jpg"])
    with pytest.raises(FileExistsError):
        reorganize.merge_moments(library, [root / A, root / B], "spain")
    assert photos(root) == [f"{A}/IMG.jpg", f"{B}/IMG.jpg"]


def test_merge_never_deletes_a_subfolder(tmp_path):
    root = tmp_path.resolve()
    library = make(root, [f"{A}/1.jpg", f"{A}/raw/keep.jpg", f"{B}/2.jpg"])
    reorganize.merge_moments(library, [root / A, root / B], "spain")
    assert photos(root) == [f"{A}/raw/keep.jpg", "2026/2026-01-01-spain/1.jpg", "2026/2026-01-01-spain/2.jpg"]
