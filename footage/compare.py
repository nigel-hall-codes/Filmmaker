"""A local HTML page comparing two models' descriptions and scene captions of the same clips.

Built from the sidecars: Claude's scenes are sidecar["scenes"], a local model's are
sidecar["scenes_by_model"][model]. The page links to the frames in _pipeline\\frames, so it only
works on this PC, which is the point: nothing is uploaded.
"""

import html
import json
import re
from pathlib import Path

from .config import Config

APP = "http://127.0.0.1:8765/"


def _scenes(sidecar: dict, model: str) -> dict | None:
    by_model = sidecar.get("scenes_by_model", {})
    if model in by_model:
        return by_model[model]
    scenes = sidecar.get("scenes")
    return scenes if scenes and scenes.get("model") == model else None


def _seconds(*results: dict | None) -> float | None:
    times = [r["seconds"] for r in results if r and "seconds" in r]
    return sum(times) if times else None


def _mmss(t: float) -> str:
    return f"{int(t) // 60}:{t % 60:04.1f}"


def _tags(d: dict) -> set[str]:
    return {t.strip().lower() for t in d.get("tags", [])}


def _stats(clips: list[dict], model: str) -> dict:
    ds = [c["descriptions"][model] for c in clips]
    scenes = [_scenes(c, model) for c in clips]
    times = [_seconds(d, s) for d, s in zip(ds, scenes)]
    times = [t for t in times if t is not None]
    quality = {q: sum(d.get("quality") == q for d in ds) for q in ("good", "ok", "poor", "unusable")}
    return {
        "clips": len(ds),
        "seconds": sum(times) / len(times) if times else None,
        "cost": sum(d.get("cost_usd", 0) + (s or {}).get("cost_usd", 0) for d, s in zip(ds, scenes)),
        "tags": sum(len(d.get("tags", [])) for d in ds) / len(ds),
        "highlights": sum(len(d.get("highlights", [])) for d in ds) / len(ds),
        "scenes": sum(len(s["items"]) for s in scenes if s) / max(1, sum(1 for s in scenes if s)),
        "out_tokens": sum(d.get("usage", {}).get("output_tokens", 0) for d in ds) / len(ds),
        "quality": quality,
    }


def _agreement(clips: list[dict], a: str, b: str) -> dict:
    overlaps, same_quality, thumb = [], 0, []
    for c in clips:
        da, db = c["descriptions"][a], c["descriptions"][b]
        ta, tb = _tags(da), _tags(db)
        overlaps.append(len(ta & tb) / len(ta | tb) if ta | tb else 1.0)
        same_quality += da.get("quality") == db.get("quality")
        if "thumbnail_time" in da and "thumbnail_time" in db:
            thumb.append(abs(da["thumbnail_time"] - db["thumbnail_time"]))
    n = len(clips)
    return {"tag_overlap": sum(overlaps) / n, "same_quality": same_quality / n,
            "thumb_gap": sum(thumb) / len(thumb) if thumb else None}


def _model_column(c: dict, model: str, other: set[str]) -> str:
    e = html.escape
    d = c["descriptions"][model]
    scenes = _scenes(c, model)
    tags = "".join(f'<span class="tag{" shared" if t.strip().lower() in other else ""}">{e(t)}</span>'
                   for t in d.get("tags", []))
    highlights = "".join(
        f'<li><span class="t">{_mmss(h["start"])}–{_mmss(h["end"])}</span> <span class="score">{"★" * h["score"]}</span> '
        f'{e(h["reason"])}</li>' for h in d.get("highlights", [])) or '<li class="muted">none</li>'
    scene_rows = "".join(f'<li><span class="t">{_mmss(s["start"])}</span> {e(s["caption"])}</li>'
                         for s in (scenes or {}).get("items", [])) or '<li class="muted">no scene captions</li>'
    usage = d.get("usage", {})
    secs = _seconds(d, scenes)
    cost = d.get("cost_usd", 0) + (scenes or {}).get("cost_usd", 0)
    facts = "".join(f"<dt>{k}</dt><dd>{e(str(d.get(f, '')))}</dd>" for k, f in
                    (("Activity", "activity"), ("Setting", "setting"), ("Place", "location_guess"),
                     ("People", "people"), ("Thumbnail", "thumbnail_time")))
    return f"""
      <section class="model">
        <div class="who">{e(model)}</div>
        <h3>{e(d.get("title", ""))}</h3>
        <p>{e(d.get("summary", ""))}</p>
        <div class="tags">{tags}</div>
        <dl>{facts}</dl>
        <p><span class="q {e(d.get("quality", ""))}">{e(d.get("quality", ""))}</span> {e(d.get("quality_notes", ""))}</p>
        <h4>Highlights</h4><ul>{highlights}</ul>
        <details><summary>Description</summary><p>{e(d.get("description", ""))}</p></details>
        <details open><summary>Scene captions ({len((scenes or {}).get("items", []))})</summary><ul class="scenes">{scene_rows}</ul></details>
        <div class="foot">{usage.get("input_tokens", 0):,} in / {usage.get("output_tokens", 0):,} out tokens
          · {f"{secs:.0f} s" if secs is not None else "time not recorded"} · ${cost:.4f}</div>
      </section>"""


def _clip_card(c: dict, a: str, b: str) -> str:
    e = html.escape
    stem = c["clip"]
    frames = "".join(
        f'<a href="../frames/{e(stem)}/{e(f["file"])}" target="_blank"><img loading="lazy" '
        f'src="../frames/{e(stem)}/{e(f["file"])}" alt=""><span>{_mmss(f["t"])}</span></a>'
        for f in c["frames"]["items"])
    speech = "".join(f'<li><span class="t">{_mmss(s["start"])}</span> {e(s["text"])}</li>'
                     for s in c["transcript"]["segments"]) or '<li class="muted">no speech</li>'
    ta, tb = _tags(c["descriptions"][a]), _tags(c["descriptions"][b])
    return f"""
  <article id="{e(stem)}">
    <header><h2>{e(stem)}</h2><span class="muted">{e(Path(c.get("folder", "")).name)} ·
      {c["probe"]["duration"]:.0f} s</span> <a href="{APP}#clip={e(stem)}" target="_blank">Open in app ↗</a></header>
    <div class="strip">{frames}</div>
    <details><summary>What was said (Whisper, given to both)</summary><ul class="scenes">{speech}</ul></details>
    <div class="pair">{_model_column(c, a, tb)}{_model_column(c, b, ta)}</div>
  </article>"""


CSS = """
:root { --bg: #f6f5f2; --card: #fff; --ink: #1d1d1b; --muted: #6b6a66; --line: #e2e0da;
        --chip: #eceae4; --shared: #d7ead9; --accent: #3b6ea8; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #161615; --card: #201f1e; --ink: #ecebe7; --muted: #9a9893; --line: #34332f;
          --chip: #2d2c29; --shared: #23402a; --accent: #7fa8d8; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 14px/1.5 "Segoe UI", system-ui, sans-serif; }
main { max-width: 1280px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; } h2 { font-size: 15px; margin: 0; display: inline; }
h3 { font-size: 17px; margin: 4px 0; } h4 { margin: 12px 0 4px; font-size: 13px; color: var(--muted); }
a { color: var(--accent); } .muted { color: var(--muted); }
table { border-collapse: collapse; margin: 16px 0 28px; background: var(--card); width: 100%; }
th, td { border: 1px solid var(--line); padding: 6px 10px; text-align: left; font-variant-numeric: tabular-nums; }
article { background: var(--card); border: 1px solid var(--line); border-radius: 10px; padding: 14px; margin: 18px 0; }
article header { display: flex; gap: 12px; align-items: baseline; flex-wrap: wrap; }
.strip { display: flex; gap: 4px; overflow-x: auto; padding: 10px 0; }
.strip a { position: relative; flex: 0 0 auto; } .strip img { height: 72px; border-radius: 4px; display: block; }
.strip span { position: absolute; left: 3px; bottom: 3px; font-size: 10px; color: #fff; background: #0009; padding: 0 3px; border-radius: 3px; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-top: 8px; }
@media (max-width: 800px) { .pair { grid-template-columns: 1fr; } }
.model { border-top: 3px solid var(--line); padding-top: 6px; min-width: 0; }
.who { font-size: 12px; color: var(--muted); font-weight: 600; }
.tags { display: flex; flex-wrap: wrap; gap: 4px; }
.tag { background: var(--chip); border-radius: 10px; padding: 1px 8px; font-size: 12px; }
.tag.shared { background: var(--shared); }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 2px 10px; margin: 10px 0; }
dt { color: var(--muted); } dd { margin: 0; }
ul { margin: 0; padding-left: 18px; } .scenes { padding-left: 0; list-style: none; }
.scenes li { margin: 2px 0; } .t { color: var(--muted); font-variant-numeric: tabular-nums; margin-right: 4px; }
.score { color: #c9a227; } .q { font-weight: 600; text-transform: uppercase; font-size: 11px; padding: 1px 6px; border-radius: 4px; background: var(--chip); }
.q.good { background: var(--shared); } .q.poor, .q.unusable { background: #f3d2cf; color: #6d1d16; }
details { margin-top: 8px; } summary { cursor: pointer; color: var(--muted); }
.foot { margin-top: 10px; font-size: 12px; color: var(--muted); }
"""


def write(cfg: Config, models: list[str] | None = None, day: str | None = None,
          limit: int | None = None) -> Path | None:
    """Write the comparison page for clips described by both models. Returns its path, or None."""
    a, b = models or [cfg.describe.model, cfg.describe.local_model]
    clips = []
    for path in sorted((cfg.pipeline_dir / "sidecars").glob("*.json")):
        c = json.loads(path.read_text(encoding="utf-8"))
        if day and not Path(c.get("folder", "")).name.startswith(day):
            continue
        if a in c.get("descriptions", {}) and b in c.get("descriptions", {}):
            clips.append(c)
    if limit is not None:
        clips = clips[:limit]
    if not clips:
        print(f"No clips have descriptions from both {a} and {b}. Run: python main.py describe --local")
        return None

    e = html.escape
    sa, sb = _stats(clips, a), _stats(clips, b)
    agree = _agreement(clips, a, b)

    def row(label, fa, fb):
        return f"<tr><th>{label}</th><td>{fa(sa)}</td><td>{fb(sb) if fb else fa(sb)}</td></tr>"

    def secs(s):
        return f"{s['seconds']:.1f} s" if s["seconds"] is not None else "—"

    def quality(s):
        return ", ".join(f"{n} {q}" for q, n in s["quality"].items() if n)

    summary = "".join([
        row("Clips", lambda s: s["clips"], None),
        row("Model time per clip (description + scenes)", secs, None),
        row("Cost", lambda s: f"${s['cost']:.4f}", None),
        row("Tags per clip", lambda s: f"{s['tags']:.1f}", None),
        row("Highlights per clip", lambda s: f"{s['highlights']:.1f}", None),
        row("Scene captions per clip", lambda s: f"{s['scenes']:.1f}", None),
        row("Output tokens per description", lambda s: f"{s['out_tokens']:.0f}", None),
        row("Quality ratings", quality, None),
    ])
    thumb = f"{agree['thumb_gap']:.1f} s" if agree["thumb_gap"] is not None else "—"
    cards = "".join(_clip_card(c, a, b) for c in clips)
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Model comparison</title><style>{CSS}</style></head>
<body><main>
  <h1>{e(a)} vs {e(b)}</h1>
  <div class="muted">{len(clips)} clips{f" from {e(day)}" if day else ""}. Both got the same frames and Whisper transcript.
    Green tags appear in both.</div>
  <table><tr><th></th><th>{e(a)}</th><th>{e(b)}</th></tr>{summary}</table>
  <table><tr><th>Agreement</th><th>Tag overlap (Jaccard)</th><th>Same quality rating</th><th>Thumbnail pick, mean gap</th></tr>
    <tr><td></td><td>{agree['tag_overlap']:.0%}</td><td>{agree['same_quality']:.0%}</td><td>{thumb}</td></tr></table>
  {cards}
</main></body></html>
"""
    out_dir = cfg.pipeline_dir / "compare"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w.-]+", "-", f"{a} vs {b}{f' {day}' if day else ''}") + ".html"
    out = out_dir / name
    out.write_text(page, encoding="utf-8")
    print(f"Compared {len(clips)} clips: {out}")
    return out
