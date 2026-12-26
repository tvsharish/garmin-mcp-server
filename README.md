# garmin-mcp-server

An MCP server (Python) that exposes your own Garmin Connect data to Claude: daily health metrics, activities, and tools to sync and rename activities.

> **Public copy, code only.** No data and no history are included. Run it against your own Garmin account.
> Keep your synced `data/` in a **private** repo or local folder; it contains health data. The workflow here uploads data as a short-lived
> artifact instead of committing it. Set `GITHUB_REPO` to your own private data repo if you host the server.

Garmin Connect → JSON files → MCP server → Claude.

- `garmin-login` one-time login (supports MFA), produces a token bundle
- `garmin-sync` pulls everything into `data/`: ~25 daily health metrics (sleep, HRV, stress, body battery,
  SpO2, respiration, weight/body comp, training readiness/status, VO2max, race predictions...), every activity
  with splits/HR zones/weather/strength sets/time-series + original FIT file, and profile/devices/records/gear/goals/badges
- `garmin-mcp` MCP server (stdio) exposing: `data_coverage`, `daily_digest`, `get_day`, `get_metric_series`,
  `list_activities`, `get_activity`, `get_global`
- `.github/workflows/sync.yml` runs on a schedule (re-syncing the last 7 days) and uploads `data/` as an artifact
  (set `GARMIN_SKIP_FIT=1` to skip FIT files if the repo gets too big)

**Use a PRIVATE GitHub repo** — `data/` contains your health data.

## Setup

```powershell
cd garmin-mcp
pip install -e .
garmin-login                 # enter email, password, MFA code
garmin-sync --start 2024-01-01   # backfill (locally, once)
```

### Automatic refresh via GitHub
1. Create a private repo, push this folder.
2. Add repo secret `GARMIN_TOKENS_B64` = contents of `~/garmin_tokens_b64.txt` (then delete the file).
3. Actions → "Sync Garmin data" → Run workflow. For your own runner, set `runs-on: self-hosted`.
4. Locally, `git pull` to get fresh data (or run `garmin-sync` directly).

Garmin sometimes blocks cloud IPs; if the hosted runner fails to log in, use a self-hosted runner on your PC.
The first full backfill is slow (many API calls per day/activity); run it locally, not in CI.
Tokens last about a year; re-run `garmin-login` and update the secret when they expire.

## Hosted server (Render) reads GitHub live

Render does not bake the data in: it reads `data/` from this private repo through the GitHub API
(cached ~90 s), so new data is visible as soon as the sync workflow commits it. Data commits do not
trigger a Render redeploy (`buildFilter` in `render.yaml`).

Render environment variables:
- `MCP_PATH_TOKEN` secret URL path token
- `GITHUB_REPO` `<your-user>/<your-private-data-repo>`
- `GITHUB_TOKEN` fine-grained token, this repo only: **Contents: read** + **Actions: read & write**

Extra MCP tools: `sync_now` (starts the GitHub workflow, ~1-2 min) and `sync_status`.
Without `GITHUB_TOKEN` the server reads local files (stdio mode).

## Auto titles (Claude writes them, no API key)

Each sync lists activities that still have an automatic Garmin name ("Berlin Running") in
`data/title_queue.json`, with stats, per-lap breakdown for structured workouts, sets/reps for gym
sessions and your previous activities. In Claude, ask "title my new activities": it calls
`untitled_activities`, writes a title and short description, and `set_activity_title` starts the
workflow that renames the activity in Garmin (needs the Actions write permission already used by
`sync_now`). Your own titles are never queued and an existing Garmin description is never
overwritten. The first sync only marks existing activities as done. Garmin pushes to Strava as soon
as the watch syncs, so the rename may not reach Strava.

## Connect to Claude

Claude Code:
```powershell
claude mcp add garmin -e GARMIN_DATA_DIR=C:\path\to\garmin-mcp\data -- garmin-mcp
```

Claude Desktop (`claude_desktop_config.json`):
```json
{ "mcpServers": { "garmin": {
  "command": "garmin-mcp",
  "env": { "GARMIN_DATA_DIR": "C:\\path\\to\\garmin-mcp\\data" } } } }
```

Then ask: "How has my HRV and sleep trended over the last 30 days?"
