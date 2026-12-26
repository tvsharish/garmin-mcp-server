"""MCP server exposing synced Garmin data (read-only) to Claude, plus a sync trigger."""
import os
import urllib.error
from datetime import date, timedelta
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from . import store

mcp = FastMCP("garmin")


def _slim(obj, max_list: int = 40):
    """Drop long time-series arrays so responses stay small."""
    if isinstance(obj, dict):
        return {k: _slim(v, max_list) for k, v in obj.items()}
    if isinstance(obj, list):
        if len(obj) > max_list:
            return f"<{len(obj)} items omitted; call with full=True>"
        return [_slim(v, max_list) for v in obj]
    return obj


def _load_day(d: str) -> dict | None:
    return store.read_json(f"days/{d}.json")


def _days_between(start: date, end: date) -> list[dict]:
    dates = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    return [d for d in store.pmap(_load_day, dates) if d]


def _first(*vals):
    return next((v for v in vals if v is not None), None)


def _day_digest(day: dict) -> dict:
    s = day.get("stats") or {}
    sl = (day.get("sleep") or {}).get("dailySleepDTO") or {}
    hrv = (day.get("hrv") or {}).get("hrvSummary") or {}
    return {
        "date": day["date"],
        "steps": s.get("totalSteps"),
        "calories": s.get("totalKilocalories"),
        "resting_hr": _first(s.get("restingHeartRate"), (day.get("heart_rate") or {}).get("restingHeartRate")),
        "avg_stress": s.get("averageStressLevel"),
        "body_battery_high": s.get("bodyBatteryHighestValue"),
        "body_battery_low": s.get("bodyBatteryLowestValue"),
        "sleep_hours": round(sl["sleepTimeSeconds"] / 3600, 2) if sl.get("sleepTimeSeconds") else None,
        "sleep_score": ((sl.get("sleepScores") or {}).get("overall") or {}).get("value"),
        "hrv_last_night_avg": hrv.get("lastNightAvg"),
        "hrv_status": hrv.get("status"),
    }


@mcp.tool()
def data_coverage() -> dict:
    """Which dates and how many activities are available, when data was last synced, and where
    the data is read from. Call sync_now to refresh from Garmin."""
    days = store.list_stems("days")
    return {
        "first_day": days[0] if days else None,
        "last_day": days[-1] if days else None,
        "day_count": len(days),
        "activity_count": len(store.list_stems("activities")),
        "last_sync": store.read_json("last_sync.json"),
        "source": store.source(),
    }


@mcp.tool()
def get_day(day: str, full: bool = False) -> dict:
    """All wellness data for one date (YYYY-MM-DD): stats, sleep, HRV, stress, body battery,
    heart rate, SpO2, respiration, training readiness. Long time-series are omitted unless full=True."""
    d = _load_day(day)
    if d is None:
        return {"error": f"no data for {day}"}
    return d if full else _slim(d)


@mcp.tool()
def daily_digest(start: str | None = None, end: str | None = None) -> list[dict]:
    """One compact row per day (steps, resting HR, stress, body battery, sleep, HRV) for a range.
    Defaults to the last 14 days. Best starting point for trend questions."""
    e = date.fromisoformat(end) if end else date.today()
    s = date.fromisoformat(start) if start else e - timedelta(days=13)
    return [_day_digest(d) for d in _days_between(s, e)]


@mcp.tool()
def list_activities(start: str | None = None, end: str | None = None,
                    activity_type: str | None = None, limit: int = 50) -> list[dict]:
    """Activity summaries (newest first), optionally filtered by date range (YYYY-MM-DD) and
    type key such as 'running', 'cycling', 'strength_training'."""
    rows = store.read_json("activities_index.json")
    if rows is None:  # index not built yet: fall back to reading every summary
        acts = store.pmap(lambda i: store.read_json(f"activities/{i}.json"), store.list_stems("activities"))
        rows = [store.activity_row(a) for a in acts if a]
    out = []
    for r in rows:
        day = (r.get("start") or "")[:10]
        if start and day < start or end and day > end or activity_type and r.get("type") != activity_type:
            continue
        out.append(r)
    out.sort(key=lambda r: r.get("start") or "", reverse=True)
    return out[:limit]


@mcp.tool()
def get_activity(activity_id: int, include_details: bool = True, full: bool = False) -> dict:
    """Everything stored for one activity: summary plus splits, HR zones, weather, strength sets
    and time-series. Long time-series are omitted unless full=True."""
    aid = int(activity_id)
    summary = store.read_json(f"activities/{aid}.json")
    if summary is None:
        return {"error": "not found"}
    out = {"summary": summary}
    if include_details:
        details = store.read_json(f"activity_details/{aid}.json")
        if details is not None:
            out["details"] = details
    return out if full else _slim(out)


@mcp.tool()
def get_global(name: str | None = None) -> dict:
    """Non-daily data: profile, settings, devices, personal_records, gear, goals_*, badges_*,
    training_plans, workouts, lactate_threshold... Omit name to list what's available."""
    names = store.list_stems("global")
    if not name:
        return {"available": names}
    data = store.read_json(f"global/{Path(name).name}.json")
    return _slim(data) if data is not None else {"error": "not found", "available": names}


@mcp.tool()
def get_metric_series(metric: str, start: str | None = None, end: str | None = None) -> list[dict]:
    """Raw per-day value of one top-level daily metric (e.g. 'training_status', 'max_metrics',
    'weigh_ins', 'hydration', 'spo2') across a range. Default last 30 days."""
    e = date.fromisoformat(end) if end else date.today()
    s = date.fromisoformat(start) if start else e - timedelta(days=29)
    return [{"date": d["date"], "value": _slim(d[metric])}
            for d in _days_between(s, e) if d.get(metric) is not None]


_ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}


@mcp.tool()
def sync_now() -> dict:
    """Start a fresh sync from Garmin Connect (GitHub Actions). Takes about 1-2 minutes; call
    sync_status to see when it finished. Sync your watch to Garmin Connect (phone app) first,
    since only data already uploaded to Garmin can be fetched."""
    if not store.remote():
        return {"error": "sync_now needs GITHUB_TOKEN (hosted mode)"}
    try:
        runs = store.latest_runs(5)
        active = [r for r in runs if r["status"] in _ACTIVE]
        if active:
            return {"started": False, "reason": "a sync is already queued or running", "run": active[0]}
        store.dispatch_sync()
    except urllib.error.HTTPError as e:
        hint = " (token needs Actions: read & write on the repo)" if e.code in (401, 403, 404) else ""
        return {"error": f"GitHub API {e.code}{hint}"}
    return {"started": True, "next": "Wait ~1-2 minutes, then call sync_status."}


@mcp.tool()
def sync_status() -> dict:
    """Status of the most recent sync runs (queued / in_progress / completed + success or failure)
    and the last-sync timestamp stored with the data."""
    if not store.remote():
        return {"error": "sync_status needs GITHUB_TOKEN (hosted mode)"}
    try:
        runs = store.latest_runs(3)
    except urllib.error.HTTPError as e:
        return {"error": f"GitHub API {e.code}"}
    if runs and runs[0]["status"] == "completed":
        store.clear_cache()  # pick up the newly committed data immediately
    return {"runs": runs, "last_sync": store.read_json("last_sync.json")}


@mcp.tool()
def untitled_activities() -> dict:
    """Activities that still have an automatic Garmin name ("Berlin Running"), each with stats
    (training load/effect, cadence, HR zones, temperature, weather), km splits or workout laps /
    gym exercises, and the previous activities. For each one write a title (max 60 chars, hopeful
    with a quirky twist, never mocking) and a short analysis as the description, then call
    set_activity_title. Description = plain text under ~900 characters: a one-line verdict, then what
    the numbers show (pace and HR control across splits or reps, cadence, heat/humidity, training
    load and effect), a comparison with a similar recent activity from previous_activities, and one
    line on recovery. Use only the data given: never invent plans, targets or facts; keep advice
    generic. Gym sessions: base the title on the exercises. Don't repeat workout_laps or
    gym_exercises in the description: they are appended automatically (stage pace, sets x reps)."""
    q = store.read_json("title_queue.json")
    if q is None:
        return {"error": "no title queue yet; run sync_now first"}
    return {"count": len(q), "activities": q}


@mcp.tool()
def set_activity_title(activity_id: int, title: str, description: str = "") -> dict:
    """Rename an activity in Garmin Connect (runs a GitHub workflow, ~1 minute; Garmin then sends
    it to Strava only if Strava hasn't already imported it). An existing Garmin description is
    never overwritten. Always confirm with the user before renaming an activity they named themselves."""
    if not store.remote():
        return {"error": "set_activity_title needs GITHUB_TOKEN (hosted mode)"}
    title = title.strip()
    if not title or len(title) > 100:
        return {"error": "title must be 1-100 characters"}
    try:
        store.dispatch_sync({"title_id": str(int(activity_id)), "title_text": title,
                             "title_desc": description.strip()[:2000]})
    except urllib.error.HTTPError as e:
        return {"error": f"GitHub API {e.code}"}
    return {"started": True, "next": "Call sync_status in about a minute to confirm it finished."}


def main() -> None:
    token = os.environ.get("MCP_PATH_TOKEN")
    if token or os.environ.get("PORT"):
        # Hosted mode (Render): streamable HTTP served only under a secret path.
        if not token or len(token) < 24:
            raise SystemExit("Set MCP_PATH_TOKEN to a random string of 24+ chars")
        mcp.settings.host = "0.0.0.0"
        mcp.settings.port = int(os.environ.get("PORT", "8080"))
        mcp.settings.stateless_http = True
        mcp.settings.streamable_http_path = f"/{token}/mcp"
        try:  # the URL path is the credential, and the SDK may enforce a Host allowlist
            mcp.settings.transport_security = None
        except Exception:
            pass
        mcp.run(transport="streamable-http")
    else:
        mcp.run()  # local stdio


if __name__ == "__main__":
    main()
