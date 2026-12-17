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
