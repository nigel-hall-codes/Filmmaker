"""Finds the camera and lists what's on it. Only ever reads from the camera."""

import ctypes
from dataclasses import dataclass
from pathlib import Path

MAIN_EXTS = {".MP4": "video", ".JPG": "photo"}


@dataclass
class MediaItem:
    stem: str               # e.g. DJI_20261023105132_0005_D
    kind: str               # "video" or "photo"
    main: Path              # the .MP4 or .JPG
    companions: list[Path]  # .LRF from beside it, .THM/.SCR from MISC\THM, when present

    @property
    def files(self) -> list[Path]:
        return [self.main, *self.companions]


def find_camera(label: str) -> Path | None:
    """Root of the drive with this volume label, e.g. Path('E:/'), or None if it isn't plugged in."""
    kernel32 = ctypes.windll.kernel32
    kernel32.SetErrorMode(1)  # SEM_FAILCRITICALERRORS: no "insert a disk" pop-ups from empty card readers
    mask = kernel32.GetLogicalDrives()
    name = ctypes.create_unicode_buffer(261)
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(ord('A') + i)}:\\"
        if kernel32.GetVolumeInformationW(root, name, len(name), None, None, None, None, 0) and name.value == label:
            return Path(root)
    return None


def _files_by_name(folder: Path) -> dict[str, Path]:
    if not folder.is_dir():
        return {}
    return {p.name.upper(): p for p in folder.iterdir() if p.is_file()}


def scan(camera_root: Path) -> tuple[list[MediaItem], list[Path]]:
    """Clips and photos under DCIM, plus any DCIM files that didn't belong to one."""
    items: list[MediaItem] = []
    unmatched: list[Path] = []
    for folder in sorted(p for p in (camera_root / "DCIM").iterdir() if p.is_dir()):
        here = _files_by_name(folder)
        thumbs = _files_by_name(camera_root / "MISC" / "THM" / folder.name)
        claimed: set[str] = set()
        for key in sorted(here):
            main = here[key]
            kind = MAIN_EXTS.get(main.suffix.upper())
            if kind is None:
                continue
            stem = main.stem.upper()
            companions = [p for p in (here.get(f"{stem}.LRF"), thumbs.get(f"{stem}.THM"), thumbs.get(f"{stem}.SCR")) if p]
            items.append(MediaItem(main.stem, kind, main, companions))
            claimed.update(p.name.upper() for p in (main, *companions))
        unmatched += [p for key, p in sorted(here.items()) if key not in claimed]
    return items, unmatched
