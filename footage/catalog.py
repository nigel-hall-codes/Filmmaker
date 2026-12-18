"""Searchable catalog: SQLite with FTS5 full-text search, built from the describe sidecars.

The catalog is derived data. It's rebuilt from the sidecars whenever they change, so it can be
deleted at any time. Searching works without the original .MP4s, so it keeps working after local
originals are deleted to free space.

Besides whole clips, it indexes time-coded "moments" (scene captions, speech, highlights), so a
search can say where in a clip the thing it found happens.
"""

import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import names
from .config import Config

QUALITY = ["unusable", "poor", "ok", "good"]  # worst to best
PREROLL = 1.0  # start playback a second before a match, so it isn't cut off

_SCHEMA = """
CREATE TABLE clips (
    clip            TEXT PRIMARY KEY,
    day             TEXT,     -- YYYY-MM-DD; NULL if the camera clock wasn't set
    shot_at         TEXT,
    folder          TEXT,     -- relative to the library root
    original        TEXT,     -- the .MP4 if it's still on disk, else NULL
    preview         TEXT,     -- the .LRF
    cloud_path      TEXT,     -- the .MP4 in the backup
    duration        REAL,
    width           INTEGER,
    height          INTEGER,
    fps             REAL,
    bit_depth       INTEGER,
    model           TEXT,     -- which description the text columns come from
    title           TEXT,
    summary         TEXT,
    description     TEXT,
    tags            TEXT,
    activity        TEXT,
    setting         TEXT,
    location_guess  TEXT,
    people          TEXT,
    quality         TEXT,
    quality_notes   TEXT,
    thumbnail_time  REAL,
    thumbnail       TEXT,     -- the frame closest to thumbnail_time
    transcript      TEXT
);
CREATE TABLE highlights (
    clip    TEXT NOT NULL REFERENCES clips(clip),
    start   REAL,
    end     REAL,
    score   INTEGER,
    reason  TEXT
);
CREATE INDEX highlights_by_clip ON highlights(clip);
CREATE TABLE frames (clip TEXT NOT NULL REFERENCES clips(clip), t REAL, path TEXT);
CREATE INDEX frames_by_clip ON frames(clip);
-- Time-coded text: kind is 'scene' (caption), 'speech' (transcript segment) or 'highlight'.
CREATE TABLE moments (
    id      INTEGER PRIMARY KEY,
    clip    TEXT NOT NULL REFERENCES clips(clip),
    start   REAL,
    end     REAL,
    kind    TEXT,
    text    TEXT
);
CREATE INDEX moments_by_clip ON moments(clip);
-- Porter stemming, so "rainbows" finds "rainbow" and "laughing" finds "laughs".
CREATE VIRTUAL TABLE clip_text USING fts5(
    clip UNINDEXED, title, tags, highlights, summary, description, scenes, place, people, transcript,
    tokenize = 'porter unicode61'
);
CREATE VIRTUAL TABLE moment_text USING fts5(
    text, content = 'moments', content_rowid = 'id', tokenize = 'porter unicode61'
);
"""
# bm25 column weights, in clip_text order: a match in the title or tags counts most.
_WEIGHTS = "0, 10.0, 6.0, 4.0, 3.0, 1.0, 2.0, 2.0, 1.0, 1.5"


class CatalogError(Exception):
    pass


def db_path(cfg: Config) -> Path:
    return cfg.pipeline_dir / "catalog.db"


def _sidecars(cfg: Config) -> list[Path]:
    return sorted((cfg.pipeline_dir / "sidecars").glob("*.json"))


def best_description(sidecar: dict, cfg: Config) -> tuple[str | None, dict]:
    """The richest description there is: the rich model's, then the bulk model's, then any."""
    descriptions = sidecar.get("descriptions", {})
    for model in (cfg.describe.rich_model, cfg.describe.model, cfg.describe.local_model, *descriptions):
        if model in descriptions:
            return model, descriptions[model]
    return None, {}


def build(cfg: Config) -> dict:
    """Rebuild the catalog from scratch. Returns counts for a summary."""
    sidecars = _sidecars(cfg)
    if not sidecars:
        raise CatalogError("there are no sidecars yet. Run describe first.")
    # Where each clip is now, so renamed files and folders are still found.
    on_disk: dict[str, dict[str, Path]] = {}
    for path in cfg.library_root.rglob("*"):
        ext = path.suffix.upper()
        if ext in (".MP4", ".LRF") and cfg.pipeline_dir not in path.parents:
            on_disk.setdefault(names.clip_id(path.stem), {})[ext] = path

    final = db_path(cfg)
    tmp = final.with_name(final.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with closing(sqlite3.connect(tmp)) as db:
        db.executescript(_SCHEMA)
        for path in sidecars:
            s = json.loads(path.read_text(encoding="utf-8"))
            clip = s["clip"]
            model, d = best_description(s, cfg)
            files = on_disk.get(clip, {})
            anywhere = files.get(".MP4") or files.get(".LRF")
            folder = anywhere.parent.relative_to(cfg.library_root) if anywhere else Path(s.get("folder", ""))
            p = s.get("probe", {})
            highlights = d.get("highlights", [])
            segments = s.get("transcript", {}).get("segments", [])
            # Claude's scene captions, or else those from the model whose description is being used
            # (a clip described only by the local model).
            scenes = (s.get("scenes") or s.get("scenes_by_model", {}).get(model) or {}).get("items", [])
            frames = [(f["t"], str(cfg.pipeline_dir / "frames" / clip / f["file"]))
                      for f in s.get("frames", {}).get("items", [])]
            at = d.get("thumbnail_time") or 0
            thumbnail = min(frames, key=lambda f: abs(f[0] - at))[1] if frames else None
            transcript = " ".join(seg["text"] for seg in segments)
            tags = ", ".join(d.get("tags", []))
            db.execute(
                "INSERT INTO clips VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clip, (s.get("shot_at") or "")[:10] or None, s.get("shot_at"), str(folder),
                 str(files[".MP4"]) if ".MP4" in files else None,
                 str(files[".LRF"]) if ".LRF" in files else None,
                 f"{cfg.backup_remote}/{folder.as_posix()}/{anywhere.stem if anywhere else clip}.MP4",
                 p.get("duration"), p.get("width"), p.get("height"), p.get("fps"), p.get("bit_depth"),
                 model, d.get("title"), d.get("summary"), d.get("description"), tags, d.get("activity"),
                 d.get("setting"), d.get("location_guess"), d.get("people"), d.get("quality"),
                 d.get("quality_notes"), d.get("thumbnail_time"), thumbnail, transcript),
            )
            db.executemany("INSERT INTO highlights VALUES (?, ?, ?, ?, ?)",
                           [(clip, h["start"], h["end"], h["score"], h["reason"]) for h in highlights])
            db.executemany("INSERT INTO frames VALUES (?, ?, ?)", [(clip, t, f) for t, f in frames])
            db.executemany(
                "INSERT INTO moments (clip, start, end, kind, text) VALUES (?, ?, ?, ?, ?)",
                [(clip, x["start"], x["end"], "scene", x["caption"]) for x in scenes]
                + [(clip, x["start"], x["end"], "speech", x["text"]) for x in segments]
                + [(clip, x["start"], x["end"], "highlight", x["reason"]) for x in highlights],
            )
            db.execute(
                "INSERT INTO clip_text VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clip, d.get("title"), tags, " ".join(h["reason"] for h in highlights), d.get("summary"),
                 d.get("description"), " ".join(x["caption"] for x in scenes),
                 f"{d.get('location_guess', '')} {d.get('setting', '')}", d.get("people"), transcript),
            )
        db.execute("INSERT INTO moment_text(moment_text) VALUES ('rebuild')")
        db.commit()
        counts = {
            "clips": db.execute("SELECT count(*) FROM clips").fetchone()[0],
            "described": db.execute("SELECT count(*) FROM clips WHERE model IS NOT NULL").fetchone()[0],
            "highlights": db.execute("SELECT count(*) FROM highlights").fetchone()[0],
            "moments": db.execute("SELECT count(*) FROM moments").fetchone()[0],
            "days": db.execute("SELECT count(DISTINCT day) FROM clips WHERE day IS NOT NULL").fetchone()[0],
            "local_originals": db.execute("SELECT count(original) FROM clips").fetchone()[0],
        }
    os.replace(tmp, final)
    return counts


def ensure_fresh(cfg: Config) -> bool:
    """Rebuild if a sidecar was added, removed or changed since the last build. True if it rebuilt."""
    final = db_path(cfg)
    if final.exists():
        built = final.stat().st_mtime
        sidecars = _sidecars(cfg)
        with closing(sqlite3.connect(final)) as db:
            try:
                count = db.execute("SELECT count(*) FROM clips").fetchone()[0]
                db.execute("SELECT 1 FROM moments LIMIT 1")  # catalogs from before moments get rebuilt
            except sqlite3.OperationalError:
                count = -1
        if count == len(sidecars) and all(p.stat().st_mtime <= built for p in sidecars):
            return False
    build(cfg)
    return True


def _plain_query(query: str) -> str:
    """A query FTS5 can always parse, for ones it can't (stray quotes, apostrophes, hyphens).

    Every word must appear; "ice-cream" must appear as the phrase "ice cream"; one-letter
    fragments ("kid's" -> kid) and dangling operators ("shark OR") are dropped.
    """
    parts = []
    for word in query.split():
        if word in ("AND", "OR", "NOT", "NEAR"):
            continue
        tokens = [t for t in re.findall(r"\w+", word) if len(t) > 1]
        if tokens:
            parts.append('"' + " ".join(tokens) + '"')
    return " ".join(parts)


def _nearest_frame(db: sqlite3.Connection, clip: str, t: float) -> str | None:
    row = db.execute("SELECT path FROM frames WHERE clip = ? ORDER BY abs(t - ?) LIMIT 1", (clip, t)).fetchone()
    return row[0] if row else None


def _where(day: str | None, min_quality: str | None) -> tuple[str, list]:
    where, params = "", []
    if day:
        where += " AND c.day LIKE ?" if day != "undated" else " AND c.day IS NULL"
        params += [day + "%"] if day != "undated" else []
    if min_quality:
        allowed = QUALITY[QUALITY.index(min_quality):]
        where += f" AND c.quality IN ({', '.join('?' * len(allowed))})"
        params += allowed
    return where, params


def _add_highlights(db: sqlite3.Connection, hit: dict) -> None:
    hit["highlights"] = [dict(h) for h in db.execute(
        "SELECT start, end, score, reason FROM highlights WHERE clip = ? ORDER BY score DESC, start",
        (hit["clip"],))]


def search(cfg: Config, query: str, *, day: str | None = None, min_quality: str | None = None,
           limit: int = 20, marks: tuple[str, str] = ("[", "]")) -> list[dict]:
    """Best matches first. FTS5 syntax works too: OR, NOT, "exact phrase", title:shark.

    Each hit has `moments`: the time-coded scenes, speech and highlights that match, in clip
    order, and `seek`: where to start playing (just before the first of them). If only the
    clip as a whole matches, seek is its suggested thumbnail time.
    """
    ensure_fresh(cfg)
    where, params = _where(day, min_quality)
    sql = (f"SELECT c.*, snippet(clip_text, -1, ?, ?, '...', 12) AS snippet "
           f"FROM clip_text JOIN clips c ON c.clip = clip_text.clip "
           f"WHERE clip_text MATCH ?{where} ORDER BY bm25(clip_text, {_WEIGHTS}) LIMIT ?")
    with closing(sqlite3.connect(db_path(cfg))) as db:
        db.row_factory = sqlite3.Row
        match = query
        try:
            rows = db.execute(sql, [*marks, match, *params, limit]).fetchall()
        except sqlite3.OperationalError:  # not valid FTS5 syntax: search for the plain words instead
            match = _plain_query(query)
            rows = db.execute(sql, [*marks, match, *params, limit]).fetchall() if match else []
        hits = []
        for row in rows:
            hit = dict(row)
            _add_highlights(db, hit)
            hit["moments"] = [dict(m) for m in db.execute(
                "SELECT m.start, m.end, m.kind, snippet(moment_text, 0, ?, ?, '...', 20) AS text "
                "FROM moment_text JOIN moments m ON m.id = moment_text.rowid "
                "WHERE moment_text MATCH ? AND m.clip = ? ORDER BY m.start, m.kind",
                (*marks, match, hit["clip"]))]
            at = hit["moments"][0]["start"] if hit["moments"] else (hit["thumbnail_time"] or 0)
            hit["seek"] = max(0.0, at - PREROLL) if hit["moments"] else at
            hit["seek_frame"] = _nearest_frame(db, hit["clip"], at)
            hits.append(hit)
    return hits


def browse(cfg: Config, *, day: str | None = None, min_quality: str | None = None) -> list[dict]:
    """Every clip, in shooting order: what a search with no words shows."""
    ensure_fresh(cfg)
    where, params = _where(day, min_quality)
    with closing(sqlite3.connect(db_path(cfg))) as db:
        db.row_factory = sqlite3.Row
        hits = [dict(r) for r in db.execute(
            f"SELECT c.*, NULL AS snippet FROM clips c WHERE 1{where} "
            f"ORDER BY c.day IS NULL, c.shot_at, c.clip", params)]
        for hit in hits:
            _add_highlights(db, hit)
            hit.update(moments=[], seek=0.0, seek_frame=hit["thumbnail"])
    return hits


def days(cfg: Config) -> list[dict]:
    ensure_fresh(cfg)
    with closing(sqlite3.connect(db_path(cfg))) as db:
        return [{"day": d or "undated", "clips": n, "folder": f} for d, n, f in db.execute(
            "SELECT day, count(*), min(folder) FROM clips GROUP BY day ORDER BY day IS NULL, day")]


def clip_details(cfg: Config, clip: str) -> dict | None:
    """Everything known about one clip: the catalog row, all moments and frames, and the raw sidecar."""
    ensure_fresh(cfg)
    with closing(sqlite3.connect(db_path(cfg))) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM clips WHERE clip = ?", (clip,)).fetchone()
        if row is None:
            return None
        details = dict(row)
        _add_highlights(db, details)
        details["moments"] = [dict(m) for m in db.execute(
            "SELECT start, end, kind, text FROM moments WHERE clip = ? ORDER BY start, kind", (clip,))]
        details["frames"] = [dict(f) for f in db.execute(
            "SELECT t, path FROM frames WHERE clip = ? ORDER BY t", (clip,))]
    sidecar = cfg.pipeline_dir / "sidecars" / f"{clip}.json"
    details["sidecar_path"] = str(sidecar)
    details["sidecar"] = json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.exists() else None
    return details


def nearest_frame(cfg: Config, clip: str, t: float) -> str | None:
    if not db_path(cfg).exists():
        return None
    with closing(sqlite3.connect(db_path(cfg))) as db:
        try:
            return _nearest_frame(db, clip, t)
        except sqlite3.OperationalError:  # a catalog from before frames were indexed
            return None


def clip_files(cfg: Config, clip: str) -> dict | None:
    """Just the clip's file paths and length: a quick lookup for serving and editing video."""
    with closing(sqlite3.connect(db_path(cfg))) as db:
        row = db.execute("SELECT original, preview, duration FROM clips WHERE clip = ?", (clip,)).fetchone()
    return {"original": row[0], "preview": row[1], "duration": row[2]} if row else None


def _clock(seconds: float | None) -> str:
    seconds = round(seconds or 0)
    return f"{seconds // 60}:{seconds % 60:02d}"


def print_hits(query: str, hits: list[dict]) -> None:
    if not hits:
        print(f"No clips match {query!r}.")
        return
    print(f"{len(hits)} clips match {query!r}, best first:\n")
    for hit in hits:
        when = (hit["shot_at"] or "undated")[:16].replace("T", " ")
        print(f"{when:<16}  {hit['clip']}  {_clock(hit['duration'])}  {hit['quality'] or '-'}")
        print(f"  {hit['title'] or '(not described yet)'}")
        if hit["snippet"]:
            print(f"  {hit['snippet']}")
        for m in hit["moments"][:3]:
            print(f"  at {_clock(m['start'])} ({m['kind']}): {m['text']}")
        for h in hit["highlights"][:2]:
            print(f"  highlight {_clock(h['start'])}-{_clock(h['end'])} (score {h['score']}): {h['reason']}")
        if hit["original"]:
            print(f"  {hit['original']}")
        else:
            print(f"  {hit['preview'] or '(no local copy)'}  [original only in backup: {hit['cloud_path']}]")
        print()
