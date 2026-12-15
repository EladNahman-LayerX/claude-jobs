---
name: jobs
description: Create, enable, disable, or inspect local scheduled claude-jobs. The dashboard is read-only — every mutation (new job, enable/disable, global pause) goes through this skill, which writes the plain job files under ~/claude-jobs. Use when the user says "add a job", "schedule a task", "pause/disable a job", "resume jobs", or asks what jobs exist.
disable-model-invocation: true
---

# claude-jobs — job authoring

This is the **only mutation path** for the local `claude-jobs` runner. The dashboard (`localhost:8787`) is read-only by design; everything that changes state happens here, by writing plain files under `~/claude-jobs`. The `tick` and `serve` agents read those files live — no reload, no launchctl, nothing to restart.

Repo root: `~/claude-jobs` (`$ROOT` below). Never touch `runs/`, `clones/`, `var/`, or the launchd agents.

## Job file shape — `jobs/<name>.json`

The filename stem **is** the job name (`my-sweep.json` → job `my-sweep`). Use a short kebab-case name.

```json
{
  "prompt":   "/my-skill do the thing in this repo. This is an unattended claude-jobs run.",
  "schedule": "weekly Mon 09:00",
  "cwd":      "~/code/my-repo",
  "enabled":  true,
  "notify":   "always",
  "timeout":  "30m"
}
```

Only `prompt` and `schedule` are required; the rest default (`enabled:true`, `notify:"always"`, `timeout:"30m"`, `cwd:null`).

- **`prompt`** — the escape hatch; it's literally what gets passed to `claude -p`. **To invoke a skill it MUST start with the slash form** (`/my-skill …`) — a natural-language "use the X skill" will NOT load a skill headless (especially one with `disable-model-invocation: true`). The skill you invoke must be **headless-aware**: write its output to the file named by the `CLAUDE_JOBS_REPORT_PATH` env var, and never `open` anything or ask questions (there's no human in the session).
- **`schedule`** — `weekly <Mon|…|Sun> HH:MM`, `biweekly <Mon|…|Sun> HH:MM` (every 2 weeks — runs that weekday but skips if it ran within ~13 days), or `daily HH:MM` (24h, local time). A missed run (Mac asleep) fires on the next wake and is marked `late`.
- **`cwd`** — the git repo the job runs against. The runner never touches this working tree: it keeps one warm base clone per repo and, **per run, adds a disposable git worktree detached at `origin/<default-branch>`**, then discards it. `~` is expanded. Per-machine — set it to wherever that repo lives.
- **`notify`** — `always` (done + fail), `on-failure`, or `on-finding` (notify only when the run reports ≥1 finding — for jobs that are usually quiet).
- **`timeout`** — e.g. `30m`, `2h`, `900` (seconds).
- **`model`** (optional) — pin a model for this job (e.g. `"sonnet"`); omit to inherit the default. Use for cost control on heavy/frequent jobs. `CLAUDE_JOBS_MODEL` env overrides it.

## Operations

**Create / edit a job** — write (or Edit) `$ROOT/jobs/<name>.json`. Confirm the name, schedule, and `cwd` with the user first if any is ambiguous. After writing, tell them the dashboard will show it on the next load and when it will first fire.

**Enable / disable** — set `"enabled"` to `true`/`false`. Disabling keeps history and the file; it just stops future runs.

**Global pause / resume** — presence of the file `$ROOT/var/paused` halts *all* jobs without editing each one. Create it to pause (any contents, e.g. a one-line reason); delete it to resume. The dashboard shows a pause banner. (Note: the pause is checked once per tick, so pausing mid-tick won't stop jobs already dispatched that cycle.)

**Delete a job** — remove `$ROOT/jobs/<name>.json`. Offer to also prune `$ROOT/runs/<name>/`; don't delete history unless asked.

**Inspect** — run `python3 ~/claude-jobs/jobs.py status` for a terminal summary, or read the job files. For run history, point the user at the dashboard.

**Run one now (ad hoc)** — `python3 ~/claude-jobs/jobs.py run <name>` forces a single run immediately, ignoring schedule/enabled. Useful right after creating a job. Warn that it spends tokens.

## Guardrails

- Keep this the sole writer of job state. Do **not** add write actions to the dashboard.
- Don't invent schema fields — anything job-specific belongs in `prompt`. New structured fields require a runner change, not a job file.
- A job's `prompt` must start with `/<skill>` (or be a self-contained instruction), or it runs as a plain prompt and won't load any skill.
