"""Works out when something was shot, and whether the camera clock was set at the time."""

import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

_NAME_RE = re.compile(r"^DJI_(\d{14})_", re.IGNORECASE)


def from_filename(name: str) -> datetime | None:
    """DJI names carry the local recording time: DJI_YYYYMMDDHHMMSS_NNNN_D.MP4."""
    m = _NAME_RE.match(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def from_metadata(paths: list[Path]) -> dict[Path, datetime]:
    """Recording times from ExifTool, in local time. Files without a usable date are left out."""
    if not paths:
        return {}
    exiftool = shutil.which("exiftool")
    if exiftool is None:
        print("warning: exiftool isn't on PATH, so dates can't be read from file metadata", file=sys.stderr)
        return {}
    # The Nano writes MP4 times in UTC; QuickTimeUTC makes ExifTool convert them to local time.
    result = subprocess.run(
        [exiftool, "-j", "-api", "QuickTimeUTC", "-d", "%Y-%m-%dT%H:%M:%S",
         "-DateTimeOriginal", "-CreateDate", *map(str, paths)],
        capture_output=True, text=True,
    )
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}
    found = {}
    for row in rows:
        for tag in ("DateTimeOriginal", "CreateDate"):
            try:
                found[Path(row["SourceFile"])] = datetime.fromisoformat(str(row[tag]))
                break
            except (KeyError, ValueError):
                continue
    return found


def is_plausible(when: datetime | None, earliest: date) -> bool:
    """False for dates from before the camera clock was set (e.g. 2070 or 2000)."""
    return when is not None and earliest <= when.date() <= date.today() + timedelta(days=1)
