r"""End-to-end check of describe on generated clips, with the Claude call stubbed out (no cost, no network).

Run: .venv\Scripts\python.exe tests\test_describe.py   (needs ffmpeg on PATH)
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import describe  # noqa: E402
from footage.config import Config, DescribeConfig  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="describe_test_"))
LIB = HERE / "lib"
DAY = LIB / "2026" / "2026-10-23"
DAY.mkdir(parents=True)


def clip(path: Path, seconds: float, size: str):
    """A silent test clip, so the Whisper model never needs loading."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:d={seconds}:r=30",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4", str(path)], check=True)


clip(DAY / "DJI_20261023105132_0005_D.MP4", 10, "1920x1080")
shutil.copy(DAY / "DJI_20261023105132_0005_D.MP4", DAY / "DJI_20261023105132_0005_D.LRF")
clip(DAY / "DJI_20261023110000_0006_D.MP4", 200, "1080x1920")  # long and vertical, no LRF
(LIB / "2026" / "2026-10-23" / "DJI_20261023120000_0007_D.MP4.partial").write_bytes(b"unfinished")

calls = []


def fake_claude(client, model, effort, content):
    images = [b for b in content if b["type"] == "image"]
    calls.append((model, len(images)))
    return {"title": f"test by {model}", "tags": ["test"], "model": model, "effort": effort, "cost_usd": 0.001}


scene_calls = []


def fake_scenes(client, model, effort, content):
    scene_calls.append(model)
    return {"items": [{"start": 0.0, "end": 3.3, "caption": "test pattern"}], "model": model, "cost_usd": 0.0005}


describe.ask_claude = fake_claude
describe.ask_scenes = fake_scenes
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-never-sent")
cfg = Config("OsmoNano", LIB, 0.8, date(2026, 1, 1), {}, "unused", DescribeConfig(parallel=2))
sidecars = cfg.pipeline_dir / "sidecars"


def step(title, **kw):
    print(f"\n===== {title}")
    code = describe.run(cfg, **kw)
    print(f"-> exit {code}")
    return code


assert step("estimate only", estimate_only=True) == 0
assert not calls and not sidecars.exists(), "estimate called Claude or wrote files"

assert step("bulk pass") == 0
assert sorted(calls) == [("claude-haiku-5-5", 3), ("claude-haiku-5-5", 30)], calls
assert scene_calls == ["claude-haiku-5-5"] * 2, scene_calls
short = json.loads((sidecars / "DJI_20261023105132_0005_D.json").read_text(encoding="utf-8"))
assert short["scenes"]["items"][0]["caption"] == "test pattern"
long = json.loads((sidecars / "DJI_20261023110000_0006_D.json").read_text(encoding="utf-8"))
assert short["probe"]["file"].endswith(".MP4"), "should probe the original, not the LRF"
assert short["shot_at"] == "2026-10-23T10:51:32" and short["folder"] == r"2026\2026-10-23"
assert short["transcript"]["segments"] == [] and short["transcript"]["model"] is None
assert [f["t"] for f in short["frames"]["items"]] == [0.0, 3.3, 6.7], short["frames"]
assert long["frames"]["interval"] == round(200 / 30, 2) and len(long["frames"]["items"]) == 30
frame = cfg.pipeline_dir / "frames" / "DJI_20261023110000_0006_D" / long["frames"]["items"][0]["file"]
w, h = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0",
                       str(frame)], capture_output=True, text=True).stdout.strip().split(",")
assert (int(w), int(h)) == (432, 768), f"vertical frame should fit in 768: got {w}x{h}"

calls.clear()
scene_calls.clear()
assert step("again: nothing to do") == 0 and not calls and not scene_calls

frames_before = os.path.getmtime(frame)
assert step("rich pass adds a second description, reusing frames", rich=True) == 0
assert sorted(m for m, _ in calls) == ["claude-sonnet-5-5"] * 2
assert not scene_calls, "scenes already there, so the rich pass shouldn't redo them"
assert os.path.getmtime(frame) == frames_before, "frames were re-extracted"
long = json.loads((sidecars / "DJI_20261023110000_0006_D.json").read_text(encoding="utf-8"))
assert set(long["descriptions"]) == {"claude-haiku-5-5", "claude-sonnet-5-5"}

calls.clear()
assert step("day filter", day="2026-10-24", force=True) == 0 and not calls


def failing_claude(client, model, effort, content):
    raise describe.DescribeError("simulated refusal")


describe.ask_claude = failing_claude
cfg = replace(cfg, describe=replace(cfg.describe, model="other-model"))
assert step("failures are reported, not silent") == 1
assert "other-model" not in json.loads((sidecars / "DJI_20261023110000_0006_D.json").read_text(encoding="utf-8"))["descriptions"]

shutil.rmtree(HERE)
print("\nALL CHECKS PASSED")
