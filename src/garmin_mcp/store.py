"""Data access for the MCP server.

Local mode  (no GITHUB_TOKEN): reads JSON files from GARMIN_DATA_DIR.
Hosted mode (GITHUB_TOKEN set): reads live from the private GitHub repo, so new data shows up
as soon as the sync workflow commits it, with no redeploy. Also exposes the GitHub Actions
calls behind the sync_now / sync_status tools.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = os.environ.get("GITHUB_REPO", "")
BRANCH = os.environ.get("GITHUB_BRANCH", "main")
TOKEN = os.environ.get("GITHUB_TOKEN")
TTL = float(os.environ.get("GARMIN_CACHE_TTL", "90"))
LOCAL = Path(os.environ.get("GARMIN_DATA_DIR", "data")).resolve()
API = "https://api.github.com"
WORKFLOW = "sync.yml"

_cache: dict = {}  # path -> (fetched_at, etag, bytes|None)
_lock = threading.Lock()


def remote() -> bool:
    return bool(TOKEN)


def source() -> str:
    return f"github:{REPO}@{BRANCH} (live)" if remote() else f"local:{LOCAL}"


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def _gh(method: str, path: str, body=None, accept="application/vnd.github+json", etag=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, method=method, data=data)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "garmin-mcp")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if etag:
        req.add_header("If-None-Match", etag)
    return urllib.request.urlopen(req, timeout=30)


def _cached_get(path: str, accept: str) -> bytes | None:
    now = time.time()
    with _lock:
        hit = _cache.get(path)
    if hit and now - hit[0] < TTL:
        return hit[2]
    try:
        r = _gh("GET", path, accept=accept, etag=hit[1] if hit else None)
        data, etag = r.read(), r.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304 and hit:  # unchanged; conditional requests don't count against rate limits
            data, etag = hit[2], hit[1]
        elif e.code == 404:
            data, etag = None, None
        else:
            raise
    with _lock:
        _cache[path] = (now, etag, data)
    return data


def read_json(rel: str):
    """Parsed JSON for data/<rel>, or None if missing."""
    if remote():
        path = f"/repos/{REPO}/contents/data/{urllib.parse.quote(rel)}?ref={urllib.parse.quote(BRANCH)}"
        raw = _cached_get(path, "application/vnd.github.raw+json")
        return json.loads(raw) if raw is not None else None
    p = LOCAL / rel
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def list_stems(subdir: str) -> list[str]:
    """File names (without .json) in data/<subdir>."""
    if remote():
        raw = _cached_get(f"/repos/{REPO}/git/trees/{urllib.parse.quote(BRANCH)}?recursive=1",
                          "application/vnd.github+json")
        tree = json.loads(raw)["tree"] if raw else []
        prefix = f"data/{subdir}/"
        return sorted(Path(t["path"]).stem for t in tree
                      if t["type"] == "blob" and t["path"].startswith(prefix)
                      and t["path"].endswith(".json") and "/" not in t["path"][len(prefix):])
    return sorted(p.stem for p in (LOCAL / subdir).glob("*.json"))


def pmap(fn, items):
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(fn, items))


def activity_row(a: dict) -> dict:
    """Compact activity summary used by list_activities and the activities index."""
    return {
        "id": a.get("activityId"), "start": a.get("startTimeLocal"),
        "type": (a.get("activityType") or {}).get("typeKey"),
        "name": a.get("activityName"),
        "distance_km": round(a["distance"] / 1000, 2) if a.get("distance") else None,
        "duration_min": round(a["duration"] / 60, 1) if a.get("duration") else None,
        "avg_hr": a.get("averageHR"), "max_hr": a.get("maxHR"),
        "calories": a.get("calories"), "elevation_gain_m": a.get("elevationGain"),
        "pr": a.get("pr"),
    }


# ---- GitHub Actions (sync_now / sync_status) ----

def latest_runs(n: int = 3) -> list[dict]:
    r = _gh("GET", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page={n}")
    return [{"id": x["id"], "status": x["status"], "conclusion": x["conclusion"],
             "event": x["event"], "created_at": x["created_at"], "url": x["html_url"]}
            for x in json.loads(r.read())["workflow_runs"]]


def dispatch_sync(inputs: dict | None = None) -> None:
    body = {"ref": BRANCH}
    if inputs:
        body["inputs"] = inputs
    _gh("POST", f"/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches", body=body)
