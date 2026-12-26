"""Pull (nearly) everything from Garmin Connect into ./data as JSON.

data/days/YYYY-MM-DD.json        daily health/wellness metrics
data/activities/<id>.json        activity summary
data/activity_details/<id>.json  splits, HR zones, weather, strength sets, time-series
data/fit/<id>.zip                original FIT file (disable with GARMIN_SKIP_FIT=1)
data/global/<name>.json          profile, devices, records, gear, goals, badges, training status...
"""
import argparse
import base64
import io
import json
import os
import sys
import tarfile
import time
from datetime import date, timedelta
from pathlib import Path

from garminconnect import Garmin

from . import titles
from .store import activity_row

DATA_DIR = Path(os.environ.get("GARMIN_DATA_DIR", "data"))
TOKENSTORE = Path(os.environ.get("GARMINTOKENS", "~/.garminconnect")).expanduser()
SKIP_FIT = os.environ.get("GARMIN_SKIP_FIT") == "1"

# name -> (method, takes_date). Missing/unsupported ones are skipped and logged.
DAILY_METRICS = {
    "stats": "get_stats",
    "user_summary": "get_user_summary",
    "steps": "get_steps_data",
    "floors": "get_floors",
    "heart_rate": "get_heart_rates",
    "resting_hr": "get_rhr_day",
    "sleep": "get_sleep_data",
    "hrv": "get_hrv_data",
    "stress": "get_stress_data",
    "all_day_stress": "get_all_day_stress",
    "body_battery": "get_body_battery",
    "body_battery_events": "get_body_battery_events",
    "spo2": "get_spo2_data",
    "respiration": "get_respiration_data",
    "intensity_minutes": "get_intensity_minutes_data",
    "hydration": "get_hydration_data",
    "weigh_ins": "get_daily_weigh_ins",
    "body_composition": "get_body_composition",
    "training_readiness": "get_training_readiness",
    "training_status": "get_training_status",
    "max_metrics": "get_max_metrics",      # VO2max etc.
    "endurance_score": "get_endurance_score",
    "hill_score": "get_hill_score",
    "fitness_age": "get_fitnessage_data",
    "daily_events": "get_all_day_events",
}

# One-off / slowly-changing data, refreshed each run. (name, method, args)
GLOBAL_DATA = [
    ("profile", "get_user_profile", ()),
    ("settings", "get_userprofile_settings", ()),
    ("full_name", "get_full_name", ()),
    ("devices", "get_devices", ()),
    ("device_last_used", "get_device_last_used", ()),
    ("personal_records", "get_personal_record", ()),
    ("gear", "get_gear", ("__user_profile_pk__",)),
    ("goals_active", "get_goals", ("active",)),
    ("goals_future", "get_goals", ("future",)),
    ("goals_past", "get_goals", ("past",)),
    ("badges_earned", "get_earned_badges", ()),
    ("badges_available", "get_available_badges", ()),
    ("in_progress_badges", "get_in_progress_badges", ()),
    ("training_plans", "get_training_plans", ()),
    ("workouts", "get_workouts", ()),
    ("blood_pressure_recent", "get_blood_pressure", ("__recent__",)),
    ("lactate_threshold", "get_lactate_threshold", ()),
]

ACTIVITY_DETAILS = {
    "detail": "get_activity_details",        # time-series charts (HR, pace, GPS, power...)
    "info": "get_activity",
    "splits": "get_activity_splits",
    "typed_splits": "get_activity_typed_splits",
    "split_summaries": "get_activity_split_summaries",
    "hr_zones": "get_activity_hr_in_timezones",
    "power_zones": "get_activity_power_in_timezones",
    "weather": "get_activity_weather",
    "exercise_sets": "get_activity_exercise_sets",
    "gear": "get_activity_gear",
}


def get_client() -> Garmin:
    # Garmin rotates the refresh token on every renewal and the library saves the new one to
    # TOKENSTORE. In CI that dir is persisted between runs via actions/cache, so prefer it;
    # fall back to the seed bundle in GARMIN_TOKENS_B64 if there is no cache or it is dead.
    b64 = os.environ.get("GARMIN_TOKENS_B64")
    if (TOKENSTORE / "garmin_tokens.json").exists():
        try:
            g = Garmin()
            g.login(str(TOKENSTORE))
            return g
        except Exception as e:
            if not b64:
                raise
            print(f"cached tokens unusable ({type(e).__name__}); re-seeding from secret")
    if b64:
        b64 = "".join(ch for ch in b64 if ch.isascii() and not ch.isspace())  # drop BOM/newlines
        TOKENSTORE.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64)), mode="r:gz") as tar:
            tar.extractall(TOKENSTORE, filter="data")
    g = Garmin()
    g.login(str(TOKENSTORE))
    return g


def _canon(o):
    """Sort lists so Garmin's random list ordering doesn't create diffs."""
    if isinstance(o, dict):
        return {k: _canon(v) for k, v in o.items()}
    if isinstance(o, list):
        return sorted((_canon(v) for v in o), key=lambda v: json.dumps(v, sort_keys=True, default=str))
    return o


# global files whose list order is random and meaningless
CANON_GLOBAL = {"devices", "profile", "settings", "device_last_used"}


def write_json(path: Path, obj) -> None:
    if path.parent.name == "global" and path.stem in CANON_GLOBAL:
        obj = _canon(obj)
    path.parent.mkdir(parents=True, exist_ok=True)
    # sort_keys: Garmin returns fields in varying order; stable output avoids no-op commits
    path.write_text(json.dumps(obj, indent=1, ensure_ascii=False, default=str, sort_keys=True),
                    encoding="utf-8")


def call(g, method: str, *args):
    for attempt in range(3):  # retry transient timeouts
        try:
            return getattr(g, method)(*args)
        except Exception as e:
            if "timed out" not in str(e).lower() or attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def sync_day(g: Garmin, d: date, refresh_days: int = 3, force: bool = False) -> int:
    """Returns number of metrics fetched. Old days only fetch missing/empty metrics."""
    ds = d.isoformat()
    path = DATA_DIR / "days" / f"{ds}.json"
    out = {"date": ds}
    recent = (date.today() - d).days <= refresh_days
    if path.exists() and not force and not recent:
        out = json.loads(path.read_text(encoding="utf-8"))
    fetched = 0
    for key, method in DAILY_METRICS.items():
        if out.get(key) is not None:
            continue
        try:
            out[key] = call(g, method, ds)
            out.get("_errors", {}).pop(key, None)
        except Exception as e:
            out[key] = None
            out.setdefault("_errors", {})[key] = f"{type(e).__name__}: {e}"[:200]
        fetched += 1
        time.sleep(0.25)
    if not out.get("_errors"):
        out.pop("_errors", None)
    if d == date.today():  # current-day snapshot; history accrues daily + range dump in main()
        try:
            out["race_predictions"] = call(g, "get_race_predictions")
        except Exception as e:
            out.setdefault("_errors", {})["race_predictions"] = f"{type(e).__name__}: {e}"[:200]
    write_json(path, out)
    return fetched


def sync_global(g: Garmin) -> None:
    today = date.today()
    pk = None
    try:
        prof = g.client.connectapi("/userprofile-service/socialProfile")
        pk = prof.get("profileId") or prof.get("id") or prof.get("userProfilePK")
        write_json(DATA_DIR / "global" / "social_profile.json", prof)
    except Exception as e:
        print(f"  could not read profile id ({type(e).__name__}); gear will be skipped")
    for name, method, args in GLOBAL_DATA:
        try:
            if args == ("__user_profile_pk__",):
                if pk is None:
                    continue
                args = (pk,)
            elif args == ("__recent__",):
                args = ((today - timedelta(days=365)).isoformat(), today.isoformat())
            write_json(DATA_DIR / "global" / f"{name}.json", call(g, method, *args))
        except Exception as e:
            print(f"  global {name}: skipped ({type(e).__name__})")
        time.sleep(0.25)


def sync_activity_details(g: Garmin, aid: int, force: bool = False) -> None:
    path = DATA_DIR / "activity_details" / f"{aid}.json"
    if path.exists() and not force:
        return
    out = {"activityId": aid}
    for key, method in ACTIVITY_DETAILS.items():
        try:
            out[key] = call(g, method, aid)
        except Exception as e:
            out[key] = None
            out.setdefault("_errors", {})[key] = f"{type(e).__name__}: {e}"[:200]
        time.sleep(0.25)
    write_json(path, out)
    if not SKIP_FIT:
        fit = DATA_DIR / "fit" / f"{aid}.zip"
        if not fit.exists():
            try:
                data = g.download_activity(aid, dl_fmt=g.ActivityDownloadFormat.ORIGINAL)
                fit.parent.mkdir(parents=True, exist_ok=True)
                fit.write_bytes(data)
            except Exception as e:
                print(f"  fit {aid}: skipped ({type(e).__name__})")


def sync_activities(g: Garmin, start: date, end: date) -> int:
    acts = g.get_activities_by_date(start.isoformat(), end.isoformat())
    for a in acts:
        write_json(DATA_DIR / "activities" / f"{a['activityId']}.json", a)
        sync_activity_details(g, a["activityId"])
    if acts:  # prune activities deleted in Garmin (e.g. delete + re-upload) inside this window
        keep = {int(a["activityId"]) for a in acts}
        for p in (DATA_DIR / "activities").glob("*.json"):
            if int(p.stem) in keep:
                continue
            day = (json.loads(p.read_text(encoding="utf-8")).get("startTimeLocal") or "")[:10]
            if start.isoformat() <= day <= end.isoformat():
                for q in (p, DATA_DIR / "activity_details" / p.name, DATA_DIR / "fit" / f"{p.stem}.zip"):
                    q.unlink(missing_ok=True)
                print(f"pruned deleted activity {p.stem} ({day})")
    build_activity_index()
    return len(acts)


def build_activity_index() -> None:
    """Compact list of every activity, so the MCP server doesn't read each file."""
    rows = [activity_row(json.loads(p.read_text(encoding="utf-8")))
            for p in (DATA_DIR / "activities").glob("*.json")]
    rows.sort(key=lambda r: (r.get("start") or "", str(r.get("id"))), reverse=True)  # stable order
    write_json(DATA_DIR / "activities_index.json", rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7,
                    help="days back to refresh (default 7; overlap catches late watch syncs)")
    ap.add_argument("--start", help="YYYY-MM-DD, overrides --days (for backfill)")
    ap.add_argument("--end", help="YYYY-MM-DD, default today")
    ap.add_argument("--refresh-days", type=int, default=3,
                    help="days back that are always fully re-fetched (older days only fill gaps)")
    ap.add_argument("--force", action="store_true", help="re-fetch every metric for every day")
    ap.add_argument("--log", help="also append progress to this file")
    args = ap.parse_args()

    sys.stdout.reconfigure(line_buffering=True)  # progress shows up immediately when redirected
    sys.stderr.reconfigure(line_buffering=True)
    if args.log:
        log = open(args.log, "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stderr = log

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=args.days)

    g = get_client()
    sync_global(g)
    print("global data synced")
    d = start
    while d <= end:
        n = sync_day(g, d, args.refresh_days, args.force)
        print("synced", d, f"({n} metrics fetched)")
        d += timedelta(days=1)
    print("activities:", sync_activities(g, start, end))
    try:  # list auto-named activities for Claude to title (see titles.py); never breaks the sync
        titles.build_queue(DATA_DIR, start.isoformat(), end.isoformat())
    except Exception as e:
        print(f"title queue skipped ({type(e).__name__}: {e})")
    try:  # race prediction history for the window
        write_json(DATA_DIR / "global" / "race_predictions_daily.json",
                   g.get_race_predictions(start.isoformat(), end.isoformat(), "daily"))
    except Exception as e:
        print(f"race prediction history skipped ({type(e).__name__})")
    write_json(DATA_DIR / "last_sync.json", {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                             "start": start.isoformat(), "end": end.isoformat()})


if __name__ == "__main__":
    main()
