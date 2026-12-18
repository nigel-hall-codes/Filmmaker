"""Automatic edits: a plan of shots, cut to the beat of a song and rendered with ffmpeg.

A plan is edits/<name>/plan.json (review.py describes the folder):

    {"name": "Beach Trip 2026",
     "music": "music/your-song.mp3",
     "shots": [{"clip": "DJI_..._0011_D", "in": 0.0, "out": 4.5, "sound": "ambient",
                "title": ["Beach Trip", "July 2026"], "title_style": "opening", "why": "..."}]}

"sound" is "voice" for shots where what's said matters: their own sound plays up front and the
music dips under it, and their length is kept. "ambient" shots keep their sound quietly under the
music, and get stretched or squeezed a little so the whole edit is exactly as long as the song.
Then every cut is moved to the nearest beat. Draft renders come from the 720p .LRF previews
(quick); final renders from the 4K originals.
"""

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import catalog, review
from .config import PROJECT_DIR, Config

FPS = 30000 / 1001  # the camera's 29.97; the few 59.94 fps clips are conformed to it
SR = 48000
FONTS = {"bold": Path(r"C:\Windows\Fonts\seguisb.ttf"), "regular": Path(r"C:\Windows\Fonts\segoeui.ttf"),
         "serif": Path(r"C:\Windows\Fonts\georgiaz.ttf")}  # Georgia bold italic, for the "poster" title
SIZES = {"draft": (1280, 720), "1080p": (1920, 1080), "4k": (3840, 2160)}
SPEECH_RMS = 0.1      # voices are levelled to about -20 dBFS
AMBIENT = 0.15        # "ambient" shots' own sound, relative to a voice
DUCK = 0.22           # music level while someone talks
DUCK_IN, DUCK_OUT = 0.35, 0.6  # seconds for the music to dip before a voice shot, and come back after


class EditError(Exception):
    pass


@dataclass
class Shot:
    clip: str
    start: float          # in the source clip, seconds
    end: float
    sound: str
    title: list[str]
    title_style: str
    source: Path
    clip_duration: float
    why: str = ""
    at: float = 0.0       # where it starts in the edit
    fill: float | None = None  # crop to fill the frame instead of adding bars: 0 keeps the top, 1 the bottom
    brighten: float = 0.0  # 0-1: lift the shadows and midtones of a dark shot, keeping black black
    speed: float = 1.0    # 0.5 = half speed. in/out still give the on-screen length; the source plays slower from `in`

    @property
    def length(self) -> float:
        return self.end - self.start


def _run(args: list, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(args, capture_output=True, **kwargs)
    if result.returncode:
        raise EditError(f"{Path(args[0]).name} failed: {result.stderr.decode(errors='replace')[-800:]}")
    return result


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise EditError("ffmpeg isn't on PATH. In a terminal opened before it was installed, run: "
                        "$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User')")
    return exe


def _has_audio(path: Path) -> bool:
    """False for clips with no sound track at all (the DJI O4 drone records none)."""
    probe = shutil.which("ffprobe") or str(Path(_ffmpeg()).with_name("ffprobe.exe"))
    out = _run([probe, "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0",
                str(path)]).stdout
    return bool(out.strip())


def decode_audio(path: Path, sr: int = SR, channels: int = 2) -> np.ndarray:
    raw = _run([_ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", str(channels),
                "-ar", str(sr), "-f", "f32le", "-"]).stdout
    return np.frombuffer(raw, np.float32).reshape(-1, channels).copy()


def beat_times(music: Path) -> tuple[np.ndarray, float]:
    """Beats of a song, in seconds, and its tempo (BPM): spectral-flux onsets, tempo from their
    autocorrelation, then Ellis's dynamic-programming beat tracker."""
    sr, n_fft, hop = 22050, 2048, 512
    y = decode_audio(music, sr, 1)[:, 0]
    window = np.hanning(n_fft).astype(np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(y, n_fft)[::hop]
    mag = np.concatenate([  # in chunks, as float32: about 33 MB for a 3-minute song
        np.log1p(10 * np.abs(np.fft.rfft(frames[i:i + 1024] * window, axis=1))).astype(np.float32)
        for i in range(0, len(frames), 1024)])
    flux = np.concatenate([[0], np.maximum(0, np.diff(mag, axis=0)).sum(axis=1)])
    fps = sr / hop
    local = np.convolve(flux, np.ones(int(fps)) / int(fps), mode="same")
    onset = np.maximum(0, flux - local)
    onset /= onset.std() or 1
    ac = np.correlate(onset, onset, "full")[len(onset) - 1:]
    lags = np.arange(int(fps * 60 / 180), int(fps * 60 / 60))
    bpm = 60 * fps / lags
    weight = np.exp(-0.5 * (np.log2(bpm / 120) / 0.9) ** 2)  # prefer tempos near 120
    period = int(lags[np.argmax(ac[lags] * weight)])
    score, back = onset.astype(np.float64).copy(), np.full(len(onset), -1)
    for t in range(period // 2, len(onset)):
        prev = np.arange(max(0, t - 2 * period), t - period // 2)
        if len(prev) == 0:
            continue
        candidates = score[prev] - 100 * np.log((t - prev) / period) ** 2
        best = int(np.argmax(candidates))
        score[t] += candidates[best]
        back[t] = prev[best]
    t = int(np.argmax(score[-period:])) + len(score) - period
    beats = []
    while t >= 0:
        beats.append(t)
        t = back[t]
    times = (np.array(beats[::-1]) * hop + n_fft / 2) / sr
    return times, 60 * fps / period


def load(cfg: Config, plan_path: Path, final: bool) -> tuple[dict, list[Shot]]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    shots = []
    for i, s in enumerate(plan["shots"]):
        files = catalog.clip_files(cfg, s["clip"])
        if files is None:
            raise EditError(f"shot {i + 1}: clip {s['clip']} isn't in the catalog")
        source = (files["original"] or files["preview"]) if final else (files["preview"] or files["original"])
        if not source:
            raise EditError(f"shot {i + 1}: no file on disk for {s['clip']}")
        if not 0 <= s["in"] < s["out"] <= files["duration"] + 0.05:
            raise EditError(f"shot {i + 1} ({s['clip']}): {s['in']}-{s['out']} isn't inside its "
                            f"{files['duration']:.1f} s")
        shots.append(Shot(s["clip"], s["in"], s["out"], s.get("sound", "ambient"), s.get("title", []),
                          s.get("title_style", "day"), Path(source), files["duration"], s.get("why", ""), fill=s.get("fill"),
                          speed=min(1.0, max(0.5, float(s.get("speed", 1.0)))),
                          brighten=min(1.0, max(0.0, float(s.get("brighten", 0.0))))))
    return plan, shots


def fit(shots: list[Shot], total: float, beats: np.ndarray | None) -> list[str]:
    """Make the shots add up to `total` seconds with cuts on beats. Returns warnings."""
    warnings = []
    voice = sum(s.length for s in shots if s.sound == "voice")
    ambient = sum(s.length for s in shots if s.sound != "voice")
    scale = (total - voice) / ambient
    if not 0.7 <= scale <= 1.4:
        raise EditError(f"the shots add up to {voice + ambient:.1f} s for a {total:.1f} s song: "
                        f"add or remove about {abs(total - voice - ambient):.0f} s of shots")
    lengths = [s.length if s.sound == "voice" else s.length * scale for s in shots]
    period = float(np.median(np.diff(beats))) if beats is not None and len(beats) > 1 else 0
    t = 0.0
    for i, shot in enumerate(shots):
        shot.at = t
        if i == len(shots) - 1:
            cut = total  # the last shot runs to the end of the song
        else:
            cut = t + lengths[i]
            if period:
                beat = float(beats[np.argmin(np.abs(beats - cut))])
                if abs(beat - cut) <= 0.6 * period and beat - t >= 1.2:
                    cut = beat
            cut = round(cut * FPS) / FPS  # whole frames, so sound and picture stay in step
        length = cut - t
        shot.end = shot.start + length
        if shot.end > shot.clip_duration:  # stretched past the clip's end: start earlier instead
            shot.start, shot.end = max(0.0, shot.clip_duration - length), shot.clip_duration
            if shot.end - shot.start < length - 0.05:
                warnings.append(f"shot {i + 1} ({shot.clip}) is {length - (shot.end - shot.start):.1f} s short")
        t = cut
    return warnings


def _alpha(start: float, end: float) -> str:
    return f"if(lt(t,{start}),0,if(lt(t,{start + 0.4}),(t-{start})/0.4,if(lt(t,{end - 0.5}),1,max(0,({end}-t)/0.5))))"


def _titles(shot: Shot, i: int, work: Path, w: int, h: int) -> list[str]:
    if not shot.title:
        return []
    show_until = min(shot.length, 4.0)
    shadow, outline = max(2, h // 240), max(1, h // 720)  # readable over bright skies and walls too
    if shot.title_style == "poster":
        return _poster_title(shot, i, work, h, show_until, shadow)
    filters = []
    for n, line in enumerate(shot.title[:2]):
        (work / f"title_{i:03d}_{n}.txt").write_text(line, encoding="utf-8")
        if shot.title_style == "opening":
            size = int(h * (0.12 if n == 0 else 0.045))
            x, y = "(w-text_w)/2", f"h/2-text_h-{int(h * 0.01)}" if n == 0 else f"h/2+{int(h * 0.03)}"
        else:
            size = int(h * (0.065 if n == 0 else 0.045))
            x, y = str(int(w * 0.055)), f"h-{int(h * 0.21)}" if n == 0 else f"h-{int(h * 0.125)}"
        filters.append(
            f"drawtext=fontfile={'bold' if n == 0 else 'regular'}.ttf:textfile=title_{i:03d}_{n}.txt:"
            f"fontsize={size}:fontcolor=white:x={x}:y={y}:borderw={outline}:bordercolor=black@0.45:"
            f"shadowcolor=black@0.55:shadowx={shadow}:shadowy={shadow}:alpha='{_alpha(0.3 + 0.25 * n, show_until)}'")
    return filters


def _poster_title(shot: Shot, i: int, work: Path, h: int, show_until: float, shadow: int) -> list[str]:
    """A warm serif-italic title that rises into place, a sun-yellow rule, and the second line in
    spaced-out capitals. Meant for a shot with a calm background (sky, trees), not a face."""
    rise = int(h * 0.025)
    parts = [  # (font, text, size, colour, y, delay, rises)
        ("serif", shot.title[0], int(h * 0.145), "0xFFF6E0", int(h * 0.345), 0.3, True),
        ("regular", "—" * 9, int(h * 0.04), "0xFFD23F", int(h * 0.505), 0.7, False),  # em dashes join into a rule
    ]
    if len(shot.title) > 1:
        spaced = "   ".join(" ".join(word) for word in shot.title[1].upper().split())
        parts.append(("regular", spaced, int(h * 0.036), "white", int(h * 0.575), 0.9, False))
    filters = []
    for n, (font, text, size, colour, y, delay, rises) in enumerate(parts):
        (work / f"title_{i:03d}_{n}.txt").write_text(text, encoding="utf-8")
        y_expr = f"{y}+{rise}*max(0,1-(t-{delay})/0.6)" if rises else str(y)
        filters.append(
            f"drawtext=fontfile={font}.ttf:textfile=title_{i:03d}_{n}.txt:fontsize={size}:fontcolor={colour}:"
            f"x=(w-text_w)/2:y='{y_expr}':shadowcolor=black@0.5:shadowx={shadow}:shadowy={shadow}:"
            f"alpha='{_alpha(delay, show_until)}'")
    return filters


def _render_shot(i: int, shot: Shot, n_shots: int, work: Path, w: int, h: int, quality: int) -> Path:
    out = work / f"shot_{i:03d}.mkv"
    if shot.fill is None:
        frame = [f"scale={w}:{h}:force_original_aspect_ratio=decrease", f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"]
    else:  # a 4:3 clip in a 16:9 edit: fill the width and keep the part of the height that matters
        frame = [f"scale={w}:{h}:force_original_aspect_ratio=increase",
                 f"crop={w}:{h}:(iw-ow)/2:(ih-oh)*{min(1.0, max(0.0, shot.fill)):.3f}"]
    if shot.speed == 1.0:
        timing, tempo = [f"fps={FPS}"], ""
    else:  # slow motion: stretch the timestamps, then make the in-between frames by motion estimation.
        # (Blending neighbours instead gives a double image on every other frame. This is slow at 4K:
        # keep slow shots short.)
        timing = [f"setpts=PTS/{shot.speed:.3f}",
                  f"minterpolate=fps={FPS}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"]
        tempo = f"atempo={shot.speed:.3f},"
    # A curve rather than gamma: gamma turns a dark room into grey fog, this keeps the blacks down.
    b = shot.brighten
    light = [f"curves=all='0/0 0.15/{0.15 + 0.27 * b:.3f} 0.5/{0.5 + 0.3 * b:.3f} 1/1'"] if b > 0 else []
    vf = [*frame, "setsar=1", *timing, *light, "format=yuv420p", *_titles(shot, i, work, w, h)]
    # No fade-in from black: the first frame is what shows as the thumbnail when the video is shared.
    if i == n_shots - 1:
        vf.append(f"fade=t=out:st={max(0.0, shot.length - 1.8):.3f}:d=1.8")
    frames = round(shot.length * FPS)
    # Sound padded to exactly the picture's length, so joined shots stay in sync.
    if _has_audio(shot.source):
        silence, sound = [], "0:a:0"
    else:  # no sound track: give the shot silence, so every shot file still has audio to join
        silence, sound = ["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=stereo"], "1:a:0"
    _run([_ffmpeg(), "-y", "-v", "error", "-ss", f"{shot.start:.3f}", "-i", str(shot.source), *silence,
          "-map", "0:v:0", "-map", sound, "-vf", ",".join(vf),
          "-af", f"{tempo}aresample={SR},aformat=channel_layouts=stereo,apad", "-frames:v", str(frames),
          "-t", f"{frames / FPS:.4f}", "-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-cq", str(quality),
          "-b:v", "0", "-c:a", "pcm_s16le", "-ar", str(SR), out.name], cwd=work)
    return out


def _mix(shots: list[Shot], natural: np.ndarray, music: np.ndarray | None, total: float) -> np.ndarray:
    n = int(round(total * SR))
    natural = np.pad(natural[:n], ((0, max(0, n - len(natural))), (0, 0)))
    nat_gain = np.zeros(n, np.float32)
    music_gain = np.ones(n, np.float32)
    ramp = int(0.03 * SR)
    for shot in shots:
        a, b = int(shot.at * SR), min(n, int((shot.at + shot.length) * SR))
        rms = float(np.sqrt(np.mean(natural[a:b] ** 2))) if b > a else 0
        gain = np.clip(SPEECH_RMS / rms, 0.3, 6.0) if rms > 1e-5 else 0.0
        gain *= 1.0 if shot.sound == "voice" else AMBIENT
        envelope = np.full(b - a, gain, np.float32)
        r = min(ramp, (b - a) // 2)
        if r:
            envelope[:r] *= np.linspace(0, 1, r)
            envelope[-r:] *= np.linspace(1, 0, r)
        nat_gain[a:b] = envelope
        if shot.sound == "voice":  # dip the music: down just before, back up just after
            t = np.arange(n) / SR
            s, e = shot.at, shot.at + shot.length
            down = np.clip((t - (s - DUCK_IN)) / DUCK_IN, 0, 1) * np.clip(((e + DUCK_OUT) - t) / DUCK_OUT, 0, 1)
            music_gain = np.minimum(music_gain, 1 - (1 - DUCK) * down)
    mix = natural * nat_gain[:, None]
    if music is not None:
        music = np.pad(music[:n], ((0, max(0, n - len(music))), (0, 0)))
        level = SPEECH_RMS / max(float(np.sqrt(np.mean(music ** 2))), 1e-5)
        mix += music * (music_gain * level)[:, None]
    fade = int(1.5 * SR)
    mix[-fade:] *= np.linspace(1, 0, fade)[:, None]
    return mix.astype(np.float32)


def render(cfg: Config, name: str, *, size: str = "draft", output: Path | None = None) -> Path:
    """Render edits/<name>/plan.json. A draft becomes the next review revision; a final goes to `output`."""
    final = size != "draft"
    plan_path = review.edit_dir(name) / "plan.json"
    if not plan_path.exists():
        raise EditError(f"there's no plan at {plan_path}")
    plan, shots = load(cfg, plan_path, final)
    music = PROJECT_DIR / plan["music"] if plan.get("music") else None
    if music and not music.exists():
        raise EditError(f"the song isn't there: {music}")
    if music:
        total = len(decode_audio(music, 8000, 1)) / 8000
        beats, bpm = beat_times(music)
        print(f"Song: {music.name}, {total:.1f} s, {bpm:.0f} BPM, {len(beats)} beats.")
    else:
        total = sum(s.length for s in shots)
        beats = None
    for warning in fit(shots, total, beats):
        print(f"warning: {warning}")
    w, h = SIZES[size]
    if final:
        work = cfg.pipeline_dir / "edits" / name / f"final-{size}"
    else:
        number = (review.latest(name) or 0) + 1
        work = review.video_dir(cfg, name, number) / "work"
        output = work.parent / "draft.mp4"
    if output is None:
        raise EditError("a final render needs an output path")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    for weight, font in FONTS.items():
        shutil.copy(font, work / f"{weight}.ttf")  # relative names keep "C:" out of ffmpeg's filter syntax
    print(f"Rendering {len(shots)} shots at {w}x{h} from the {'4K originals' if final else 'previews'}...")
    quality = 20 if final else 25
    with ThreadPoolExecutor(3) as pool:
        parts = list(pool.map(lambda a: _render_shot(*a), [(i, s, len(shots), work, w, h, quality)
                                                           for i, s in enumerate(shots)]))
    (work / "parts.txt").write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    _run([_ffmpeg(), "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", "parts.txt", "-c", "copy",
          "joined.mkv"], cwd=work)
    print("Mixing the sound...")
    mix = _mix(shots, decode_audio(work / "joined.mkv"), decode_audio(music) if music else None, total)
    (work / "mix.f32").write_bytes(mix.tobytes())
    output.parent.mkdir(parents=True, exist_ok=True)
    _run([_ffmpeg(), "-y", "-v", "error", "-i", "joined.mkv", "-f", "f32le", "-ar", str(SR), "-ac", "2",
          "-i", "mix.f32", "-map", "0:v", "-map", "1:a", "-c:v", "copy",
          "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-c:a", "aac", "-b:a", "256k", "-ar", str(SR),
          "-movflags", "+faststart", str(output)], cwd=work)
    shutil.rmtree(work)  # the per-shot files: hundreds of MB for a draft, GBs at 4K
    if not final:
        timeline = [{"n": i + 1, "at": round(s.at, 3), "length": round(s.length, 3), "clip": s.clip,
                     "in": round(s.start, 3), "out": round(s.end, 3), "sound": s.sound, "title": s.title,
                     "why": s.why} for i, s in enumerate(shots)]
        folder = review.create_revision(name, number, plan, timeline, output, plan.get("music"), total)
        print(f"Revision {number:03d}: {folder}")
    return output
