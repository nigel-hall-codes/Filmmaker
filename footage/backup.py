"""Uploads the library to Google Drive with rclone, then verifies the cloud copy by checksum.

One-way only: `rclone copy`, never `sync`, so nothing in the cloud is ever deleted. With
--immutable, nothing there is overwritten either.
"""

import shutil
import subprocess
import tempfile
from pathlib import Path

from . import names
from .config import Config
from .importlog import ImportLog

# _pipeline holds the import log, which changes all the time and isn't an original.
# *.partial are copies that ingest hasn't finished verifying.
EXCLUDES = ["/_pipeline/**", "*.partial", "Thumbs.db", "desktop.ini"]


class BackupError(Exception):
    pass


def _rclone() -> str:
    exe = shutil.which("rclone")
    if exe is None:
        raise BackupError("rclone isn't on PATH. In a terminal opened before it was installed, run: "
                          "$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User')")
    return exe


def _filters() -> list[str]:
    return [arg for pattern in EXCLUDES for arg in ("--exclude", pattern)]


def upload(cfg: Config, dry_run: bool = False, bwlimit: str | None = None) -> None:
    args = [
        _rclone(), "copy", str(cfg.library_root), cfg.backup_remote, *_filters(),
        # Originals never change, so a local file that differs from its cloud copy is damage
        # (or ransomware). --immutable makes rclone refuse to overwrite the good cloud copy.
        "--immutable",
        "--drive-chunk-size", "64M",  # fewer round trips for big clips; up to 4 x 64 MB of RAM
        "--fast-list",
        "--stats", "30s", "--stats-one-line", "--log-level", "INFO",
    ]
    if dry_run:
        args.append("--dry-run")
    if bwlimit:
        args += ["--bwlimit", bwlimit]
    code = subprocess.run(args).returncode
    if code:
        raise BackupError(
            f"rclone copy failed (exit code {code}); see its messages above. After a network problem, "
            "run backup again: it picks up where it stopped. \"immutable file modified\" means a local "
            "original changed after it was backed up; its cloud copy was left alone, so check the local file."
        )


def verify(cfg: Config, log: ImportLog) -> tuple[int, list[str]]:
    """Compare checksums of every local file with the cloud. Returns (files matched, problem lines)."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "check.txt"
        code = subprocess.run([
            _rclone(), "check", str(cfg.library_root), cfg.backup_remote, *_filters(),
            "--one-way",  # files only in the cloud are fine: local originals get deleted when C: fills up
            "--fast-list", "--combined", str(report),
        ]).returncode
        lines = report.read_text(encoding="utf-8").splitlines() if report.exists() else []
    # --combined marks each file: "=" matches, "+" missing in the cloud, "*" differs, "!" couldn't check.
    matched = [cfg.library_root / line[2:] for line in lines if line.startswith("= ")]
    problems = [line for line in lines if line[:2] in ("+ ", "* ", "! ")]
    if code and not problems:
        raise BackupError(f"rclone check failed (exit code {code}); see its messages above.")
    failed = [p for p in (cfg.library_root / line[2:] for line in problems) if p.is_file()]
    # The import log knows files by their camera names, which renamed files still end with.
    log.record_backup_check([(names.camera_name(p), p.stat().st_size) for p in matched],
                            [(names.camera_name(p), p.stat().st_size) for p in failed])
    return len(matched), problems


def run(cfg: Config, *, dry_run: bool = False, bwlimit: str | None = None) -> int:
    """Upload, then verify. Returns the exit code: 0 if every local file is verified in the cloud."""
    print(f"Backing up {cfg.library_root} to {cfg.backup_remote}. Copy only: nothing in the cloud "
          "is ever deleted or overwritten.\n")
    upload(cfg, dry_run, bwlimit)
    if dry_run:
        print("\nDry run: nothing uploaded.")
        return 0
    print("\nVerifying: comparing checksums of every local file with the cloud copy...")
    log = ImportLog(cfg.pipeline_dir / "imports.db")
    try:
        matched, problems = verify(cfg, log)
        not_backed_up = log.count_not_backed_up()
    finally:
        log.close()
    print(f"\n{matched} files verified in the cloud.")
    if problems:
        print(f"{len(problems)} not verified:")
        for line in problems:
            print(f"  {line}")
        if any(line[:2] in ("+ ", "! ") for line in problems):
            print("+ missing in the cloud, or ! couldn't be checked: run backup again to retry.")
        if any(line.startswith("* ") for line in problems):
            print("* the cloud copy differs from the local original. Backup never overwrites cloud files, "
                  "so look into it by hand: one of the two copies is damaged.")
        return 1
    if not_backed_up:
        print(f"{not_backed_up} files in the import log aren't verified in the cloud. "
              "Were they deleted locally before being backed up?")
        return 1
    print("Every imported file is verified in the cloud.")
    return 0
