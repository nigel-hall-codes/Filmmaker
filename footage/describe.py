"""AI descriptions: frames + a local speech transcript go to Claude, which returns a JSON sidecar per clip.

Frames and audio come from the .LRF preview (720p H.264, quick to decode) when there is one.
Sidecars go in <library>\\_pipeline\\sidecars and frames in <library>\\_pipeline\\frames:
derived data, kept apart from the originals.

`--local` sends the same frames and transcript to a vision model run by Ollama on this PC instead,
for comparing against Claude. Its results sit alongside Claude's (descriptions[<model>] and
scenes_by_model[<model>]), so the catalog and the app keep using Claude's until we switch.
"""

import base64
import glob
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import anthropic
import numpy as np
from pydantic import BaseModel, Field, ValidationError

from . import dates, names
from .config import Config, DescribeConfig

# $ per million tokens (input, output), from Anthropic's price list as of 2026-10.
PRICES = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.00, 10.00)}
# Server-side refusal fallback. Haiku 5.5 has none, so it only goes on these.
FALLBACK_MODELS = {"claude-sonnet-5-5"}
MIN_FRAMES = 3
SAMPLE_RATE = 16000
STOP_AFTER_FAILURES = 5  # in a row: usually a bad key, no credit, or no network

SYSTEM = """You catalog personal footage from a DJI Osmo Nano, a small wearable action camera. \
For each clip you get frames sampled at known times, a speech transcript from local Whisper \
(it can mishear things, and it may be empty), and the recording details.

Describe what is actually visible and audible. Don't invent names, places or events. When you \
guess, such as a location or an activity, say how sure you are. Times are in seconds from the \
start of the clip.

Highlights are moments worth using in an edit: something happens, a great view, a laugh, a \
reveal. Return no highlights if nothing stands out. Judge quality on the footage itself: shake, \
blur, exposure, an obstructed lens, or a recording that looks accidental."""


class Highlight(BaseModel):
    start: float = Field(description="Seconds from the start of the clip")
    end: float = Field(description="Seconds from the start of the clip")
    score: int = Field(description="1 (mildly interesting) to 5 (best of the trip)")
    reason: str = Field(description="What happens, in a few words")


class Description(BaseModel):
    title: str = Field(description="3 to 8 words, like a file title")
    summary: str = Field(description="One or two sentences")
    description: str = Field(description="A paragraph: what happens, in order")
    tags: list[str] = Field(description="5 to 15 lowercase search tags: places, things, activities, mood")
    activity: str = Field(description="Main activity, e.g. hiking, driving, eating, sightseeing")
    setting: str = Field(description="Indoors or outdoors, type of place, weather, time of day")
    location_guess: str = Field(description="Best guess at the place, with how sure you are, or 'unknown'")
    people: str = Field(description="How many people appear and what they do. Don't try to identify anyone.")
    quality: Literal["good", "ok", "poor", "unusable"]
    quality_notes: str = Field(description="Shake, blur, exposure, framing, audio; or 'fine'")
    highlights: list[Highlight]
    thumbnail_time: float = Field(description="Seconds: the single best frame to represent the clip")


class Scene(BaseModel):
    start: float = Field(description="Seconds from the start of the clip")
    end: float = Field(description="Seconds: where the next scene starts, or the end of the clip")
    caption: str = Field(description="8 to 25 words: what is visible and happening, and anything notable said")


class Scenes(BaseModel):
    scenes: list[Scene]


SCENES_REQUEST = """Instead of a summary, go through the clip moment by moment: one scene per frame, \
or per run of frames that show the same thing, covering the whole clip in order. Name the specific \
things someone might search for later: animals, objects, places, signs, food, vehicles, weather, \
actions, and who is talking about what."""


class DescribeError(Exception):
    pass


@dataclass
class Clip:
    stem: str              # the clip ID (camera name), whatever the files are called now
    folder: Path
    preview: Path          # .LRF if there, else the .MP4: used for frames and audio
    original: Path | None  # .MP4, probed for the real resolution. None once deleted locally.


def find_clips(cfg: Config) -> list[Clip]:
    files: dict[str, dict[str, Path]] = {}
    for path in cfg.library_root.rglob("*"):
        ext = path.suffix.upper()
        if ext in (".MP4", ".LRF") and cfg.pipeline_dir not in path.parents and path.is_file():
            files.setdefault(names.clip_id(path.stem), {})[ext] = path
    clips = []
    for stem, by_ext in sorted(files.items()):
        preview = by_ext.get(".LRF") or by_ext[".MP4"]
        clips.append(Clip(stem, preview.parent, preview, by_ext.get(".MP4")))
    return clips


def _tool(name: str) -> str:
    exe = shutil.which(name)
    if exe is None:
        raise DescribeError(f"{name} isn't on PATH. In a terminal opened before it was installed, run: "
                            "$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User')")
    return exe


def probe(path: Path) -> dict:
    out = subprocess.run(
        [_tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-of", "json", "-show_entries",
         "stream=codec_name,width,height,avg_frame_rate,pix_fmt,color_transfer,color_primaries:format=duration",
         str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    info = json.loads(out)
    stream = info["streams"][0]
    num, _, den = stream.get("avg_frame_rate", "0/0").partition("/")
    pix_fmt = stream.get("pix_fmt", "")
    return {
        "file": path.name,
        "duration": round(float(info["format"]["duration"]), 2),
        "width": stream.get("width"),
        "height": stream.get("height"),
        "fps": round(int(num) / int(den), 3) if int(den or 0) else None,
        "codec": stream.get("codec_name"),
        "pix_fmt": pix_fmt,
        "bit_depth": 10 if "10" in pix_fmt else 8,  # D-Log M is 10-bit only; 8-bit means normal colour
        "color_transfer": stream.get("color_transfer"),
        "color_primaries": stream.get("color_primaries"),
    }


def frame_interval(duration: float, d: DescribeConfig) -> float:
    interval = max(d.frame_interval, duration / d.max_frames)
    return min(interval, duration / MIN_FRAMES)


def extract_frames(src: Path, out_dir: Path, duration: float, d: DescribeConfig) -> dict:
    interval = frame_interval(duration, d)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.jpg"):
        old.unlink()
    subprocess.run(
        [_tool("ffmpeg"), "-v", "error", "-i", str(src), "-vf",
         f"fps={1 / interval:.6f},scale={d.frame_size}:{d.frame_size}:force_original_aspect_ratio=decrease",
         "-q:v", "4", str(out_dir / "%04d.jpg")],
        check=True,
    )
    items = []
    for n, path in enumerate(sorted(out_dir.glob("*.jpg"))):
        t = round(n * interval, 1)  # the fps filter emits frame n at n * interval
        if t >= duration or len(items) >= d.max_frames:
            path.unlink()
            continue
        named = path.with_name(f"{t:07.1f}s.jpg")
        path.rename(named)
        items.append({"t": t, "file": named.name})
    return {"interval": round(interval, 2), "size": d.frame_size, "items": items}


def _decode_audio(src: Path) -> np.ndarray | None:
    """16 kHz mono samples. ffmpeg rather than PyAV: faster-whisper 1.2.1 breaks on PyAV 19."""
    result = subprocess.run(
        [_tool("ffmpeg"), "-v", "error", "-i", str(src), "-map", "0:a:0?", "-vn", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"],
        capture_output=True,
    )
    if result.returncode or not result.stdout:
        return None
    return np.frombuffer(result.stdout, np.float32)


def _add_nvidia_dll_dirs() -> None:
    """ctranslate2 needs cublas64_12.dll, which pip's nvidia-cublas-cu12 puts where Windows won't look."""
    for d in glob.glob(os.path.join(sysconfig.get_paths()["purelib"], "nvidia", "*", "bin")):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]


class Transcriber:
    """faster-whisper, loaded on first use: on the GPU if it works, otherwise a smaller model on the CPU."""

    def __init__(self, model_name: str):
        self.model_name = model_name
        self._model = None

    def _load(self) -> None:
        _add_nvidia_dll_dirs()
        from faster_whisper import WhisperModel  # slow import, so only when there's audio to do

        try:
            model = WhisperModel(self.model_name, device="cuda", compute_type="float16")
            list(model.transcribe(np.zeros(SAMPLE_RATE, np.float32))[0])  # CUDA libraries load on first use
        except Exception as e:  # missing driver, DLL or GPU: any of these means use the CPU
            print(f"warning: GPU transcription isn't working ({e}). Using the 'small' model on the CPU, "
                  "which is slower.", file=sys.stderr)
            self.model_name = "small"
            model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        self._model = model

    def transcribe(self, src: Path) -> dict:
        audio = _decode_audio(src)
        if audio is None or audio.size < SAMPLE_RATE // 2:
            return {"model": None, "language": None, "segments": []}
        if self._model is None:
            self._load()
        segments, info = self._model.transcribe(audio, vad_filter=True, condition_on_previous_text=False)
        kept = [{"start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()}
                for s in segments if s.no_speech_prob < 0.6 and s.text.strip()]
        return {"model": self.model_name, "language": info.language if kept else None, "segments": kept}


def _prompt(sidecar: dict, frames_dir: Path, max_frames: int | None = None) -> list[dict]:
    """The request content. max_frames: send at most this many of the frames, evenly spread.
    (Ollama spends about 1,040 tokens on a frame whatever its size, so a local model gets fewer.)"""
    p, frames, transcript = sidecar["probe"], sidecar["frames"], sidecar["transcript"]
    items, interval = frames["items"], frames["interval"]
    if max_frames and len(items) > max_frames:
        step = (len(items) - 1) / (max_frames - 1)
        items = [items[round(i * step)] for i in range(max_frames)]
        interval = round(interval * step, 1)
    when = sidecar["shot_at"] or "at an unknown time (the camera clock wasn't set)"
    content = [{"type": "text", "text": (
        f"Clip {sidecar['clip']}, recorded {when}, {p['duration']:.0f} s long, "
        f"{p['width']}x{p['height']} at {p['fps']} fps. "
        f"{len(items)} frames follow, one every {interval} s.")}]
    for frame in items:
        data = base64.standard_b64encode((frames_dir / frame["file"]).read_bytes()).decode("ascii")
        content.append({"type": "text", "text": f"Frame at {frame['t']:.1f} s:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}})
    if transcript["segments"]:
        lines = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f} s] {s['text']}" for s in transcript["segments"])
        content.append({"type": "text", "text": f"Speech transcript (language: {transcript['language']}):\n{lines}"})
    else:
        content.append({"type": "text", "text": "No speech was detected."})
    return content


def _ask(client: anthropic.Anthropic, model: str, effort: str, content: list[dict],
         output_format: type[BaseModel]) -> tuple[BaseModel, dict]:
    """One structured request. Returns the parsed reply and a record of what it took."""
    fallback = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"} if model in FALLBACK_MODELS else {}
    response = client.beta.messages.parse(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        output_config={"effort": effort},
        output_format=output_format,
        messages=[{"role": "user", "content": content}],
        **fallback,
    )
    if response.stop_reason == "refusal":
        category = response.stop_details.category if response.stop_details else None
        raise DescribeError(f"{model} declined to describe it (category: {category})")
    if response.parsed_output is None:
        raise DescribeError(f"nothing came back (stop reason: {response.stop_reason})")
    usage = response.usage
    price_in, price_out = PRICES.get(model, (0, 0))
    cost = (usage.input_tokens * price_in + usage.output_tokens * price_out) / 1e6
    return response.parsed_output, {
        "model": response.model,  # differs from the requested model if a fallback answered
        "effort": effort,
        "described_at": datetime.now().isoformat(timespec="seconds"),
        "usage": {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens},
        "cost_usd": round(cost, 5),
    }


def ask_claude(client: anthropic.Anthropic, model: str, effort: str, content: list[dict]) -> dict:
    """The clip as a whole: title, description, tags, highlights..."""
    parsed, meta = _ask(client, model, effort, content, Description)
    return {**parsed.model_dump(), **meta}


def ask_scenes(client: anthropic.Anthropic, model: str, effort: str, content: list[dict]) -> dict:
    """Time-coded captions, so a search can start playback where the thing it found happens."""
    parsed, meta = _ask(client, model, effort, [*content, {"type": "text", "text": SCENES_REQUEST}], Scenes)
    return {"items": [s.model_dump() for s in parsed.scenes], **meta}


def _flatten(content: list[dict]) -> tuple[str, list[str]]:
    """Claude-style content blocks as one prompt plus a list of images, for Ollama. Ollama puts a
    message's images ahead of its text, so each frame's label goes in a numbered list instead."""
    texts, images, labels, list_at = [], [], [], None
    for i, block in enumerate(content):
        if block["type"] == "image":
            images.append(block["source"]["data"])
            label = texts.pop() if i and content[i - 1]["type"] == "text" else f"Image {len(images)}"
            labels.append(label.strip().rstrip(":"))
            list_at = len(texts) if list_at is None else list_at
        else:
            texts.append(block["text"])
    if images:
        order = "; ".join(f"{n}) {label}" for n, label in enumerate(labels, 1))
        texts.insert(list_at, f"The {len(images)} attached images are those frames, in this order: {order}.")
    return "\n\n".join(texts), images


def _inline_refs(schema: dict) -> dict:
    """Pydantic's JSON schema with its $defs written out in place, for Ollama's structured output."""
    defs = schema.get("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


class LocalModel:
    """A vision model served by Ollama on this PC: no cost, and nothing leaves the machine."""

    def __init__(self, url: str, model: str, context: int):
        self.url, self.model, self.context = url.rstrip("/"), model, context
        self.thinks = False

    def _post(self, path: str, body: dict, timeout: float) -> dict:
        request = urllib.request.Request(self.url + path, json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("error", detail)
            except ValueError:
                pass
            raise DescribeError(f"Ollama said {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            raise DescribeError(f"Ollama isn't answering at {self.url} ({getattr(e, 'reason', e)}). "
                                "Start the Ollama app, or run: ollama serve") from None

    def check(self) -> None:
        """Fail early if Ollama isn't running, the model isn't downloaded, or it can't see images."""
        try:
            info = self._post("/api/show", {"model": self.model}, 60)
        except DescribeError as e:
            if "404" in str(e):
                raise DescribeError(f"{self.model} isn't downloaded. Run: ollama pull {self.model}") from None
            raise
        capabilities = info.get("capabilities", [])
        if "vision" not in capabilities:
            raise DescribeError(f"{self.model} can't see images (it can do: {', '.join(capabilities)}). "
                                "Pick a vision model, e.g. qwen3-vl:8b")
        self.thinks = "thinking" in capabilities

    def ask(self, content: list[dict], output_format: type[BaseModel]) -> tuple[BaseModel, dict]:
        prompt, images = _flatten(content)
        schema = _inline_refs(output_format.model_json_schema())
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "images": images,
                 "content": f"{prompt}\n\nReply with JSON that matches this schema:\n{json.dumps(schema)}"},
            ],
            "format": schema,
            "stream": False,
            "options": {"num_ctx": self.context, "temperature": 0.2, "num_predict": 8192},
        }
        if self.thinks:
            body["think"] = False  # like Haiku at low effort: answer directly
        started = time.monotonic()
        reply = self._post("/api/chat", body, timeout=900)
        seconds = time.monotonic() - started
        tokens_in, tokens_out = reply.get("prompt_eval_count", 0), reply.get("eval_count", 0)
        if tokens_in > 0.95 * self.context:  # Ollama cuts an oversized prompt down without saying so
            raise DescribeError(f"the prompt ({tokens_in} tokens) didn't fit in {self.context}. "
                                "Raise local_context in config.toml, or lower max_frames.")
        if reply.get("done_reason") == "length":
            raise DescribeError(f"the reply was cut off after {tokens_out} tokens")
        try:
            parsed = output_format.model_validate_json(reply["message"]["content"])
        except ValidationError as e:
            raise DescribeError(f"{self.model} sent back JSON that doesn't fit the schema "
                                f"({e.error_count()} problems, e.g. {e.errors()[0]['msg']})") from None
        return parsed, {
            "model": self.model,
            "backend": "ollama",
            "described_at": datetime.now().isoformat(timespec="seconds"),
            "seconds": round(seconds, 1),
            # Ollama reuses the cached prompt prefix, so the scenes request often counts fewer input tokens
            "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out},
            "cost_usd": 0.0,
        }


def ask_local(local: LocalModel, content: list[dict]) -> dict:
    """ask_claude, but on the local model."""
    parsed, meta = local.ask(content, Description)
    return {**parsed.model_dump(), **meta}


def ask_local_scenes(local: LocalModel, content: list[dict]) -> dict:
    """ask_scenes, but on the local model."""
    parsed, meta = local.ask([*content, {"type": "text", "text": SCENES_REQUEST}], Scenes)
    return {"items": [s.model_dump() for s in parsed.scenes], **meta}


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def prepare(cfg: Config, clip: Clip, transcriber: Transcriber, force: bool) -> dict:
    """Probe, frames and transcript, reusing them from an earlier run unless forced."""
    sidecar = _read_json(cfg.pipeline_dir / "sidecars" / f"{clip.stem}.json")
    frames_dir = cfg.pipeline_dir / "frames" / clip.stem
    reusable = (not force and {"probe", "frames", "transcript"} <= sidecar.keys()
                and all((frames_dir / f["file"]).exists() for f in sidecar["frames"]["items"]))
    if not reusable:
        shot_at = dates.from_filename(clip.stem)
        sidecar = {
            "clip": clip.stem,
            "shot_at": shot_at.isoformat() if dates.is_plausible(shot_at, cfg.earliest_valid_date) else None,
            "probe": probe(clip.original or clip.preview),
            "descriptions": sidecar.get("descriptions", {}),
        }
        sidecar["frames"] = extract_frames(clip.preview, frames_dir, sidecar["probe"]["duration"], cfg.describe)
        sidecar["transcript"] = transcriber.transcribe(clip.preview)
    sidecar["folder"] = str(clip.folder.relative_to(cfg.library_root))
    _write_json(cfg.pipeline_dir / "sidecars" / f"{clip.stem}.json", sidecar)  # kept even if Claude fails
    return sidecar


def estimate(cfg: Config, jobs: list[tuple["Clip", bool, bool]], model: str, local: bool = False) -> str:
    """Rough cost from frame counts. Token counts per frame follow Anthropic's width x height / 750.

    jobs: (clip, needs a description, needs scenes). Each is one request with the same frames.
    """
    d = cfg.describe
    per_frame = d.frame_size * (d.frame_size * 9 / 16) / 750 + 10  # landscape 16:9, plus its time label
    # Prompt + transcript in; JSON + thinking out. Haiku at low effort measured ~1,700 in / ~650 out
    # per description (2026-10-31); Sonnet at medium and scene lists are guesses until measured.
    text_in, out = 1700, (800 if model == d.model else 3000)
    tokens_in = tokens_out = frames = requests = 0
    for clip, description, scenes in jobs:
        sidecar = _read_json(cfg.pipeline_dir / "sidecars" / f"{clip.stem}.json")
        duration = sidecar["probe"]["duration"] if "probe" in sidecar else probe(clip.preview)["duration"]
        n = min(d.max_frames, int(duration / frame_interval(duration, d)) + 1)
        frames += n
        for wanted in (description, scenes):
            if wanted:
                requests += 1
                tokens_in += n * per_frame + text_in
                tokens_out += out
    if local:
        return f"{len(jobs)} clips, {frames} frames, {requests} requests on {model}, run by Ollama on this PC: no cost."
    price_in, price_out = PRICES.get(model, (0, 0))
    cost = (tokens_in * price_in + tokens_out * price_out) / 1e6
    return (f"{len(jobs)} clips, {frames} frames, {requests} requests: about {tokens_in / 1e3:,.0f}k input "
            f"and {tokens_out / 1e3:,.0f}k output tokens on {model}, roughly ${cost:.2f}. "
            "The actual cost is shown as it runs.")


def local_scenes(sidecar: dict, model: str) -> dict | None:
    """A local model's scene captions. They're kept apart from sidecar["scenes"], which the catalog reads."""
    return sidecar.get("scenes_by_model", {}).get(model)


def run(cfg: Config, *, rich: bool = False, local: str | None = None, force: bool = False,
        day: str | None = None, limit: int | None = None, estimate_only: bool = False) -> int:
    """Describe clips that lack a description from this model, or scene captions. Returns the exit code.

    local: an Ollama model name ("" for local_model in config.toml) to describe with instead of Claude.
    """
    d = cfg.describe
    if local is not None:
        model, effort = local or d.local_model, None
    else:
        model, effort = (d.rich_model, d.rich_effort) if rich else (d.model, d.effort)
    sidecars = cfg.pipeline_dir / "sidecars"
    clips = find_clips(cfg)
    if day:
        clips = [c for c in clips if c.folder.name.startswith(day)]
    jobs = []
    for c in clips:
        sidecar = _read_json(sidecars / f"{c.stem}.json")
        needs_description = force or model not in sidecar.get("descriptions", {})
        has_scenes = local_scenes(sidecar, model) if local is not None else sidecar.get("scenes")
        needs_scenes = force or has_scenes is None
        if needs_description or needs_scenes:
            jobs.append((c, needs_description, needs_scenes))
    print(f"{len(clips)} clips: {sum(j[1] for j in jobs)} need a description from {model}, "
          f"{sum(j[2] for j in jobs)} need scene captions.")
    if limit is not None:
        jobs = jobs[:limit]
    if not jobs:
        print("Nothing to describe.")
        return 0
    print(estimate(cfg, jobs, model, local is not None))
    if estimate_only:
        return 0
    if local is not None:
        llm = LocalModel(d.ollama_url, model, d.local_context)
        llm.check()
        parallel = 1  # one GPU: Ollama would only queue them

        def ask_description(content):
            return ask_local(llm, content)

        def ask_scene_list(content):
            return ask_local_scenes(llm, content)
    else:
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            raise DescribeError("no Anthropic API key. Put a line ANTHROPIC_API_KEY=sk-ant-... in .env in the project folder.")
        client = anthropic.Anthropic(max_retries=8)  # rate limits on a new account: back off and retry
        parallel = d.parallel

        def ask_description(content):
            return ask_claude(client, model, effort, content)

        def ask_scene_list(content):
            return ask_scenes(client, model, effort, content)

    transcriber = Transcriber(d.whisper_model)
    lock = threading.Lock()
    in_flight = threading.BoundedSemaphore(parallel * 2)  # caps frames held in memory
    totals = {"done": 0, "failed": 0, "in_a_row": 0, "cost": 0.0, "seconds": 0.0}
    width = len(str(len(jobs)))

    def describe_one(n: int, clip: Clip, sidecar: dict, needs_description: bool, needs_scenes: bool) -> None:
        cost = seconds = 0.0
        try:
            content = _prompt(sidecar, cfg.pipeline_dir / "frames" / clip.stem,
                              d.local_max_frames if local is not None else None)
            if needs_description:
                result = ask_description(content)
                sidecar["descriptions"][model] = result
                cost += result["cost_usd"]
                seconds += result.get("seconds", 0)
                _write_json(sidecars / f"{clip.stem}.json", sidecar)
            if needs_scenes:
                scene_list = ask_scene_list(content)
                if local is not None:
                    sidecar.setdefault("scenes_by_model", {})[model] = scene_list
                else:
                    sidecar["scenes"] = scene_list
                cost += scene_list["cost_usd"]
                seconds += scene_list.get("seconds", 0)
                _write_json(sidecars / f"{clip.stem}.json", sidecar)
            title = sidecar["descriptions"].get(model, {}).get("title", "")
            scenes = f"  {len(scene_list['items'])} scenes" if needs_scenes else ""
            spent = f"{seconds:.0f} s" if local is not None else f"${cost:.4f}"
            line, ok = f"{title!r}{scenes}  {spent}", True
        except anthropic.APIStatusError as e:
            error = e.body.get("error", {}) if isinstance(e.body, dict) else {}
            line, ok = f"FAILED: {e.status_code} {error.get('message', e.message)}", False
        except Exception as e:  # anything else too, so no clip fails silently inside a worker thread
            line, ok = f"FAILED: {e}", False
        finally:
            in_flight.release()
        with lock:
            totals["done" if ok else "failed"] += 1
            totals["in_a_row"] = 0 if ok else totals["in_a_row"] + 1
            totals["cost"] += cost  # what a half-finished clip spent counts too
            totals["seconds"] += seconds
            print(f"[{n:>{width}}/{len(jobs)}] {clip.folder.name[:10]:<10}  {clip.stem}  {line}", flush=True)

    executor = ThreadPoolExecutor(parallel)
    try:
        for n, (clip, needs_description, needs_scenes) in enumerate(jobs, 1):
            if totals["in_a_row"] >= STOP_AFTER_FAILURES:
                print(f"Stopping: the last {STOP_AFTER_FAILURES} clips all failed (see above).")
                break
            in_flight.acquire()
            try:
                sidecar = prepare(cfg, clip, transcriber, force)
            except (subprocess.CalledProcessError, OSError, KeyError, ValueError) as e:
                in_flight.release()
                with lock:
                    totals["failed"] += 1
                print(f"[{n:>{width}}/{len(jobs)}] {clip.stem}  FAILED preparing frames/audio: {e}")
                continue
            executor.submit(describe_one, n, clip, sidecar, needs_description, needs_scenes)
        executor.shutdown(wait=True)
    except KeyboardInterrupt:
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    spent = (f"in {totals['seconds'] / 60:.1f} min of model time" if local is not None
             else f"for ${totals['cost']:.2f}")
    print(f"\nDone {totals['done']} clips with {model} {spent}. "
          f"{totals['failed']} failed. Sidecars are in {sidecars}")
    if totals["failed"]:
        print("Run describe again to retry the failed ones; finished clips are skipped.")
    return 1 if totals["failed"] else 0
