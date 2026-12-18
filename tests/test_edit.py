r"""End-to-end check of edit rendering on generated clips and a generated click-track "song". No API calls.

Run: .venv\Scripts\python.exe tests\test_edit.py   (needs ffmpeg on PATH and an NVIDIA GPU for NVENC)
"""

import json
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

import numpy as np

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import catalog, edit, review  # noqa: E402
from footage.config import Config  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="edit_test_"))
review.EDITS_DIR = HERE / "edits"  # never the real edits folder
cfg = Config("OsmoNano", HERE / "lib", 0.8, date(2026, 1, 1), {}, "gdrive:Footage")
day = cfg.library_root / "2026" / "2026-10-23"
day.mkdir(parents=True)
(cfg.pipeline_dir / "sidecars").mkdir(parents=True)
clips = []
for n, tone in enumerate((440, 660, 880), 1):
    cid = f"DJI_2026102310000{n}_000{n}_D"
    clip = day / f"{cid}.MP4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=8:r=30",
                    "-f", "lavfi", "-i", f"sine=frequency={tone}:duration=8", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(clip)], check=True)
    shutil.copy(clip, clip.with_suffix(".LRF"))
    (cfg.pipeline_dir / "sidecars" / f"{cid}.json").write_text(json.dumps(
        {"clip": cid, "shot_at": f"2026-10-23T10:00:0{n}", "probe": {"duration": 8.0}, "frames": {"items": []},
         "transcript": {"segments": []}, "descriptions": {}}))
    clips.append(cid)
catalog.build(cfg)

# A 12 s "song": a click every 0.5 s (120 BPM), so the beats are known exactly.
song = HERE / "click.wav"
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "aevalsrc=0.8*sin(2*PI*1000*t)*exp(-60*mod(t\\,0.5)):s=48000:d=12", str(song)], check=True)
beats, bpm = edit.beat_times(song)
assert abs(bpm - 120) < 3, bpm

name = "test-edit"
plan = {"name": "Test", "music": str(song), "shots": [
    {"clip": clips[0], "in": 1.0, "out": 5.2, "sound": "ambient", "title": ["Test", "Opening"], "title_style": "opening", "why": "first"},
    {"clip": clips[1], "in": 0.5, "out": 4.0, "sound": "voice", "why": "voice keeps its length"},
    {"clip": clips[2], "in": 2.0, "out": 6.5, "sound": "ambient", "title": ["Day 1", "Somewhere"], "why": "last"},
]}
(review.EDITS_DIR / name).mkdir(parents=True)
(review.EDITS_DIR / name / "plan.json").write_text(json.dumps(plan))

out = edit.render(cfg, name)
assert out == review.video_dir(cfg, name, 1) / "draft.mp4" and out.exists()
assert not (out.parent / "work").exists(), "per-shot files are cleaned up"
rev = review.load(name)
assert rev["number"] == 1 and rev["edit"] == name and rev["status"] == "in review"
assert (review.EDITS_DIR / name / "revisions" / "001" / "plan.json").exists()
timeline = rev["timeline"]
assert [s["n"] for s in timeline] == [1, 2, 3] and timeline[1]["sound"] == "voice"
for shot in timeline[1:]:
    assert min(abs(beats - shot["at"])) < 0.04, f"cut at {shot['at']} isn't on a beat"
assert abs(timeline[-1]["at"] + timeline[-1]["length"] - 12.0) < 0.05, "ends with the song"
probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,width",
                                   "-of", "json", str(out)], capture_output=True, text=True).stdout)["streams"]
durations = {s["codec_type"]: float(s["duration"]) for s in probe}
assert abs(durations["video"] - 12.0) < 0.1 and abs(durations["audio"] - 12.0) < 0.1, durations
assert [s["width"] for s in probe if s["codec_type"] == "video"] == [1280]

mix = edit.decode_audio(out, 8000, 1)[:, 0]
voice = mix[int(timeline[1]["at"] * 8000) + 2000:int((timeline[1]["at"] + timeline[1]["length"]) * 8000) - 2000]
spectrum = np.abs(np.fft.rfft(voice))
freqs = np.fft.rfftfreq(len(voice), 1 / 8000)
assert spectrum[np.argmin(abs(freqs - 660))] > spectrum[np.argmin(abs(freqs - 1000))], "voice shot: its own sound over the music"

review.set_status(name, 1, "ready for revision")
edit.render(cfg, name)
assert review.latest(name) == 2 and review.load(name, 1)["status"] == "revised"

shutil.rmtree(HERE)
print("ALL CHECKS PASSED")
