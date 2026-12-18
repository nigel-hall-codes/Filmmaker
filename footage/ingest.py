"""Copies new clips and photos off the camera into the library, filed by date and hash-verified."""

import hashlib
import os
import shutil
import stat
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from . import camera, dates
from .camera import MediaItem
from .config import Config
from .importlog import ImportLog

CHUNK = 8 * 1024 * 1024
THUMB_EXTS = {".THM", ".SCR"}
UNDATED = "Undated"
GB = 1024**3  # binary, to match what Explorer calls GB
MB = 1024**2
_BAD_CHARS = str.maketrans("", "", '<>:"/\\|?*')


class IngestError(Exception):
    pass


@dataclass
class Planned:
    item: MediaItem
    shot_at: datetime | None  # None when the camera clock wasn't set
    folder: Path              # day folder (or Undated) in the library
    files: dict[Path, int]    # this item's files not in the import log yet, with their sizes

    @property
    def size(self) -> int:
        return sum(self.files.values())

    def dest(self, src: Path) -> Path:
        if src.suffix.upper() in THUMB_EXTS:
            return self.folder / "thumbs" / src.name
        return self.folder / src.name


def day_folder(cfg: Config, day: date) -> Path:
    """Library folder for a shoot day. Reuses an existing one, even if it was renamed in Explorer."""
    year_dir = cfg.library_root / f"{day:%Y}"
    prefix = day.isoformat()
    if year_dir.is_dir():
        existing = [p for p in year_dir.iterdir()
                    if p.is_dir() and (p.name == prefix or p.name.startswith(prefix + " "))]
        if len(existing) > 1:
            names = ", ".join(p.name for p in existing)
            raise IngestError(f"more than one folder for {prefix} in {year_dir} ({names}). Merge them, then run again.")
        if existing:
            return existing[0]
    event = cfg.events.get(prefix, "").translate(_BAD_CHARS).strip(" .")
    return year_dir / (f"{prefix} {event}" if event else prefix)


def plan(cfg: Config, items: list[MediaItem], log: ImportLog) -> list[Planned]:
    """Where each new item goes. Items that are already fully imported are left out."""
    new = []
    for item in items:
        files = {f: f.stat().st_size for f in item.files}
        files = {f: size for f, size in files.items() if not log.has(f.name, size)}
        if files:
            new.append((item, files, dates.from_filename(item.main.name)))

    def plausible(when: datetime | None) -> bool:
        return dates.is_plausible(when, cfg.earliest_valid_date)

    from_meta = dates.from_metadata([item.main for item, _, when in new if not plausible(when)])
    folders: dict[date, Path] = {}
    planned = []
    for item, files, when in new:
        if not plausible(when):
            when = from_meta.get(item.main)
            if not plausible(when):
                when = None
        if when is None:
            folder = cfg.library_root / UNDATED
        else:
            if when.date() not in folders:
                folders[when.date()] = day_folder(cfg, when.date())
            folder = folders[when.date()]
        planned.append(Planned(item, when, folder, files))
    return planned


def check_space(cfg: Config, needed: int, ignore_limit: bool) -> str:
    drive = cfg.library_root.resolve().anchor
    usage = shutil.disk_usage(drive)
    after = (usage.used + needed) / usage.total
    if needed > usage.free:
        raise IngestError(f"not enough space: need {needed / GB:.1f} GB, {drive} has {usage.free / GB:.1f} GB free")
    if after > cfg.max_disk_used and not ignore_limit:
        raise IngestError(
            f"copying {needed / GB:.1f} GB would leave {drive} {after:.0%} full, over the "
            f"{cfg.max_disk_used:.0%} limit in config.toml. Free up space, or use --ignore-space-limit."
        )
    return f"{drive} will be {after:.0%} full afterwards (limit {cfg.max_disk_used:.0%})."


def sha256_of(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def copy_verified(src: Path, dst: Path) -> str:
    """Copy via a .partial file, check the copy's hash against the original, make it read-only.

    Returns the SHA-256. If dst already exists (an earlier run stopped before logging it),
    it's kept only if it matches the original; otherwise both are left alone.
    """
    if dst.exists():
        digest = sha256_of(src)
        if sha256_of(dst) != digest:
            raise IngestError(f"{dst} already exists with different content. Left both alone.")
        return digest
    dst.parent.mkdir(parents=True, exist_ok=True)
    partial = dst.with_name(dst.name + ".partial")
    h = hashlib.sha256()
    with open(src, "rb") as fin, open(partial, "wb") as fout:
        while chunk := fin.read(CHUNK):
            h.update(chunk)
            fout.write(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    digest = h.hexdigest()
    if sha256_of(partial) != digest:
        partial.unlink()
        raise IngestError(f"the copy of {src.name} didn't match the original, so it was deleted")
    st = src.stat()
    os.utime(partial, ns=(st.st_atime_ns, st.st_mtime_ns))
    partial.rename(dst)
    os.chmod(dst, stat.S_IREAD)  # originals are read-only in the library
    return digest


def _print_plan(cfg: Config, planned: list[Planned]) -> None:
    groups: dict[Path, list[Planned]] = {}
    for p in planned:
        groups.setdefault(p.folder, []).append(p)
    total = sum(p.size for p in planned)
    print(f"To copy: {len(planned)} items, {total / GB:.1f} GB, into {cfg.library_root}")
    for folder in sorted(groups, key=lambda f: (f.name == UNDATED, str(f))):
        group = groups[folder]
        note = "  (camera clock wasn't set)" if folder.name == UNDATED else ""
        print(f"  {str(folder.relative_to(cfg.library_root)):<30} {len(group):>4} items "
              f"{sum(p.size for p in group) / GB:>6.1f} GB{note}")


def _copy_all(cfg: Config, camera_root: Path, planned: list[Planned], log: ImportLog) -> int:
    failed = 0
    copied = 0
    started = time.monotonic()
    width = len(str(len(planned)))
    for n, p in enumerate(planned, 1):
        day = p.shot_at.date().isoformat() if p.shot_at else UNDATED
        print(f"[{n:>{width}}/{len(planned)}] {day:<10}  {p.item.main.name:<30} ", end="", flush=True)
        t0 = time.monotonic()
        try:
            for src, size in p.files.items():
                dst = p.dest(src)
                digest = copy_verified(src, dst)
                log.add(src.name, size, digest, str(dst.relative_to(cfg.library_root)), p.shot_at)
                copied += size
        except (IngestError, OSError) as e:
            failed += 1
            print(f"FAILED: {e}")
            if not camera_root.exists():
                print("The camera was disconnected. Plug it back in and run ingest again to carry on.")
                return 1
            continue
        secs = max(time.monotonic() - t0, 0.001)
        print(f"OK  {p.size / MB:>6.0f} MB  {p.size / MB / secs:>4.0f} MB/s")
    mins = (time.monotonic() - started) / 60
    print(f"\nCopied and verified {len(planned) - failed} of {len(planned)} items "
          f"({copied / GB:.1f} GB) in {mins:.0f} min.")
    if failed:
        print(f"{failed} failed (see above). Run ingest again to retry them.")
    return 1 if failed else 0


def run(cfg: Config, camera_root: Path, *, dry_run: bool = False, limit: int | None = None,
        ignore_space_limit: bool = False, day: date | None = None) -> int:
    """Ingest everything new on the camera. Returns the exit code: 0 if it all copied and verified."""
    items, unmatched = camera.scan(camera_root)
    for path in unmatched:
        print(f"warning: {path} isn't part of a clip or photo, so it won't be imported")
    log = ImportLog(cfg.pipeline_dir / "imports.db", create=not dry_run)
    try:
        planned = plan(cfg, items, log)
        videos = sum(item.kind == "video" for item in items)
        print(f"Camera {camera_root}: {videos} videos, {len(items) - videos} photos, "
              f"{len(items) - len(planned)} already imported.")
        if day is not None:
            planned = [p for p in planned if p.shot_at is not None and p.shot_at.date() == day]
            print(f"Only {day}: {len(planned)} new items.")
        if limit is not None:
            planned = planned[:limit]
        if not planned:
            print("Nothing new to copy.")
            return 0
        _print_plan(cfg, planned)
        needed = sum(size for p in planned for f, size in p.files.items() if not p.dest(f).exists())
        print(check_space(cfg, needed, ignore_space_limit))
        if dry_run:
            print("Dry run: nothing copied.")
            return 0
        return _copy_all(cfg, camera_root, planned, log)
    finally:
        log.close()
