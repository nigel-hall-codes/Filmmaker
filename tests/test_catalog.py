r"""Check of the catalog and search against hand-written sidecars in a temp folder. No API calls.

Run: .venv\Scripts\python.exe tests\test_catalog.py
"""

import json
import os
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import catalog  # noqa: E402
from footage.config import Config  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="catalog_test_"))
LIB = HERE / "lib"
cfg = Config("OsmoNano", LIB, 0.8, date(2026, 1, 1), {}, "gdrive:Footage")
SIDECARS = cfg.pipeline_dir / "sidecars"


def description(title, tags, quality="ok", highlights=(), summary="", place="unknown"):
    return {"title": title, "summary": summary, "description": summary, "tags": list(tags), "activity": "walking",
            "setting": "outdoors", "location_guess": place, "people": "a family", "quality": quality,
            "quality_notes": "fine", "thumbnail_time": 5.0,
            "highlights": [{"start": s, "end": e, "score": sc, "reason": r} for s, e, sc, r in highlights]}


def sidecar(clip, day, descriptions, transcript=(), folder=None, files=(".MP4", ".LRF"), scenes=()):
    folder = folder or f"2026\\{day}"
    for ext in files:
        (LIB / folder).mkdir(parents=True, exist_ok=True)
        (LIB / folder / f"{clip}{ext}").write_bytes(b"x")
    frames = [{"t": t, "file": f"{t:07.1f}s.jpg"} for t in (0.0, 4.0, 8.0, 32.0)]
    data = {"clip": clip, "shot_at": f"{day}T12:00:00" if day else None, "folder": folder,
            "probe": {"duration": 75.0, "width": 3840, "height": 2160, "fps": 29.97, "bit_depth": 8},
            "frames": {"interval": 4.0, "size": 768, "items": frames},
            "transcript": {"segments": [{"start": s, "end": e, "text": t} for s, e, t in transcript]},
            "descriptions": descriptions}
    if scenes:
        data["scenes"] = {"items": [{"start": s, "end": e, "caption": c} for s, e, c in scenes]}
    SIDECARS.mkdir(parents=True, exist_ok=True)
    (SIDECARS / f"{clip}.json").write_text(json.dumps(data), encoding="utf-8")


H, S = "claude-haiku-5-5", "claude-sonnet-5-5"
sidecar("DJI_A", "2026-10-28", {H: description("Lakeside walk", ["lake", "rainbow"], "good",
                                               [(59, 75, 4, "Rainbow appears over the shore")])},
        scenes=[(0, 4, "Parking lot beside a calm lake"), (4, 8, "A faint rainbow forms over the cliffs")])
sidecar("DJI_B", "2026-10-28", {H: description("Ferry deck", ["ferry"], "ok",
                                               summary="A faint rainbow behind the boat")})
sidecar("DJI_C", "2026-10-24", {H: description("Tunnel (haiku)", ["aquarium"]),
                                S: description("Shark tunnel", ["aquarium", "sharks"], "good",
                                               [(20, 22, 4, "Shark glides under the camera")])},
        transcript=[(12.0, 14.0, "Look at the kid's face!"), (30.0, 33.0, "we're on top of the world")])
sidecar("DJI_D", "2026-10-25", {H: description("Ice-cream stop", ["ice cream", "dessert"], "poor")},
        files=(".LRF",))  # original deleted locally to free space
sidecar("DJI_E", None, {}, folder="Undated")  # prepared but never described


def clips(query, **kw):
    return [h["clip"] for h in catalog.search(cfg, query, **kw)]


assert catalog.ensure_fresh(cfg) is True, "first search should build the catalog"
assert catalog.ensure_fresh(cfg) is False, "nothing changed, so no rebuild"

assert clips("rainbows") == ["DJI_A", "DJI_B"], "stemming, and a tag/title match should rank first"
assert clips("shark") == ["DJI_C"], "should use the Sonnet description over Haiku's"
assert clips("shark OR ferry") == ["DJI_C", "DJI_B"] or clips("shark OR ferry") == ["DJI_B", "DJI_C"]
assert clips('"top of the world"') == ["DJI_C"], "transcripts are searchable"
assert clips("kid's") == ["DJI_C"], "apostrophe falls back to plain words"
assert clips("ice-cream") == ["DJI_D"], "hyphen falls back to a phrase"
assert clips("shark OR") == ["DJI_C"], "dangling operator is dropped"
assert clips('"') == [] and clips("zzqx") == []
assert clips("rainbow", day="2026-10-24") == []
assert clips("rainbow", day="2026-10") == ["DJI_A", "DJI_B"], "day filter takes a month too"
assert clips("rainbow", min_quality="good") == ["DJI_A"]

# Where playback starts: a second before the first matching moment, in clip order.
rainbow = catalog.search(cfg, "rainbow")[0]
assert [(m["kind"], m["start"]) for m in rainbow["moments"]] == [("scene", 4), ("highlight", 59)], rainbow["moments"]
assert rainbow["seek"] == 3.0 and rainbow["seek_frame"].endswith("00004.0s.jpg")
world = catalog.search(cfg, '"top of the world"')[0]
assert [(m["kind"], m["start"]) for m in world["moments"]] == [("speech", 30.0)] and world["seek"] == 29.0
assert world["seek_frame"].endswith("00032.0s.jpg"), "frame nearest the match, for the result thumbnail"
lake_only = catalog.search(cfg, "lake")[0]
assert lake_only["clip"] == "DJI_A" and lake_only["moments"][0]["start"] == 0 and lake_only["seek"] == 0
tagged = catalog.search(cfg, "dessert")[0]
assert tagged["moments"] == [] and tagged["seek"] == 5.0, "no timed match: start at the suggested thumbnail"
browse = catalog.browse(cfg)
assert [h["clip"] for h in browse] == ["DJI_C", "DJI_D", "DJI_A", "DJI_B", "DJI_E"], "shooting order, undated last"
assert [d["day"] for d in catalog.days(cfg)] == ["2026-10-24", "2026-10-25", "2026-10-28", "undated"]
assert [h["clip"] for h in catalog.browse(cfg, day="undated")] == ["DJI_E"]
details = catalog.clip_details(cfg, "DJI_A")
assert len(details["moments"]) == 3 and len(details["frames"]) == 4 and details["sidecar"]["clip"] == "DJI_A"

hit = catalog.search(cfg, "shark")[0]
assert hit["model"] == S and hit["title"] == "Shark tunnel"
assert hit["highlights"][0]["reason"] == "Shark glides under the camera"
assert hit["thumbnail"].endswith(r"frames\DJI_C\00004.0s.jpg"), hit["thumbnail"]
assert hit["original"].endswith(r"2026\2026-10-24\DJI_C.MP4")
deleted = catalog.search(cfg, "dessert")[0]
assert deleted["original"] is None and deleted["preview"].endswith("DJI_D.LRF")
assert deleted["cloud_path"] == "gdrive:Footage/2026/2026-10-25/DJI_D.MP4"

# Folder renamed in Explorer after describe ran: rebuilding finds the clip in its new place.
os.rename(LIB / "2026" / "2026-10-28", LIB / "2026" / "2026-10-28 Sea to Sky")
counts = catalog.build(cfg)
assert counts == {"clips": 5, "described": 4, "highlights": 2, "moments": 6, "days": 3, "local_originals": 4}, counts
assert catalog.search(cfg, "lakeside")[0]["original"].endswith(r"2026-10-28 Sea to Sky\DJI_A.MP4")

# A new or changed sidecar triggers a rebuild on the next search.
time.sleep(0.05)
sidecar("DJI_F", "2026-10-27", {H: description("Arcade games", ["arcade"])})
assert clips("arcade") == ["DJI_F"]
catalog.print_hits("rainbow", catalog.search(cfg, "rainbow"))

shutil.rmtree(HERE)
print("ALL CHECKS PASSED")
