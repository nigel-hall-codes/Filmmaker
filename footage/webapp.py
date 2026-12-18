"""Local web app: search the catalog and play clips in the browser, starting where a search matched.

`python main.py app` serves it on http://127.0.0.1:8765 (this computer only) and opens it in the
browser. Videos play from the .LRF previews (H.264, which every browser can decode). The 4K
originals are HEVC, which only plays where the browser and graphics card support it.
"""

import json
import re
import subprocess
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import catalog, review
from .config import Config

PAGE = Path(__file__).with_name("app.html")
REVIEW_PAGE = Path(__file__).with_name("review.html")
MARKS = ("\u0002", "\u0003")  # the page turns text between these into <mark>
LIMIT = 100
CHUNK = 1024 * 1024
_CLIP_RE = re.compile(r"[\w-]+")
_FRAME_RE = re.compile(r"[\w.]+\.jpg")


class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cfg: Config, port: int):
        super().__init__(("127.0.0.1", port), Handler)
        self.cfg = cfg
        self.lock = threading.Lock()  # one catalog user at a time: Windows can't replace an open file
        self.hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}


def _frame_url(path: str | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    return f"/frames/{quote(p.parent.name)}/{quote(p.name)}"


def _hit_json(hit: dict) -> dict:
    return {key: hit[key] for key in ("clip", "title", "day", "shot_at", "duration", "quality", "snippet",
                                      "seek", "moments")} | {"thumb_url": _frame_url(hit["seek_frame"])}


class Handler(BaseHTTPRequestHandler):
    server: AppServer

    def log_message(self, format, *args):  # noqa: A002 (stdlib's name)
        pass

    def _allowed(self) -> bool:
        # A page from another site that points a hostname at 127.0.0.1 still sends its own Host
        # header, so checking it keeps such pages from reading the catalog (DNS rebinding).
        if self.headers.get("Host") in self.server.hosts:
            return True
        self.send_error(HTTPStatus.FORBIDDEN)
        return False

    def _catalog(self, fn, *args, **kwargs):
        with self.server.lock:
            return fn(self.server.cfg, *args, **kwargs)

    def do_GET(self):
        if not self._allowed():
            return
        url = urlparse(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/review":
                self._send(REVIEW_PAGE.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/edits":
                self._json(review.list_edits())
            elif url.path == "/api/review":
                self._review(query.get("edit", ""), query.get("rev"))
            elif m := re.fullmatch(r"/edit-media/([^/]+)/(\d{3})", url.path):
                self._edit_media(unquote(m[1]), int(m[2]))
            elif url.path == "/api/days":
                self._json(self._catalog(catalog.days))
            elif url.path == "/api/search":
                self._json(self._search(query))
            elif url.path == "/api/clip":
                self._clip(query.get("id", ""))
            elif m := re.fullmatch(r"/media/([^/]+)/(preview|original)", url.path):
                self._media(unquote(m[1]), m[2])
            elif m := re.fullmatch(r"/frames/([^/]+)/([^/]+)", url.path):
                self._frame(unquote(m[1]), unquote(m[2]))
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # the browser dropped the request, which it does all the time while seeking video
        except catalog.CatalogError as e:
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, str(e))
        except review.ReviewError as e:
            self.send_error(HTTPStatus.NOT_FOUND, str(e))

    def do_POST(self):
        # Only the page itself can send this header: another site's script would need a CORS
        # preflight, which this server never answers.
        if not self._allowed() or self.headers.get("X-Footage") != "1":
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        path = urlparse(self.path).path
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        if path == "/api/review":
            self._review_change(body)
        elif path == "/api/reveal":
            self._reveal(body)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def _review(self, name: str, rev: str | None) -> None:
        data = review.load(name, int(rev) if rev and rev.isdigit() else None)
        data["video_url"] = f"/edit-media/{quote(name)}/{data['number']:03d}"
        for shot in data["timeline"]:
            frame = self._catalog(catalog.nearest_frame, shot["clip"], (shot["in"] + shot["out"]) / 2)
            shot["thumb_url"] = _frame_url(frame)
        self._json(data)

    def _review_change(self, body: dict) -> None:
        """Comments and status for a revision: {"edit", "rev", "action": add|edit|delete|status, ...}."""
        try:
            name, number, action = str(body["edit"]), int(body["rev"]), body["action"]
            if action == "add":
                result = review.add_comment(name, number, float(body["time"]), str(body["text"]),
                                            str(body.get("scope", "moment")))
            elif action in ("edit", "delete"):
                review.edit_comment(name, number, str(body["id"]), body.get("text"), delete=action == "delete")
                result = {"ok": True}
            elif action == "status":
                review.set_status(name, number, str(body["status"]))
                result = {"ok": True}
            else:
                raise review.ReviewError(f"unknown action {action!r}")
        except (KeyError, TypeError, ValueError, review.ReviewError) as e:
            self.send_error(HTTPStatus.BAD_REQUEST, str(e))
            return
        self._json(result)

    def _edit_media(self, name: str, number: int) -> None:
        try:
            path = review.video_dir(self.server.cfg, name, number) / "draft.mp4"
        except review.ReviewError:
            path = None
        if path is None or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_file(path, "video/mp4")

    def _reveal(self, body: dict) -> None:
        files = self._catalog(catalog.clip_files, str(body.get("clip", "")))
        path = files and (files["original"] or files["preview"])
        if not path:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        subprocess.Popen(["explorer", f"/select,{path}"])
        self._json({"ok": True})

    def _search(self, query: dict) -> dict:
        text = query.get("q", "").strip()
        day, quality = query.get("day") or None, query.get("quality") or None
        if quality not in (None, *catalog.QUALITY):
            quality = None
        if text:
            hits = self._catalog(catalog.search, text, day=day, min_quality=quality, limit=LIMIT, marks=MARKS)
        else:
            hits = self._catalog(catalog.browse, day=day, min_quality=quality)
        return {"query": text, "limit": LIMIT if text else None, "hits": [_hit_json(h) for h in hits]}

    def _clip(self, clip: str) -> None:
        details = self._catalog(catalog.clip_details, clip) if _CLIP_RE.fullmatch(clip) else None
        if details is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        details["urls"] = {kind: f"/media/{quote(clip)}/{kind}" if details[kind] else None
                           for kind in ("preview", "original")}
        details["thumb_url"] = _frame_url(details["thumbnail"])
        for frame in details["frames"]:
            frame["url"] = _frame_url(frame["path"])
        self._json(details)

    def _media(self, clip: str, kind: str) -> None:
        files = self._catalog(catalog.clip_files, clip)
        path = Path(files[kind]) if files and files[kind] else None
        if path is None or not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_file(path, "video/mp4")

    def _frame(self, clip: str, name: str) -> None:
        if not (_CLIP_RE.fullmatch(clip) and _FRAME_RE.fullmatch(name)):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        path = self.server.cfg.pipeline_dir / "frames" / clip / name
        if not path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send(path.read_bytes(), "image/jpeg", cache=True)

    def _send(self, body: bytes, content_type: str, cache: bool = False) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data) -> None:
        self._send(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _send_file(self, path: Path, content_type: str) -> None:
        """With HTTP range support, which the browser's player needs in order to seek."""
        size = path.stat().st_size
        start, end = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start, end = int(m[1]), min(int(m[2]), size - 1) if m[2] else size - 1
            else:  # "bytes=-N": the last N bytes
                start = max(0, size - int(m[2]))
            if start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := f.read(min(CHUNK, left))):
                self.wfile.write(chunk)
                left -= len(chunk)


def serve(cfg: Config, port: int = 8765, open_browser: bool = True, path: str = "/") -> int:
    catalog.ensure_fresh(cfg)
    try:
        server = AppServer(cfg, port)
    except OSError:  # port taken (another copy running?): use any free one
        server = AppServer(cfg, 0)
    url = f"http://127.0.0.1:{server.server_port}{path}"
    print(f"Footage app running at {url}  (this computer only; Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
