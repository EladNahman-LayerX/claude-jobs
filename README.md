# claude-jobs

A tiny, local macOS tool: a **launchd-driven runner + an always-up read-only web dashboard** that runs headless `claude -p` jobs on a schedule, using your full local Claude setup (skills, memory, rules). One Python stdlib script (`jobs.py`) is both the runner and the dashboard. Jobs are plain JSON files authored by a Claude skill. Nothing to deploy; no database; the only external piece is `terminal-notifier` (one `brew install`) for click-through notifications.

Bring your own **skills** and **jobs** — this is the scheduler engine; what each job *does* is whatever skill its prompt invokes.

## Why

You want certain Claude tasks to run on a schedule, unattended, with the context that only exists on your machine — your personal skills, native memory, and rules — none of which exist on a cloud runner. So run it locally, and accept that "unattended" means "whenever your Mac is on" (a missed hourly tick fires once on the next wake, so a weekly job runs every week in practice).

## Requirements

- macOS (uses launchd, keychain, `pbpaste`-free; tested on Apple Silicon).
- The `claude` CLI, logged in (subscription or API-key auth).
- `python3` (the system `/usr/bin/python3` is fine — stdlib only).
- Optional: `terminal-notifier` (`brew install terminal-notifier`) for clickable notifications; falls back to `osascript` banners.

## Install

```sh
git clone https://github.com/EladNahman-LayerX/claude-jobs ~/claude-jobs
cd ~/claude-jobs
./install.sh
```

The installer is idempotent. It resolves `python3`/`claude` for this machine, installs two user LaunchAgents (`com.claude-jobs.tick` hourly, `com.claude-jobs.serve` KeepAlive), links any skills under `skills/` into `~/.claude/skills`, optionally installs `terminal-notifier`, and brings the dashboard up at **http://localhost:8787**.

`./install.sh uninstall` removes the agents (leaves `jobs/` and `runs/` intact).

## How it works

- **`tick`** (hourly, + once on wake): reconciles orphaned runs, then runs each enabled job that's **due** (its scheduled fire time has passed and it hasn't run since). Jobs run **sequentially, single-flight** — one global lock, no overlapping ticks, no double token-burn. A run missed because the Mac was asleep fires on the next wake and is tagged `late`.
- **Isolated worktree per run**: the runner keeps one warm base clone per repo and gives each run its own **disposable git worktree detached at `origin/<default-branch>`**, discarded afterward. Your live working tree is never touched; runs can't corrupt each other; the job always sees current `main`.
- **The run**: `claude -p "<prompt>" --output-format json --permission-mode bypassPermissions --add-dir <worktree>`, with env vars set so the skill writes its report into the run dir (below). Token usage, cost, duration, and commit are parsed into the run record.
- **Notify**: per the job's `notify`, a `terminal-notifier` alert that click-opens the report (success) or the run page (failure).
- **Dashboard**: three read-only views — jobs list, job detail + token-trend, run summary (links to the full report). A **heartbeat** shows the last tick and flags red if ticks stop.

## Writing a job

Jobs are plain files under `jobs/<name>.json`, created by the bundled **`/jobs` skill** (the only mutation path — the dashboard stays read-only). Minimal:

```json
{ "prompt": "/my-skill Review this repo and write a report. Unattended claude-jobs run.",
  "schedule": "weekly Mon 09:00",
  "cwd": "~/code/my-repo" }
```

Schema: `prompt` + `schedule` required; optional `cwd`, `enabled` (default true), `notify` (`always` | `on-failure` | `on-finding`), `timeout` (`30m`), `model` (pin e.g. `"sonnet"` for cost control). Schedules: `daily HH:MM`, `weekly <Dow> HH:MM`, `biweekly <Dow> HH:MM`.

The **`prompt` must start with the `/skill` slash form** to load a skill headless — a natural-language "use the X skill" does not.

## Bring your own skill — the headless contract

A job's prompt invokes one of *your* skills. For it to work unattended, the skill must be **headless-aware**:

- Write its output HTML to the file named by **`$CLAUDE_JOBS_REPORT_PATH`** — do **not** `open` it, do **not** ask questions, do **not** wait for input (there's no human in the session).
- Finish by printing `REPORT_WRITTEN <path>` and, if it has a findings/candidate count, `CANDIDATES <n>` (surfaced on the dashboard; also drives `notify: on-finding`).

Env vars the runner provides to every job:

| Var | Use |
|---|---|
| `CLAUDE_JOBS_REPORT_PATH` | where the skill writes its report HTML |
| `CLAUDE_JOBS_RUN_DIR` | this run's directory (scratch space, artifacts) |
| `CLAUDE_JOBS_HOME` | the claude-jobs repo root (find bundled helper scripts) |
| `CLAUDE_JOBS_TQ_BUDGET_FILE` | a per-run JSON budget (`{"remaining": N}`) a tool can decrement to bound its own queries |

A simple pattern: gate the skill's headless behaviour on `CLAUDE_JOBS_REPORT_PATH` being set, so the same skill stays interactive when you run it by hand.

## Worked example — an investigation sweep

A good fit for this engine is a recurring **investigation**: a job that looks at some data you own (metrics, logs, a CI history, a queue — anything a CLI can query) and reports *only what's worth a human looking at*. The job itself is tiny:

```json
{ "prompt": "/my-investigation Sweep the data I own and report only findings. Unattended claude-jobs run.",
  "schedule": "daily 08:00",
  "cwd": "~/code/my-repo",
  "enabled": false,
  "notify": "on-finding",
  "model": "sonnet" }
```

All the substance lives in the skill it invokes (`/my-investigation`), which follows a token-efficient shape — **code gathers, Claude reasons**:

1. **Prep (code, no tokens).** A bundled script queries your data source and shrinks the raw firehose into a small **evidence pack** (summaries, deltas, a few samples) written to `$CLAUDE_JOBS_RUN_DIR`. Raw data stays out of Claude's context.
2. **Reason (Claude).** Claude reads the pack and judges what's off — including things no fixed threshold would catch — and **drills deeper** with more read-only queries when a hunch warrants it, bounded by the per-run budget in `$CLAUDE_JOBS_TQ_BUDGET_FILE` (decrement it per query; stop when it's exhausted).
3. **Report (code).** Claude writes a compact findings JSON; a render script turns it into the HTML report at `$CLAUDE_JOBS_REPORT_PATH`. It prints `REPORT_WRITTEN <path>` and `CANDIDATES <n>`.

With `notify: on-finding`, a quiet day pings nothing; a day with findings click-opens the report. `model: sonnet` keeps a daily job cheap. This "code-preps → Claude-reasons → budgeted drill-down" pattern is the difference between a report and an **investigation** — and it's what the engine's env contract (above) is designed to support. Wire the prep/render scripts and the queries to whatever data source is yours.

## Commands

```sh
python3 jobs.py tick          # dispatch due jobs (launchd runs this)
python3 jobs.py serve         # dashboard (launchd keeps this up)
python3 jobs.py run <name>    # force one job now (ignores schedule/enabled) — spends tokens
python3 jobs.py status        # terminal summary + heartbeat
```

## Portability

Works on any Mac / any Claude account — `claude` is auto-resolved and nothing hardcodes an account. Per-machine settings go in a gitignored **`config.local.json`** (see `config.local.json.example`): `claude_bin`, `port`, `default_branch`, `retention`. Precedence: `CLAUDE_JOBS_*` env var > `config.local.json` > built-in default.

## Troubleshooting

- **Dashboard down / heartbeat stale** → `launchctl kickstart -k gui/$(id -u)/com.claude-jobs.serve`; logs in `var/serve.err.log`, `var/tick.err.log`.
- **Every job fails with an `auth` tag** → Claude auth lapsed; run `claude` once interactively to re-login.
- **After a major macOS upgrade** → re-run `./install.sh` and re-grant Full Disk Access if prompted.
- **Notifications not clickable** → set `terminal-notifier` to the *Alerts* style in System Settings ▸ Notifications.

## Layout

```
jobs.py              runner + dashboard (stdlib only)
install.sh           idempotent installer / uninstaller
jobs/                your job definitions (one JSON per job)
skills/jobs/         the /jobs authoring skill (linked into ~/.claude/skills)
launchd/*.plist      LaunchAgent templates (installer substitutes paths)
runs/  clones/  var/     runtime data (gitignored)
```

## License

MIT — see [LICENSE](LICENSE).
