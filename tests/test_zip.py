import zipfile

import pytest
from PIL import Image

from zip_manager import ZipError, build_zips


def png(path, size=(20, 20)):
    Image.new("RGB", size, "white").save(path)
    return path


def test_zip_contains_only_pngs_in_event_folder(tmp_path):
    entries = [(n, png(tmp_path / n)) for n in ("Rahul Sharma.png", "Aisha Khan.png", "Rahul Sharma_2.png")]
    (tmp_path / "junk.pptx").write_text("x"); (tmp_path / "junk.pdf").write_text("x")
    (z,) = build_zips("EDS SBC", entries, tmp_path / "out")
    assert z.name == "EDS_SBC.zip"
    with zipfile.ZipFile(z) as zf:
        assert sorted(zf.namelist()) == ["EDS_SBC/Aisha Khan.png", "EDS_SBC/Rahul Sharma.png", "EDS_SBC/Rahul Sharma_2.png"]
        assert zf.testzip() is None


def test_non_png_rejected(tmp_path):
    f = tmp_path / "a.pptx"; f.write_text("x")
    with pytest.raises(ZipError):
        build_zips("E", [("a.pptx", f)], tmp_path / "o")


def test_path_traversal_rejected(tmp_path):
    f = png(tmp_path / "a.png")
    with pytest.raises(ZipError):
        build_zips("E", [("../evil.png", f)], tmp_path / "o")


def test_event_folder_name_sanitised(tmp_path):
    f = png(tmp_path / "a.png")
    (z,) = build_zips("../../Evil Event", [("a.png", f)], tmp_path / "o")
    assert z.parent == tmp_path / "o" and "/" not in z.name


def test_splits_when_over_telegram_limit(tmp_path):
    files = [(f"p{i}.png", png(tmp_path / f"p{i}.png", (300, 300))) for i in range(6)]
    size = files[0][1].stat().st_size
    zips = build_zips("Big", files, tmp_path / "o", max_bytes=1024 * 1024 + int(size * 2.5))
    assert len(zips) == 3 and [z.name for z in zips] == ["Big_part1.zip", "Big_part2.zip", "Big_part3.zip"]
    total = sum(len(zipfile.ZipFile(z).namelist()) for z in zips)
    assert total == 6


def test_empty_rejected(tmp_path):
    with pytest.raises(ZipError):
        build_zips("E", [], tmp_path)
