"""Renames clips after what's in them, both locally and in the Google Drive backup.

"DJI_20261028152335_0214_D.MP4" becomes "15.23 Sunset Walk by the Lake -
DJI_20261028152335_0214_D.MP4", along with its .LRF and thumbnails. The Drive copies are renamed
in place first (nothing is re-uploaded), then the local files, and a local file is only renamed
once its cloud copy has been. That way the one-way backup never uploads a second copy under the
new name. --camera-names puts the camera's names back.
"""

import base64
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from . import backup, catalog, names
from .config import Config
from .importlog import ImportLog

EXTS = {".MP4", ".LRF", ".THM", ".SCR", ".JPG"}


class RenameError(Exception):
    pass


@dataclass
class Move:
    old: Path
    new: Path
    in_cloud: bool = False    # the backup has it under the old name
    cloud_done: bool = False  # the backup has it under the new name
    error: str | None = None


def _rel(cfg: Config, path: Path) -> str:
    return path.relative_to(cfg.library_root).as_posix()


def plan(cfg: Config, day: str | None = None, camera_names: bool = False) -> list[Move]:
    """Files whose name isn't what it should be: 'HH.MM Title - ID', or just the ID with camera_names."""
    groups: dict[str, list[Path]] = {}
    for path in cfg.library_root.rglob("*"):
        if path.suffix.upper() in EXTS and cfg.pipeline_dir not in path.parents and path.is_file():
            groups.setdefault(names.clip_id(path.stem), []).append(path)
    moves = []
    for cid, paths in sorted(groups.items()):
        if day and not any(part.startswith(day) for part in paths[0].relative_to(cfg.library_root).parts[:-1]):
            continue
        if camera_names:
            stem = cid
        else:
            sidecar_path = cfg.pipeline_dir / "sidecars" / f"{cid}.json"
            if not sidecar_path.exists():
                continue  # not described yet, so there's no title
            sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
            _, description = catalog.best_description(sidecar, cfg)
            if not description.get("title"):
                continue
            stem = names.descriptive_stem(cid, sidecar.get("shot_at"), description["title"])
        moves += [Move(p, p.with_name(stem + p.suffix)) for p in sorted(paths) if p.stem != stem]
    return moves


def _cloud_files(cfg: Config) -> set[str]:
    rclone = shutil.which("rclone")
    if rclone is None:
        raise RenameError("rclone isn't on PATH. In a terminal opened before it was installed, run: "
                          "$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User')")
    result = subprocess.run([rclone, "lsf", "-R", "--files-only", "--fast-list", cfg.backup_remote],
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode == 3:  # the backup folder doesn't exist yet: nothing backed up
        return set()
    if result.returncode:
        raise RenameError(f"couldn't list the backup at {cfg.backup_remote}: {result.stderr.strip()}")
    return set(result.stdout.splitlines())


class RcloneDaemon:
    """`rclone rcd` on localhost: one process and one directory cache for hundreds of renames,
    instead of an rclone run (and a fresh folder lookup on Drive) per file."""

    def __init__(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        password = secrets.token_urlsafe(18)
        self._auth = "Basic " + base64.b64encode(f"footage:{password}".encode()).decode()
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
        self._proc = subprocess.Popen(
            [shutil.which("rclone"), "rcd", f"--rc-addr=127.0.0.1:{self.port}", "--rc-user=footage",
             f"--rc-pass={password}", "--log-level=ERROR"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            try:
                self.call("rc/noop")
                return
            except (RenameError, OSError):
                time.sleep(0.2)
        self.close()
        raise RenameError("rclone's remote control didn't start")

    def call(self, command: str, **params) -> dict:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/{command}", data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json", "Authorization": self._auth},
        )
        try:
            with self._opener.open(request, timeout=300) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            try:
                message = json.load(e).get("error", str(e))
            except ValueError:
                message = str(e)
            raise RenameError(message) from None

    def move(self, remote: str, old: str, new: str) -> None:
        self.call("operations/movefile", srcFs=remote, srcRemote=old, dstFs=remote, dstRemote=new)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.call("core/quit")
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def run(cfg: Config, *, dry_run: bool = False, day: str | None = None, camera_names: bool = False) -> int:
    moves = plan(cfg, day, camera_names)
    if not moves:
        print("Every clip already has the right name.")
        return 0
    cloud = _cloud_files(cfg)
    problems = []
    for m in moves:
        old, new = _rel(cfg, m.old), _rel(cfg, m.new)
        m.in_cloud = old in cloud
        m.cloud_done = new in cloud and not m.in_cloud  # an earlier run renamed it in the cloud already
        if m.new.exists():
            m.error = "a different file already has that name"
        elif m.in_cloud and new in cloud:
            m.error = "the backup has files under both names"
        if m.error:
            problems.append(m)
    moves = [m for m in moves if not m.error]
    clips = len({names.clip_id(m.old.stem) for m in moves})
    to_cloud = [m for m in moves if m.in_cloud and not m.cloud_done]
    print(f"Renaming {len(moves)} files of {clips} clips. {len(to_cloud)} will be renamed in the "
          f"backup too (no re-upload); {sum(not m.in_cloud and not m.cloud_done for m in moves)} aren't "
          "backed up yet and get their new name when they are.")
    for m in [m for m in moves if m.old.suffix.upper() == ".MP4"][:8]:
        print(f"  {m.old.parent.name}\\{m.new.name}")
    for m in problems:
        print(f"  skipped {_rel(cfg, m.old)}: {m.error}")
    if dry_run:
        print("Dry run: nothing renamed.")
        return 1 if problems else 0

    log = ImportLog(cfg.pipeline_dir / "imports.db")
    daemon = RcloneDaemon() if to_cloud else contextlib.nullcontext()
    try:
        with daemon:
            def cloud_move(m: Move) -> None:
                try:
                    daemon.move(cfg.backup_remote, _rel(cfg, m.old), _rel(cfg, m.new))
                    m.cloud_done = True
                except RenameError as e:
                    m.error = f"renaming the backup copy failed: {e}"

            if to_cloud:
                print(f"Renaming {len(to_cloud)} files in {cfg.backup_remote}...")
                with ThreadPoolExecutor(4) as pool:
                    list(pool.map(cloud_move, to_cloud))
            for m in moves:
                if m.error:
                    continue  # its cloud copy wasn't renamed, so the local file keeps its name too
                try:
                    os.rename(m.old, m.new)
                except OSError as e:
                    m.error = f"renaming the local file failed: {e}"
                    if m.in_cloud and m.cloud_done:  # put the cloud copy back to match
                        with contextlib.suppress(RenameError):
                            daemon.move(cfg.backup_remote, _rel(cfg, m.new), _rel(cfg, m.old))
                    continue
                log.set_library_path(names.camera_name(m.new), m.new.stat().st_size, _rel(cfg, m.new))
        failed = [m for m in moves if m.error]
        print(f"Renamed {len(moves) - len(failed)} files, {sum(m.in_cloud and m.cloud_done for m in moves)} "
              f"of them in the backup too. {len(failed)} failed.")
        for m in failed:
            print(f"  {_rel(cfg, m.old)}: {m.error}")
        catalog.build(cfg)
        broken = []
        if to_cloud:
            print("\nChecking the backup still matches, by checksum...")
            matched, mismatched = backup.verify(cfg, log)
            # "+ path" (missing) only matters for files this run renamed in the cloud. The rest
            # weren't backed up before either, and the next backup uploads them.
            renamed_in_cloud = {_rel(cfg, m.new) for m in moves if m.in_cloud and m.cloud_done}
            broken = [line for line in mismatched if line[:2] != "+ " or line[2:] in renamed_in_cloud]
            print(f"{matched} files verified in the backup under their current names.")
            if len(mismatched) > len(broken):
                print(f"{len(mismatched) - len(broken)} files aren't backed up yet: run backup.")
            for line in broken:
                print(f"  problem: {line}")
    finally:
        log.close()
    return 1 if failed or problems or broken else 0
