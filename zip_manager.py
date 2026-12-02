"""Build ZIP archives containing PNG certificates only."""
from __future__ import annotations

import zipfile
from pathlib import Path

from validators import sanitize_event_name

_HEADROOM = 1024 * 1024  # leave 1 MB for ZIP headers / safety


class ZipError(Exception):
    pass


def _check_arcname(folder: str, filename: str) -> str:
    """Reject anything that could escape the archive folder (zip-slip)."""
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename or "\x00" in filename:
        raise ZipError("Unsafe file name in archive.")
    return f"{folder}/{filename}"


def build_zips(
    event_name: str,
    entries: list[tuple[str, Path]],
    dest_dir: Path,
    max_bytes: int = 49 * 1024 * 1024,
) -> list[Path]:
    """Create ``<EVENT>.zip`` (or ``<EVENT>_partN.zip`` if too big for Telegram).

    *entries* is a list of ``(filename_inside_zip, file_on_disk)``. Only PNG
    files are accepted; the archive holds a single top-level folder named
    after the event.
    """
    folder = sanitize_event_name(event_name)
    if not entries:
        raise ZipError("No certificates to archive.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    budget = max_bytes - _HEADROOM

    groups: list[list[tuple[str, Path]]] = [[]]
    used = 0
    for fname, path in entries:
        if not fname.lower().endswith(".png"):
            raise ZipError("Only PNG files may be added to the archive.")
        size = Path(path).stat().st_size
        if size > budget:
            raise ZipError("A single certificate exceeds the Telegram upload limit.")
        if groups[-1] and used + size > budget:
            groups.append([])
            used = 0
        groups[-1].append((fname, Path(path)))
        used += size

    zips: list[Path] = []
    for idx, group in enumerate(groups, start=1):
        zname = f"{folder}.zip" if len(groups) == 1 else f"{folder}_part{idx}.zip"
        zpath = dest_dir / zname
        with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_STORED) as zf:
            for fname, path in group:
                zf.write(path, arcname=_check_arcname(folder, fname))
        zips.append(zpath)
    return zips
