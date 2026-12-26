"""Auto-titling of Garmin activities, written by Claude through the MCP connector (no API key).

The sync only PREPARES work: data/title_queue.json lists activities that still have an automatic
Garmin name ("Berlin Running"...) with the stats, laps / exercise sets and recent activities
Claude needs. Claude reads it with the `untitled_activities` tool and answers with
`set_activity_title`, which starts a workflow that renames the activity in Garmin (this module's
`main`, run by GitHub Actions because only it has the Garmin login). Titles you wrote yourself are
never queued, and an existing Garmin description is never overwritten.
State: data/titled.json (activities already handled; the first run marks all existing ones).
"""
import json
import os
import re
from pathlib import Path

# Lap types that only appear in structured sessions; plain auto-laps don't have them.
SESSION_TYPES = {"WARMUP", "INTERVAL", "RECOVERY", "REST", "COOLDOWN"}
MAX_DESC = 2000
LABELS = {"WARMUP": "Warm-up", "COOLDOWN": "Cool-down", "RECOVERY": "Recovery",
          "REST": "Rest", "INTERVAL": "Rep", "ACTIVE": "Rep"}


def clock(seconds) -> str:
    m, s = divmod(round(seconds), 60)
    return f"{m}:{s:02d}"


def pace(metres, seconds):
    return f"{clock(seconds / (metres / 1000))}/km" if metres else None


def workout_lines(laps: list) -> list[str]:
    """Per-lap breakdown, or [] if this wasn't a structured session."""
    if not any(l.get("intensityType") in SESSION_TYPES for l in laps):
        return []
    lines, rep, strides = [], 0, 0
    for lap in laps:
        dist, dur = lap.get("distance") or 0, lap.get("duration") or 0
        label = LABELS.get(lap.get("intensityType"), "Lap")
        if label == "Rep" and dur <= 30:  # 20-30 s bursts are strides, not the main set
            strides += 1
            label = f"Stride {strides}"
        elif label == "Rep":
            rep += 1
            label = f"Rep {rep}"
        parts = [f"{dist / 1000:.2f} km", clock(dur)]
        if dist:
            parts.append(pace(dist, dur))
        if lap.get("averageHR"):
            parts.append(f"HR {round(lap['averageHR'])}" + (f"/{round(lap['maxHR'])}" if lap.get("maxHR") else ""))
        lines.append(f"{label}: " + ", ".join(parts))
    return lines


def km_lines(laps: list) -> list[str]:
    """Per-kilometre splits of a plain run (context for the analysis, not added to the description)."""
    out = []
    for i, lap in enumerate(laps, 1):
        dist, dur = lap.get("distance") or 0, lap.get("duration") or 0
        if dist < 200:
            continue
        parts = [f"{dist / 1000:.2f} km", pace(dist, dur)]
        if lap.get("averageHR"):
            parts.append(f"HR {round(lap['averageHR'])}/{round(lap.get('maxHR') or 0)}")
        if lap.get("averageRunCadence"):
            parts.append(f"cadence {round(lap['averageRunCadence'])}")
        out.append(f"{i}: " + ", ".join(parts))
    return out


def exercise_lines(sets: list) -> list[str]:
    """One line per exercise: set count, then reps (and weight) for each set."""
    done = {}
    for s in sets:
        if s.get("setType") != "ACTIVE":
            continue
        best = max(s.get("exercises") or [{}], key=lambda e: e.get("probability") or 0)
        key = best.get("name") or best.get("category") or "UNKNOWN"
        reps = s.get("repetitionCount")
        text = f"{reps} reps" if reps else clock(s.get("duration") or 0)
        if (s.get("weight") or 0) > 0:  # Garmin stores grams
            text += f" @ {s['weight'] / 1000:g} kg"
        done.setdefault(key, []).append(text)
    return [f"{'Unidentified exercise' if k == 'UNKNOWN' else k.replace('_', ' ').capitalize()}: "
            f"{len(v)} {'set' if len(v) == 1 else 'sets'} ({', '.join(v)})"
            for k, v in done.items()]


def is_auto_name(a: dict) -> bool:
    name, place = a.get("activityName") or "", a.get("locationName")
    sport = (r"(Running|Trail Running|Track Running|Treadmill Running|Cycling|Walking|Hiking|"
             r"Strength|Strength Training)")
    if re.fullmatch(sport, name):
        return True
    if place and re.fullmatch(re.escape(place) + " " + sport, name):
        return True
    # Garmin names structured workouts "<place> - <workout name>"
    return bool(place and a.get("workoutId") and name.startswith(f"{place} - "))


def stats(a: dict) -> dict:
    dist, dur = a.get("distance") or 0, a.get("movingDuration") or a.get("duration") or 0
    out = {
        "garmin_name": a.get("activityName"),
        "sport": (a.get("activityType") or {}).get("typeKey"),
        "start_local": a.get("startTimeLocal"),
        "distance_km": round(dist / 1000, 2),
        "moving_time": clock(dur),
        "avg_pace": pace(dist, dur),
        "avg_hr": a.get("averageHR"),
        "max_hr": a.get("maxHR"),
        "elevation_gain_m": a.get("elevationGain"),
        "training_load": round(a["activityTrainingLoad"]) if a.get("activityTrainingLoad") else None,
        "aerobic_te": round(a["aerobicTrainingEffect"], 1) if a.get("aerobicTrainingEffect") else None,
        "anaerobic_te": round(a["anaerobicTrainingEffect"], 1) if a.get("anaerobicTrainingEffect") else None,
        "te_label": a.get("trainingEffectLabel"),
        "cadence_spm": round(a["averageRunningCadenceInStepsPerMinute"])
        if a.get("averageRunningCadenceInStepsPerMinute") else None,
        "avg_power_w": round(a["avgPower"]) if a.get("avgPower") else None,
        "vo2max": a.get("vO2MaxValue"),
        "body_battery_change": a.get("differenceBodyBattery"),
        "temp_c": [a.get("minTemperature"), a.get("maxTemperature")]
        if a.get("minTemperature") is not None else None,
        "minutes_in_hr_zone": {f"z{i}": round(a[f"hrTimeInZone_{i}"] / 60, 1) for i in range(1, 6)
                               if a.get(f"hrTimeInZone_{i}")} or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def _read(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def _lines(a: dict, details: dict) -> tuple[bool, list[str]]:
    gym = (a.get("activityType") or {}).get("typeKey") == "strength_training"
    if gym:
        return True, exercise_lines((details.get("exercise_sets") or {}).get("exerciseSets") or [])
    return False, workout_lines((details.get("splits") or {}).get("lapDTOs") or [])


def build_queue(data_dir: Path, start: str, end: str) -> int:
    """Write data/title_queue.json: untitled auto-named activities in start..end. Returns its size."""
    state_path = data_dir / "titled.json"
    state = _read(state_path)
    acts = sorted((a for a in (_read(p) for p in (data_dir / "activities").glob("*.json")) if a),
                  key=lambda a: a.get("startTimeLocal") or "", reverse=True)  # newest first
    if state is None:  # first run: don't queue history
        _write(state_path, {"seen": sorted(str(a["activityId"]) for a in acts)})
        _write(data_dir / "title_queue.json", [])
        print(f"titles: first run, marked {len(acts)} existing activities as done")
        return 0
    seen = set(state["seen"])
    queue = []
    for i, a in enumerate(acts):
        aid = str(a["activityId"])
        day = (a.get("startTimeLocal") or "")[:10]
        if aid in seen or not (start <= day <= end):
            continue
        if not is_auto_name(a):  # you already named it
            seen.add(aid)
            continue
        gym, lines = _lines(a, _read(data_dir / "activity_details" / f"{aid}.json") or {})
        item = {"activity_id": int(aid), "activity": stats(a),
                "previous_activities": [stats(r) for r in acts[i + 1:] if r.get("activityType") == a.get("activityType")][:5]}
        if lines:  # appended to the description automatically; don't repeat them
            item["gym_exercises" if gym else "workout_laps"] = lines
        details = _read(data_dir / "activity_details" / f"{aid}.json") or {}
        w = details.get("weather") or {}
        if w.get("temp") is not None:  # Garmin reports this in Fahrenheit
            item["weather"] = {"temp_c": round((w["temp"] - 32) * 5 / 9), "humidity_pct": w.get("relativeHumidity")}
        if not gym and not lines:
            item["km_splits"] = km_lines((details.get("splits") or {}).get("lapDTOs") or [])
        queue.append(item)
    _write(state_path, {"seen": sorted(seen)})
    _write(data_dir / "title_queue.json", queue)
    print(f"titles: {len(queue)} activities waiting for a title")
    return len(queue)


def apply(g, data_dir: Path, aid: str, title: str, blurb: str) -> None:
    """Rename the activity in Garmin, add the description if it has none, update local copies."""
    path = data_dir / "activities" / f"{aid}.json"
    a = _read(path)
    if a is None:
        raise SystemExit(f"activity {aid} not found in data/activities")
    details = _read(data_dir / "activity_details" / f"{aid}.json") or {}
    _, lines = _lines(a, details)
    title = title.strip()[:100]
    tail = "\n".join(lines)
    blurb = blurb.strip()[:max(0, MAX_DESC - len(tail) - 2)]  # stay within Garmin's description limit
    description = "\n\n".join(x for x in (blurb, tail) if x)
    g.set_activity_name(aid, title)
    wrote = False
    if description and not a.get("description") and not (details.get("info") or {}).get("description"):
        try:  # the library has no method for this; same endpoint as the rename
            g.client.put("connectapi", f"{g.garmin_connect_activity}/{aid}",
                         json={"activityId": int(aid), "description": description}, api=True)
            wrote = True
        except Exception as e:
            print(f"titles: {aid}: title saved, Garmin refused the description ({type(e).__name__})")
    a["activityName"] = title  # keep local copies in step with Garmin
    _write(path, a)
    if details.get("info"):
        details["info"]["activityName"] = title
        if wrote:
            details["info"]["description"] = description
        _write(data_dir / "activity_details" / f"{aid}.json", details)
    state = _read(data_dir / "titled.json") or {"seen": []}
    state["seen"] = sorted(set(state["seen"]) | {str(aid)})
    state.setdefault("titles", {})[str(aid)] = {"title": title, "description": description}  # saved analysis
    _write(data_dir / "titled.json", state)
    queue = [q for q in (_read(data_dir / "title_queue.json") or []) if str(q["activity_id"]) != str(aid)]
    _write(data_dir / "title_queue.json", queue)
    print(f"titles: {aid} renamed to {title!r}" + ("" if wrote else " (description unchanged)"))


def main() -> None:
    """Workflow entry point: apply TITLE_ID / TITLE_TEXT / TITLE_DESC from the environment."""
    from .sync import DATA_DIR, build_activity_index, get_client
    aid, title = os.environ.get("TITLE_ID", "").strip(), os.environ.get("TITLE_TEXT", "").strip()
    if not aid.isdigit() or not title:
        raise SystemExit("TITLE_ID (numeric) and TITLE_TEXT are required")
    apply(get_client(), DATA_DIR, aid, title, os.environ.get("TITLE_DESC", ""))
    build_activity_index()
