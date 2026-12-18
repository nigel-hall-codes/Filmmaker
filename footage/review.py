"""Review rounds for edits: every rendered draft is a numbered revision with its own comments.

Layout, in the project next to the code, because Claude Code reads and edits these:

    edits/<edit>/
        plan.json                 the current plan; the next render uses it
        revisions/<NNN>/          one folder per rendered draft: 001, 002, ...
            revision.json         number, when, video, song, length, status
            plan.json             the exact plan this draft was rendered from
            timeline.json         every shot as placed in the video: n, at, length, clip, in, out, why...
            comments.json         the user's comments from the review app
            changes.md            written by Claude Code: what changed since the previous revision,
                                  comment by comment

Draft videos are big and can be re-rendered, so they live in the library instead:
<library>/_pipeline/edits/<edit>/<NNN>/draft.mp4.

A revision's status goes "in review" -> "ready for revision" (the user has finished commenting
and wants changes) or "approved" (render the final). Rendering the next draft marks a revision
that was ready for revision as "revised".
"""

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from .config import PROJECT_DIR, Config

EDITS_DIR = PROJECT_DIR / "edits"
STATUSES = ("in review", "ready for revision", "approved", "revised")
SCOPES = ("moment", "shot")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_lock = threading.Lock()  # the app's server writes comments from several threads


class ReviewError(Exception):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def edit_dir(name: str) -> Path:
    if not _NAME_RE.fullmatch(name):
        raise ReviewError(f"edit names are lowercase letters, digits and dashes, like beach-trip-2026: {name!r}")
    return EDITS_DIR / name


def revision_dir(name: str, number: int) -> Path:
    return edit_dir(name) / "revisions" / f"{number:03d}"


def video_dir(cfg: Config, name: str, number: int) -> Path:
    edit_dir(name)  # validates
    return cfg.pipeline_dir / "edits" / name / f"{number:03d}"


def numbers(name: str) -> list[int]:
    folder = edit_dir(name) / "revisions"
    return sorted(int(p.name) for p in folder.glob("[0-9][0-9][0-9]") if p.is_dir()) if folder.exists() else []


def latest(name: str) -> int | None:
    found = numbers(name)
    return found[-1] if found else None


def create_revision(name: str, number: int, plan: dict, timeline: list[dict], video: Path,
                    song: str | None, duration: float) -> Path:
    folder = revision_dir(name, number)
    if folder.exists():
        raise ReviewError(f"revision {number:03d} of {name} already exists")
    _write(folder / "plan.json", plan)
    _write(folder / "timeline.json", timeline)
    _write(folder / "comments.json", {"comments": []})
    _write(folder / "revision.json", {"edit": name, "number": number, "created": _now(), "status": "in review",
                                      "video": str(video), "song": song, "duration": round(duration, 3)})
    with _lock:
        for earlier in numbers(name):
            path = revision_dir(name, earlier) / "revision.json"
            info = _read(path)
            if earlier < number and info["status"] == "ready for revision":
                info["status"], info["revised_in"] = "revised", number
                _write(path, info)
    return folder


def _shot_at(timeline: list[dict], t: float) -> dict | None:
    current = None
    for shot in timeline:
        if shot["at"] <= t + 1e-6:
            current = shot
    return current


def load(name: str, number: int | None = None) -> dict:
    """Everything the review app shows for one revision."""
    number = number or latest(name)
    if number is None or number not in numbers(name):
        raise ReviewError(f"{name} has no revision {number}")
    folder = revision_dir(name, number)
    data = _read(folder / "revision.json")
    data["timeline"] = _read(folder / "timeline.json")
    data["comments"] = _read(folder / "comments.json")["comments"]
    data["changes"] = (folder / "changes.md").read_text(encoding="utf-8") if (folder / "changes.md").exists() else None
    data["folder"] = str(folder)
    data["revisions"] = [{"number": n, "status": _read(revision_dir(name, n) / "revision.json")["status"]}
                         for n in numbers(name)]
    return data


def _update_comments(name: str, number: int, change) -> dict:
    folder = revision_dir(name, number)
    if not (folder / "comments.json").exists():
        raise ReviewError(f"{name} has no revision {number}")
    with _lock:
        data = _read(folder / "comments.json")
        result = change(data["comments"], _read(folder / "timeline.json"))
        _write(folder / "comments.json", data)
    return result


def add_comment(name: str, number: int, time: float, text: str, scope: str = "moment") -> dict:
    text = text.strip()
    if not text:
        raise ReviewError("the comment is empty")
    if scope not in SCOPES:
        raise ReviewError(f"scope must be one of {SCOPES}")

    def change(comments, timeline):
        shot = _shot_at(timeline, time)
        if shot is None:
            raise ReviewError(f"no shot at {time} s")
        if scope == "shot":
            at = shot["at"]
        else:
            at = max(0.0, float(time))
        next_id = 1 + max((int(c["id"][1:]) for c in comments), default=0)
        comment = {
            "id": f"c{next_id}", "time": round(at, 2), "scope": scope, "text": text,
            # Where it points in the source footage, so the comment still makes sense after shots move.
            "shot": shot["n"], "clip": shot["clip"], "source_time": round(shot["in"] + (at - shot["at"]), 2),
            "shot_why": shot.get("why", ""), "created": _now(), "resolution": None,
        }
        comments.append(comment)
        comments.sort(key=lambda c: (c["time"], c["id"]))
        return comment

    return _update_comments(name, number, change)


def edit_comment(name: str, number: int, comment_id: str, text: str | None = None, delete: bool = False) -> None:
    def change(comments, timeline):
        for i, comment in enumerate(comments):
            if comment["id"] == comment_id:
                if delete:
                    del comments[i]
                else:
                    if not (text or "").strip():
                        raise ReviewError("the comment is empty")
                    comment["text"], comment["updated"] = text.strip(), _now()
                return
        raise ReviewError(f"no comment {comment_id}")

    _update_comments(name, number, change)


def resolve(name: str, number: int, comment_id: str, resolution: str) -> None:
    """For Claude Code: record what was done about a comment."""
    def change(comments, timeline):
        for comment in comments:
            if comment["id"] == comment_id:
                comment["resolution"] = resolution
                return
        raise ReviewError(f"no comment {comment_id}")

    _update_comments(name, number, change)


def set_status(name: str, number: int, status: str) -> None:
    if status not in STATUSES:
        raise ReviewError(f"status must be one of {STATUSES}")
    path = revision_dir(name, number) / "revision.json"
    with _lock:
        info = _read(path)
        info["status"], info["status_changed"] = status, _now()
        _write(path, info)


def list_edits() -> list[dict]:
    edits = []
    for folder in sorted(EDITS_DIR.glob("*/plan.json")):
        name = folder.parent.name
        if not _NAME_RE.fullmatch(name):
            continue
        revisions = []
        for n in numbers(name):
            info = _read(revision_dir(name, n) / "revision.json")
            comments = _read(revision_dir(name, n) / "comments.json")["comments"]
            revisions.append({"number": n, "status": info["status"], "created": info["created"],
                              "comments": len(comments)})
        edits.append({"name": name, "title": _read(folder).get("name", name), "revisions": revisions})
    return edits


def _clock(t: float) -> str:
    t = round(t)
    return f"{t // 60}:{t % 60:02d}"


def summary(name: str, number: int | None = None) -> str:
    """The comments of a revision as plain text, for reading in the terminal (and by Claude Code)."""
    data = load(name, number)
    lines = [f"{name} revision {data['number']:03d}: {data['status']}, {len(data['comments'])} comments",
             f"  folder: {data['folder']}", f"  video:  {data['video']}", ""]
    for c in data["comments"]:
        where = (f"shot {c['shot']}" if c["scope"] == "shot" else f"{_clock(c['time'])} (shot {c['shot']})")
        lines.append(f"[{c['id']}] {where}, {c['clip']} at {c['source_time']} s ({c['shot_why']})")
        lines.append(f"      {c['text']}")
        if c.get("resolution"):
            lines.append(f"      -> {c['resolution']}")
    return "\n".join(lines)
