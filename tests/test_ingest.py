r"""End-to-end check of ingest against a fake camera in a temp folder. Never touches the real camera.

Run: .venv\Scripts\python.exe tests\test_ingest.py   (needs ffmpeg on PATH)
"""

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import ingest  # noqa: E402
from footage.config import Config  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="ingest_test_"))
CAM, LIB = HERE / "cam", HERE / "lib"


def rmtree(p: Path):
    def on_error(func, path, _):
        os.chmod(path, stat.S_IWRITE)
        func(path)
    if p.exists():
        shutil.rmtree(p, onexc=on_error)


def mp4(path: Path, creation_time: str):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=0.2",
                    "-metadata", f"creation_time={creation_time}", "-c:v", "libx264", str(path)], check=True)


rmtree(CAM)
rmtree(LIB)
clips = CAM / "DCIM" / "DJI_001"
thm = CAM / "MISC" / "THM" / "DJI_001"
clips.mkdir(parents=True)
thm.mkdir(parents=True)
mp4(clips / "DJI_20261023105132_0005_D.MP4", "2026-10-23T17:51:33Z")
(clips / "DJI_20261023105132_0005_D.LRF").write_bytes(os.urandom(50_000))
(thm / "DJI_20261023105132_0005_D.THM").write_bytes(b"thm")
(thm / "DJI_20261023105132_0005_D.SCR").write_bytes(b"scr")
mp4(clips / "DJI_20261024120000_0006_D.MP4", "2026-10-24T19:00:00Z")
mp4(clips / "DJI_20700411111328_0001_D.MP4", "2000-03-06T04:45:13Z")    # bad clock, bad metadata
(clips / "DJI_20700411111654_0003_D.JPG").write_bytes(b"not really a jpeg")  # bad clock, no metadata
mp4(clips / "CLIP_badname.MP4", "2026-10-25T18:00:00Z")                  # no DJI date: metadata fallback
(clips / "DJI_20261023130000_0007_D.WAV").write_bytes(b"audio")          # unknown type: warn

(LIB / "2026" / "2026-10-23 Renamed by hand").mkdir(parents=True)
cfg = Config("OsmoNano", LIB, 0.95, date(2026, 1, 1), {"2026-10-24": "Hike: day/1", "2026-10-23": "Ignored"}, "unused")

def step(title, **kw):
    print(f"\n===== {title}")
    code = ingest.run(cfg, CAM, **kw)
    print(f"-> exit {code}")
    return code

assert step("dry run", dry_run=True) == 0
assert not (LIB / "_pipeline").exists(), "dry run wrote the import log"
assert step("limit 2", limit=2) == 0
assert step("the rest") == 0
assert step("again: nothing new") == 0

files = sorted(str(p.relative_to(LIB)) for p in LIB.rglob("*") if p.is_file())
print("\nLibrary files:\n  " + "\n  ".join(files))
expected = {
    r"2026\2026-10-23 Renamed by hand\DJI_20261023105132_0005_D.MP4",
    r"2026\2026-10-23 Renamed by hand\DJI_20261023105132_0005_D.LRF",
    r"2026\2026-10-23 Renamed by hand\thumbs\DJI_20261023105132_0005_D.THM",
    r"2026\2026-10-23 Renamed by hand\thumbs\DJI_20261023105132_0005_D.SCR",
    r"2026\2026-10-24 Hike day1\DJI_20261024120000_0006_D.MP4",
    r"2026\2026-10-25\CLIP_badname.MP4",
    r"Undated\DJI_20700411111328_0001_D.MP4",
    r"Undated\DJI_20700411111654_0003_D.JPG",
    r"_pipeline\imports.db",
}
assert set(files) == expected, set(files) ^ expected
for p in LIB.rglob("*"):
    if p.is_file() and p.parent.name != "_pipeline":
        assert not os.access(p, os.W_OK), f"{p} isn't read-only"
        assert ingest.sha256_of(p) == ingest.sha256_of(next(CAM.rglob(p.name)))
assert os.stat(LIB / "Undated" / "DJI_20700411111654_0003_D.JPG").st_mtime_ns == \
    os.stat(clips / "DJI_20700411111654_0003_D.JPG").st_mtime_ns, "mtime not kept"

db = sqlite3.connect(LIB / "_pipeline" / "imports.db")
print("\nLog:")
for row in db.execute("SELECT source_name, shot_at, library_path FROM imported_files ORDER BY 1"):
    print("  ", row)
assert db.execute("SELECT shot_at FROM imported_files WHERE source_name = 'CLIP_badname.MP4'").fetchone()[0] \
    == "2026-10-25T11:00:00", "metadata fallback should give local time"

# Stopped after copying but before logging: the next run adopts the existing copy.
db.execute("DELETE FROM imported_files WHERE source_name = 'DJI_20261023105132_0005_D.LRF'")
db.commit()
assert step("resume: copied but not logged") == 0
assert db.execute("SELECT count(*) FROM imported_files").fetchone()[0] == 8

# A different file with the same name (e.g. camera clock reset again): don't overwrite.
(clips / "DJI_20700411111654_0003_D.JPG").write_bytes(b"a different photo, same name")
assert step("conflict: same name, different content") == 1
assert (LIB / "Undated" / "DJI_20700411111654_0003_D.JPG").read_bytes() == b"not really a jpeg"
(clips / "DJI_20700411111654_0003_D.JPG").write_bytes(b"not really a jpeg")

# Space limit.
cfg = Config("OsmoNano", LIB, 0.01, date(2026, 1, 1), {}, "unused")
mp4(clips / "DJI_20261026100000_0008_D.MP4", "2026-10-26T17:00:00Z")
try:
    step("space limit")
    raise AssertionError("space limit not enforced")
except ingest.IngestError as e:
    print(f"IngestError: {e}")

db.close()
rmtree(CAM)
rmtree(LIB)
HERE.rmdir()
print("\nALL CHECKS PASSED")
