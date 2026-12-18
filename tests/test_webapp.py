r"""Check of the web app's server against a small generated library. No API calls.

Run: .venv\Scripts\python.exe tests\test_webapp.py   (needs ffmpeg on PATH)
"""

import http.client
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path
from urllib.parse import quote

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from footage import webapp  # noqa: E402
from footage.config import Config  # noqa: E402

HERE = Path(tempfile.mkdtemp(prefix="webapp_test_"))
LIB = HERE / "lib"
cfg = Config("OsmoNano", LIB, 0.8, date(2026, 1, 1), {}, "gdrive:Footage")
CID = "DJI_20261024100246_0062_D"
STEM = f"10.02 Aquarium Tunnel Walk - {CID}"
day = LIB / "2026" / "2026-10-24"
day.mkdir(parents=True)
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=6:r=30",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4", str(day / f"{STEM}.LRF")], check=True)
frames_dir = LIB / "_pipeline" / "frames" / CID
frames_dir.mkdir(parents=True)
(frames_dir / "00004.0s.jpg").write_bytes(b"\xff\xd8 fake jpeg")
sidecar = {
    "clip": CID, "shot_at": "2026-10-24T10:02:46", "folder": r"2026\2026-10-24",
    "probe": {"duration": 6.0, "width": 3840, "height": 2160, "fps": 29.97, "codec": "hevc", "bit_depth": 8},
    "frames": {"interval": 4.0, "size": 768, "items": [{"t": 4.0, "file": "00004.0s.jpg"}]},
    "transcript": {"segments": [{"start": 1.0, "end": 2.0, "text": "Look, a shark!"}]},
    "scenes": {"items": [{"start": 4.0, "end": 6.0, "caption": "A large shark glides over the tunnel"}]},
    "descriptions": {"claude-haiku-5-5": {"title": "Aquarium Tunnel Walk", "summary": "Sharks overhead.",
                                          "tags": ["aquarium"], "quality": "ok", "thumbnail_time": 4.0,
                                          "highlights": [{"start": 4, "end": 5, "score": 4, "reason": "Shark overhead"}]}},
}
(LIB / "_pipeline" / "sidecars").mkdir(parents=True)
(LIB / "_pipeline" / "sidecars" / f"{CID}.json").write_text(json.dumps(sidecar), encoding="utf-8")

server = webapp.AppServer(cfg, 0)
threading.Thread(target=server.serve_forever, daemon=True).start()
PORT = server.server_port


def get(path, host=f"127.0.0.1:{PORT}", headers=None, method="GET", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    conn.request(method, path, body=body, headers={"Host": host, **(headers or {})})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, dict(r.getheaders()), data


status, headers, page = get("/")
assert status == 200 and b"<title>Footage</title>" in page

status, _, body = get("/api/search?q=shark")
hits = json.loads(body)["hits"]
assert status == 200 and len(hits) == 1 and hits[0]["clip"] == CID
assert hits[0]["seek"] == 0.0, hits[0]["seek"]
assert [m["kind"] for m in hits[0]["moments"]] == ["speech", "highlight", "scene"], hits[0]["moments"]
assert "\u0002" in hits[0]["moments"][0]["text"], "match markers for the page to highlight"
assert hits[0]["thumb_url"] == f"/frames/{CID}/00004.0s.jpg"

status, _, body = get("/api/search?q=")
assert status == 200 and [h["clip"] for h in json.loads(body)["hits"]] == [CID], "empty search browses"
status, _, body = get("/api/days")
assert json.loads(body) == [{"day": "2026-10-24", "clips": 1, "folder": r"2026\2026-10-24"}]

status, _, body = get(f"/api/clip?id={CID}")
details = json.loads(body)
assert status == 200 and details["urls"] == {"preview": f"/media/{CID}/preview", "original": None}
assert details["sidecar"]["scenes"]["items"][0]["caption"].startswith("A large shark")
assert details["frames"][0]["url"] == f"/frames/{CID}/00004.0s.jpg"

size = (day / f"{STEM}.LRF").stat().st_size
status, headers, body = get(f"/media/{CID}/preview")
assert status == 200 and len(body) == size and headers["Accept-Ranges"] == "bytes"
status, headers, body = get(f"/media/{CID}/preview", headers={"Range": "bytes=100-199"})
assert status == 206 and len(body) == 100 and headers["Content-Range"] == f"bytes 100-199/{size}"
status, headers, body = get(f"/media/{CID}/preview", headers={"Range": "bytes=-50"})
assert status == 206 and len(body) == 50
status, _, _ = get(f"/media/{CID}/preview", headers={"Range": f"bytes={size + 10}-"})
assert status == 416
assert get(f"/media/{CID}/original")[0] == 404, "no original on disk"

assert get(f"/frames/{CID}/00004.0s.jpg")[2] == b"\xff\xd8 fake jpeg"
assert get(f"/frames/{quote('..')}/00004.0s.jpg")[0] == 404, "no path tricks"
assert get(f"/frames/{CID}/{quote('..%5Csidecars')}")[0] == 404
assert get("/api/clip?id=../../etc")[0] == 404

assert get("/api/search?q=shark", host="evil.example:80")[0] == 403, "DNS rebinding blocked"
assert get("/api/reveal", method="POST", body="{}")[0] == 403, "POST without the page's header"

server.shutdown()
server.server_close()
shutil.rmtree(HERE)
print("ALL CHECKS PASSED")
