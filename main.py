"""DJI Osmo Nano footage pipeline."""

import argparse
from datetime import date
import os
import sys
from dataclasses import replace
from pathlib import Path

from footage import backup, camera, catalog, config, ingest, rename, review


def cmd_ingest(cfg: config.Config, args: argparse.Namespace) -> int:
    source = args.source or camera.find_camera(cfg.camera_label)
    if source is None:
        print(f"Camera not found: no drive is labelled {cfg.camera_label!r}. "
              "Is it plugged in and in USB storage mode?", file=sys.stderr)
        return 1
    day = date.fromisoformat(args.day) if args.day else None
    return ingest.run(cfg, source, dry_run=args.dry_run, limit=args.limit,
                      ignore_space_limit=args.ignore_space_limit, day=day)


def cmd_backup(cfg: config.Config, args: argparse.Namespace) -> int:
    return backup.run(cfg, dry_run=args.dry_run, bwlimit=args.bwlimit)


def cmd_describe(cfg: config.Config, args: argparse.Namespace) -> int:
    from footage import describe  # pulls in anthropic and numpy, so only loaded for this command

    try:
        return describe.run(cfg, rich=args.rich, local=args.local, force=args.force, day=args.day,
                            limit=args.limit, estimate_only=args.estimate)
    except describe.DescribeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def cmd_compare(cfg: config.Config, args: argparse.Namespace) -> int:
    from footage import compare

    models = args.models.split(",") if args.models else None
    page = compare.write(cfg, models=models, day=args.day, limit=args.limit)
    if page is None:
        return 1
    if not args.no_browser:
        os.startfile(page)
    return 0


def cmd_catalog(cfg: config.Config, args: argparse.Namespace) -> int:
    counts = catalog.build(cfg)
    print(f"Catalog rebuilt: {counts['clips']} clips ({counts['described']} described) over {counts['days']} days, "
          f"{counts['highlights']} highlights, {counts['moments']} time-coded moments. "
          f"{counts['local_originals']} originals are on disk.\n"
          f"{catalog.db_path(cfg)}")
    return 0


def cmd_rename(cfg: config.Config, args: argparse.Namespace) -> int:
    return rename.run(cfg, dry_run=args.dry_run, day=args.day, camera_names=args.camera_names)


def cmd_app(cfg: config.Config, args: argparse.Namespace) -> int:
    from footage import webapp

    return webapp.serve(cfg, port=args.port, open_browser=not args.no_browser)


def cmd_edit(cfg: config.Config, args: argparse.Namespace) -> int:
    from footage import edit

    output = None
    if args.size != "draft":
        name = f"{args.name} ({args.size})"
        output = cfg.library_root / "Edits" / f"{name}.mp4"
        n = 2
        while output.exists():  # never overwrite: the backup keeps every version it has seen
            output = output.with_name(f"{name} v{n}.mp4")
            n += 1
    try:
        path = edit.render(cfg, args.name, size=args.size, output=output)
    except (edit.EditError, review.ReviewError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Done: {path}")
    if args.size == "draft":
        print(f"Review it: python main.py review {args.name}")
    return 0


def cmd_review(cfg: config.Config, args: argparse.Namespace) -> int:
    import urllib.request
    import webbrowser

    from footage import webapp

    path = "/review" + (f"?edit={args.name}" if args.name else "")
    try:  # the app may already be running: then just open the page in it
        urllib.request.urlopen(f"http://127.0.0.1:{args.port}/api/edits", timeout=2).close()
        webbrowser.open(f"http://127.0.0.1:{args.port}{path}")
        print(f"Opened http://127.0.0.1:{args.port}{path} in the running app.")
        return 0
    except OSError:
        return webapp.serve(cfg, port=args.port, path=path)


def cmd_comments(cfg: config.Config, args: argparse.Namespace) -> int:
    print(review.summary(args.name, args.rev))
    return 0


def cmd_search(cfg: config.Config, args: argparse.Namespace) -> int:
    query = " ".join(args.query)
    catalog.print_hits(query, catalog.search(cfg, query, day=args.day, min_quality=args.min_quality,
                                             limit=args.limit))
    return 0


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, help="library folder, instead of the one in config.toml")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("ingest", help="copy new clips and photos off the camera into the library")
    p.set_defaults(func=cmd_ingest)
    p.add_argument("--dry-run", action="store_true", help="show what would be copied, but copy nothing")
    p.add_argument("--limit", type=int, metavar="N", help="copy at most N items (for a quick test)")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="only items shot on this day")
    p.add_argument("--source", type=Path, help="camera folder to read, instead of finding the camera by its label")
    p.add_argument("--ignore-space-limit", action="store_true",
                   help="copy even if the drive ends up fuller than max_disk_used")

    p = commands.add_parser("backup", help="copy the library to Google Drive and verify it (never deletes there)")
    p.set_defaults(func=cmd_backup)
    p.add_argument("--dry-run", action="store_true", help="show what would be uploaded, but upload nothing")
    p.add_argument("--bwlimit", metavar="RATE",
                   help="cap upload speed so the internet stays usable, e.g. 2M (MB/s) or '08:00,2M 23:00,off'")

    p = commands.add_parser("describe", help="AI descriptions of clips (frames + speech to Claude) as JSON sidecars")
    p.set_defaults(func=cmd_describe)
    p.add_argument("--estimate", action="store_true", help="show roughly what it would cost, without calling Claude")
    p.add_argument("--rich", action="store_true", help="use the richer, pricier model (rich_model in config.toml)")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="only clips from this shoot day")
    p.add_argument("--limit", type=int, metavar="N", help="describe at most N clips (for a quick test)")
    p.add_argument("--force", action="store_true", help="redo clips that already have a description")
    p.add_argument("--local", nargs="?", const="", metavar="MODEL",
                   help="describe with a vision model run by Ollama on this PC instead of Claude, for comparing "
                        "(default: local_model in config.toml). Stored alongside; the catalog keeps using Claude's")

    p = commands.add_parser("compare", help="side-by-side page of two models' descriptions and scene captions")
    p.set_defaults(func=cmd_compare)
    p.add_argument("--models", metavar="A,B",
                   help="models to compare (default: model and local_model in config.toml)")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="only clips from this day (or YYYY-MM)")
    p.add_argument("--limit", type=int, metavar="N", help="at most N clips")
    p.add_argument("--no-browser", action="store_true", help="write the page but don't open it")

    p = commands.add_parser("catalog", help="rebuild the searchable catalog from the sidecars")
    p.set_defaults(func=cmd_catalog)

    p = commands.add_parser("rename", help="name clips after what's in them, here and in the backup")
    p.set_defaults(func=cmd_rename)
    p.add_argument("--dry-run", action="store_true", help="show the new names, but rename nothing")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="only clips from this day")
    p.add_argument("--camera-names", action="store_true", help="undo: give clips their camera names back")

    p = commands.add_parser("edit", help="render edits/NAME/plan.json to a video, cut to its song's beat")
    p.set_defaults(func=cmd_edit)
    p.add_argument("name", help="the edit, e.g. beach-trip-2026")
    p.add_argument("--size", choices=["draft", "1080p", "4k"], default="draft",
                   help="draft: quick 720p from the previews, as the next review revision (default); "
                        "1080p or 4k: final, from the originals, into the library's Edits folder")

    p = commands.add_parser("review", help="open an edit's latest draft in the review app to comment on it")
    p.set_defaults(func=cmd_review)
    p.add_argument("name", nargs="?", help="the edit, e.g. beach-trip-2026 (default: the first one)")
    p.add_argument("--port", type=int, default=8765)

    p = commands.add_parser("comments", help="print the review comments on an edit's revision")
    p.set_defaults(func=cmd_comments)
    p.add_argument("name", help="the edit, e.g. beach-trip-2026")
    p.add_argument("--rev", type=int, help="revision number (default: the latest)")

    p = commands.add_parser("app", help="search and watch clips in the browser (this computer only)")
    p.set_defaults(func=cmd_app)
    p.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765)")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")

    p = commands.add_parser("search", help="find clips by what's in them, e.g. search rainbow, or search shark OR whale")
    p.set_defaults(func=cmd_search)
    p.add_argument("query", nargs="+", help='words to find; also OR, NOT, "exact phrase", title:word')
    p.add_argument("--day", metavar="YYYY-MM-DD", help="only clips from this day (or month: YYYY-MM)")
    p.add_argument("--min-quality", choices=catalog.QUALITY, help="leave out clips rated worse than this")
    p.add_argument("--limit", type=int, default=20, metavar="N", help="show at most N clips (default 20)")

    args = parser.parse_args(argv)
    config.load_env_file()
    cfg = config.load()
    if args.library:
        cfg = replace(cfg, library_root=args.library)
    try:
        return args.func(cfg, args)
    except (ingest.IngestError, backup.BackupError, catalog.CatalogError, rename.RenameError,
            review.ReviewError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"\nStopped. Finished work is kept; run {args.command} again to carry on.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
