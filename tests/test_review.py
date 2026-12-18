r"""Check of review rounds: revisions, comments, statuses, and the app's review API. Temp folders only.

Run: .venv\Scripts\python.exe tests\test_review.py
"""

import http.client
import json
import shutil
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import review, webapp  # noqa: E402
from footage.config import Config  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="review_test_"))
review.EDITS_DIR = HERE / "edits"  # never the real edits folder
cfg = Config("OsmoNano", HERE / "lib", 0.8, date(2026, 1, 1), {}, "gdrive:Footage")
NAME = "test-edit"
timeline = [
    {"n": 1, "at": 0.0, "length": 4.0, "clip": "DJI_A", "in": 10.0, "out": 14.0, "sound": "ambient", "title": ["Day 1"], "why": "Harbour"},
    {"n": 2, "at": 4.0, "length": 5.0, "clip": "DJI_B", "in": 2.0, "out": 7.0, "sound": "voice", "title": [], "why": "Jellyfish"},
    {"n": 3, "at": 9.0, "length": 3.0, "clip": "DJI_C", "in": 0.5, "out": 3.5, "sound": "ambient", "title": [], "why": "Rainbow"},
]
(review.EDITS_DIR / NAME).mkdir(parents=True)
(review.EDITS_DIR / NAME / "plan.json").write_text(json.dumps({"name": "Test", "shots": []}))


def expect_error(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except review.ReviewError as e:
        return str(e)
    raise AssertionError(f"{fn.__name__} should have failed")


# Revisions and comments.
assert review.latest(NAME) is None
video = review.video_dir(cfg, NAME, 1) / "draft.mp4"
video.parent.mkdir(parents=True)
video.write_bytes(bytes(range(256)) * 40)
review.create_revision(NAME, 1, {"name": "Test", "shots": []}, timeline, video, "music/song.mp3", 12.0)
assert review.latest(NAME) == 1 and (review.EDITS_DIR / NAME / "revisions" / "001" / "timeline.json").exists()
expect_error(review.create_revision, NAME, 1, {}, timeline, video, None, 12.0)

c = review.add_comment(NAME, 1, 5.5, "  Cut this one second earlier  ")
assert c == {**c, "id": "c1", "time": 5.5, "scope": "moment", "text": "Cut this one second earlier",
             "shot": 2, "clip": "DJI_B", "source_time": 3.5, "shot_why": "Jellyfish"}, c
c2 = review.add_comment(NAME, 1, 10.7, "Use a wider rainbow shot", scope="shot")
assert (c2["id"], c2["time"], c2["shot"], c2["source_time"]) == ("c2", 9.0, 3, 0.5), "shot comments pin to the shot's start"
c3 = review.add_comment(NAME, 1, 0.2, "Title too small")
assert [x["id"] for x in review.load(NAME)["comments"]] == ["c3", "c1", "c2"], "sorted by time"
expect_error(review.add_comment, NAME, 1, 3.0, "   ")
expect_error(review.add_comment, NAME, 1, 3.0, "x", scope="everything")
review.edit_comment(NAME, 1, "c3", "Title a bit bigger")
review.edit_comment(NAME, 1, "c1", delete=True)
expect_error(review.edit_comment, NAME, 1, "c99", "nope")
assert [(x["id"], x["text"]) for x in review.load(NAME)["comments"]] == [("c3", "Title a bit bigger"), ("c2", "Use a wider rainbow shot")]
assert review.add_comment(NAME, 1, 1.0, "New one")["id"] == "c4", "ids aren't reused after a delete"
review.resolve(NAME, 1, "c2", "Swapped in the wide parking-lot shot")
text = review.summary(NAME)
assert "[c2] shot 3, DJI_C at 0.5 s (Rainbow)" in text and "-> Swapped in the wide" in text, text

# Statuses: ready for revision, then the next render marks it revised.
expect_error(review.set_status, NAME, 1, "done")
review.set_status(NAME, 1, "ready for revision")
review.create_revision(NAME, 2, {"name": "Test", "shots": []}, timeline, video, None, 12.0)
first = review.load(NAME, 1)
assert first["status"] == "revised" and first["revised_in"] == 2
assert review.load(NAME)["number"] == 2 and review.load(NAME)["status"] == "in review"
assert [(r["number"], r["comments"]) for r in review.list_edits()[0]["revisions"]] == [(1, 3), (2, 0)]
expect_error(review.edit_dir, "../escape")
expect_error(review.load, NAME, 7)

# The app's review API.
server = webapp.AppServer(cfg, 0)
threading.Thread(target=server.serve_forever, daemon=True).start()
HOST = f"127.0.0.1:{server.server_port}"


def call(method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers={"Host": HOST, "Content-Type": "application/json", **(headers or {})})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, dict(r.getheaders()), data


status, _, page = call("GET", "/review")
assert status == 200 and b"<title>Edit Review</title>" in page
status, _, body = call("GET", f"/api/review?edit={NAME}&rev=1")
data = json.loads(body)
assert status == 200 and data["video_url"] == f"/edit-media/{NAME}/001" and len(data["comments"]) == 3
assert data["timeline"][0]["thumb_url"] is None, "no catalog here, so no thumbnails, but no error either"
assert json.loads(call("GET", f"/api/review?edit={NAME}")[2])["number"] == 2, "latest by default"
assert call("GET", "/api/review?edit=nope")[0] == 404

add = {"edit": NAME, "rev": 2, "action": "add", "time": 4.2, "text": "Music too loud here"}
assert call("POST", "/api/review", add)[0] == 403, "needs the page's header"
status, _, body = call("POST", "/api/review", add, {"X-Footage": "1"})
assert status == 200 and json.loads(body)["shot"] == 2
assert call("POST", "/api/review", {**add, "text": ""}, {"X-Footage": "1"})[0] == 400
assert call("POST", "/api/review", {"edit": NAME, "rev": 2, "action": "status", "status": "approved"},
            {"X-Footage": "1"})[0] == 200
assert review.load(NAME, 2)["status"] == "approved"
assert call("POST", "/api/review", {**add, "edit": "../x"}, {"X-Footage": "1"})[0] == 400

status, headers, body = call("GET", f"/edit-media/{NAME}/001", headers={"Range": "bytes=0-99"})
assert status == 206 and len(body) == 100 and headers["Content-Range"].endswith(f"/{video.stat().st_size}")
assert call("GET", f"/edit-media/{NAME}/009")[0] == 404

server.shutdown()
server.server_close()
shutil.rmtree(HERE)
print("ALL CHECKS PASSED")
