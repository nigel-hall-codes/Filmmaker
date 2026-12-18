r"""End-to-end check of backup, using a local folder in place of Google Drive.

Run: .venv\Scripts\python.exe tests\test_backup.py   (needs rclone on PATH)
"""

import hashlib
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import backup  # noqa: E402
from footage.config import Config  # noqa: E402
from footage.importlog import ImportLog  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="backup_test_"))
LIB, DRIVE = HERE / "lib", HERE / "drive"


def on_error(func, path, _):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def original(rel: str, data: bytes) -> Path:
    """A file as ingest leaves it: read-only, and in the import log."""
    p = LIB / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.chmod(p, stat.S_IREAD)
    log.add(p.name, len(data), hashlib.sha256(data).hexdigest(), rel, None)
    return p


def step(title: str, **kw) -> int:
    print(f"\n===== {title}")
    code = backup.run(cfg, **kw)
    print(f"-> exit {code}")
    return code


cfg = Config("OsmoNano", LIB, 0.8, date(2026, 1, 1), {}, str(DRIVE))
log = ImportLog(cfg.pipeline_dir / "imports.db")
clip = original(r"2026\2026-10-23 Beach trip\DJI_20261023105132_0005_D.MP4", os.urandom(300_000))
original(r"2026\2026-10-23 Beach trip\DJI_20261023105132_0005_D.LRF", os.urandom(50_000))
original(r"2026\2026-10-23 Beach trip\thumbs\DJI_20261023105132_0005_D.THM", b"thm")
original(r"Undated\DJI_20700411111654_0003_D.JPG", b"photo")
log.close()
(LIB / "2026" / "2026-10-23 Beach trip" / "DJI_20261024000000_0009_D.MP4.partial").write_bytes(b"unfinished")
(LIB / "2026" / "Thumbs.db").write_bytes(b"explorer junk")


def pending() -> int:
    db = sqlite3.connect(cfg.pipeline_dir / "imports.db")
    n = db.execute("SELECT count(*) FROM imported_files WHERE backed_up_at IS NULL").fetchone()[0]
    db.close()
    return n


assert step("dry run", dry_run=True) == 0
assert not DRIVE.exists(), "dry run uploaded something"
assert pending() == 4

assert step("first backup") == 0
uploaded = sorted(str(p.relative_to(DRIVE)) for p in DRIVE.rglob("*") if p.is_file())
print("\nIn the cloud:\n  " + "\n  ".join(uploaded))
assert len(uploaded) == 4, uploaded
assert not any(s.endswith((".partial", "Thumbs.db")) or s.startswith("_pipeline") for s in uploaded)
assert pending() == 0

assert step("again: nothing new") == 0

# Lost from the cloud: the next backup puts it back.
cloud_clip = DRIVE / clip.relative_to(LIB)
cloud_clip.unlink()
assert step("file missing in the cloud") == 0
assert cloud_clip.read_bytes() == clip.read_bytes()

# Cloud copy corrupted but size and time look the same: copy skips it, check catches it.
good = cloud_clip.read_bytes()
st = cloud_clip.stat()
cloud_clip.write_bytes(bytes(len(good)))
os.utime(cloud_clip, ns=(st.st_atime_ns, st.st_mtime_ns))
assert step("corrupt cloud copy") == 1
assert pending() == 1, "a cloud copy that failed the check should no longer count as backed up"

cloud_clip.write_bytes(good)
os.utime(cloud_clip, ns=(st.st_atime_ns, st.st_mtime_ns))
assert step("cloud copy repaired") == 0
assert pending() == 0

# Local original damaged (e.g. ransomware): must NOT overwrite the cloud copy.
os.chmod(clip, stat.S_IWRITE)
clip.write_bytes(b"encrypted by ransomware")
try:
    step("damaged local original")
    raise AssertionError("backup overwrote or ignored a changed original")
except backup.BackupError as e:
    print(f"BackupError: {e}")
assert cloud_clip.read_bytes() == good, "cloud copy was overwritten"

# Local original deleted later to free space: the cloud copy stays and check still passes.
clip.unlink()
(LIB / clip.relative_to(LIB).with_suffix(".LRF")).chmod(stat.S_IWRITE)
assert step("local original deleted") == 0
assert cloud_clip.exists(), "cloud copy was deleted"

shutil.rmtree(HERE, onexc=on_error)
print("\nALL CHECKS PASSED")
