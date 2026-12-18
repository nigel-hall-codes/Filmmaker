"""Clip IDs and descriptive file names.

Every file of a clip carries its camera name as the clip ID, e.g. DJI_20261028152335_0214_D:
on its own at first, then at the end of the descriptive name that `rename` gives it, as in
"15.23 Sunset Walk by the Lake - DJI_20261028152335_0214_D.MP4". Code that
matches files to clips, sidecars or the import log goes by this ID, never by the whole name.
"""

import re
from pathlib import Path

_ID_RE = re.compile(r"DJI_\d{14}_\d{4}_[A-Z]", re.IGNORECASE)
_BAD_CHARS = str.maketrans({c: None for c in '<>:"/\\|?*' + "".join(map(chr, range(32)))})
MAX_TITLE = 60


def clip_id(stem: str) -> str:
    """The camera's name for the clip a file belongs to. Files without one are their own ID."""
    found = _ID_RE.findall(stem)
    return found[-1] if found else stem


def camera_name(path: Path) -> str:
    """The name the file had on the camera, which is what the import log records."""
    return clip_id(path.stem) + path.suffix


def descriptive_stem(cid: str, shot_at: str | None, title: str) -> str:
    """'HH.MM Title - ID', so files sort in shooting order and still show their camera name."""
    title = " ".join(title.translate(_BAD_CHARS).split()).strip(" .")
    if len(title) > MAX_TITLE:
        title = title[:MAX_TITLE].rsplit(" ", 1)[0].rstrip(" ,;-")
    if not title:
        return cid
    time = f"{shot_at[11:13]}.{shot_at[14:16]} " if shot_at else ""
    return f"{time}{title} - {cid}"
