#!/usr/bin/env python3
"""claude-jobs: a local launchd-driven runner + read-only dashboard for headless `claude -p` jobs.

Two entry points, one script:
  jobs.py tick    dispatch due+enabled jobs (launchd fires this hourly)
  jobs.py serve   always-up read-only dashboard on localhost
  jobs.py run <name>    force-run one job now (ignores schedule/enabled); for testing
  jobs.py status        print heartbeat + last runs to the terminal
"""
import os, sys, json, re, time, fcntl, shutil, signal, subprocess, html, datetime as dt
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent
JOBS_DIR = ROOT / "jobs"
RUNS_DIR = ROOT / "runs"
CLONES_DIR = ROOT / "clones"
WORKTREES_DIR = CLONES_DIR / ".worktrees"
VAR_DIR = ROOT / "var"

def _local_config():
    try:
        return json.loads((ROOT / "config.local.json").read_text())
    except (OSError, ValueError):
        return {}


_CFG = _local_config()


def _setting(key, env, default):
    if env in os.environ:
        return os.environ[env]
    if key in _CFG:
        return _CFG[key]
    return default


CLAUDE_BIN = _setting("claude_bin", "CLAUDE_JOBS_CLAUDE_BIN", None) or shutil.which("claude") or "/opt/homebrew/bin/claude"
PORT = int(_setting("port", "CLAUDE_JOBS_PORT", 8787))
DEFAULT_BRANCH = _setting("default_branch", "CLAUDE_JOBS_DEFAULT_BRANCH", "main")
RETENTION = int(_setting("retention", "CLAUDE_JOBS_RETENTION", 20))
HEARTBEAT_STALE_MIN = 150
LATE_THRESHOLD_MIN = 90

DOW = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DOW_NAME = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ------------------------------------------------------------------ helpers
def now_local():
    return dt.datetime.now()


def iso(t):
    return t.replace(microsecond=0).isoformat()


def parse_iso(s):
    try:
        return dt.datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def read_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def write_json(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    tmp.replace(p)


def human_tok(n):
    if n is None:
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(int(n))


def human_dur(secs):
    if secs is None:
        return "—"
    secs = int(secs)
    return f"{secs // 60}m {secs % 60:02d}s"


def human_ago(t, ref=None):
    if t is None:
        return "—"
    ref = ref or now_local()
    d = ref - t
    s = int(d.total_seconds())
    if s < 0:
        return "just now"
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def esc(s):
    return html.escape(str(s), quote=True)


# ------------------------------------------------------------------ jobs + state
def load_jobs():
    """Return {name: jobdict} for every jobs/*.json, with defaults filled in."""
    out = {}
    if not JOBS_DIR.exists():
        return out
    for p in sorted(JOBS_DIR.glob("*.json")):
        j = read_json(p)
        if not isinstance(j, dict) or "prompt" not in j or "schedule" not in j:
            continue
        j.setdefault("enabled", True)
        j.setdefault("notify", "always")
        j.setdefault("timeout", "30m")
        j.setdefault("cwd", None)
        j["_name"] = p.stem
        out[p.stem] = j
    return out


def is_paused():
    return (VAR_DIR / "paused").exists()


def runs_for(name):
    """All run meta dicts for a job, newest first."""
    d = RUNS_DIR / name
    if not d.exists():
        return []
    metas = []
    for run in d.iterdir():
        m = read_json(run / "meta.json")
        if m:
            m["_dir"] = run
            m["_ts"] = run.name
            metas.append(m)
    metas.sort(key=lambda m: m.get("started_at", ""), reverse=True)
    return metas


def last_attempt_start(name):
    rs = runs_for(name)
    return parse_iso(rs[0]["started_at"]) if rs else None


# ------------------------------------------------------------------ schedule
def parse_schedule(s):
    s = (s or "").strip().lower()
    m = re.match(r"weekly\s+(mon|tue|wed|thu|fri|sat|sun)\s+(\d{1,2}):(\d{2})$", s)
    if m:
        return {"kind": "weekly", "dow": DOW[m.group(1)], "h": int(m.group(2)), "m": int(m.group(3))}
    m = re.match(r"biweekly\s+(mon|tue|wed|thu|fri|sat|sun)\s+(\d{1,2}):(\d{2})$", s)
    if m:
        return {"kind": "biweekly", "dow": DOW[m.group(1)], "h": int(m.group(2)), "m": int(m.group(3))}
    m = re.match(r"daily\s+(\d{1,2}):(\d{2})$", s)
    if m:
        return {"kind": "daily", "h": int(m.group(1)), "m": int(m.group(2))}
    return None


def most_recent_fire(sched, now):
    """The latest scheduled fire time <= now, or None if the schedule is unparseable."""
    if not sched:
        return None
    cand = now.replace(hour=sched["h"], minute=sched["m"], second=0, microsecond=0)
    if sched["kind"] == "daily":
        if cand > now:
            cand -= dt.timedelta(days=1)
        return cand
    if sched["kind"] in ("weekly", "biweekly"):
        days_back = (now.weekday() - sched["dow"]) % 7
        cand = cand - dt.timedelta(days=days_back)
        if cand > now:
            cand -= dt.timedelta(days=7)
        return cand
    return None


def schedule_label(sched, raw):
    if not sched:
        return raw
    if sched["kind"] in ("weekly", "biweekly"):
        tag = " · 2wk" if sched["kind"] == "biweekly" else ""
        return f"{DOW_NAME[sched['dow']]} {sched['h']:02d}:{sched['m']:02d}{tag}"
    return f"daily {sched['h']:02d}:{sched['m']:02d}"


def due(name, job, now):
    """(is_due, fire_time, is_late)."""
    if not job.get("enabled", True):
        return (False, None, False)
    sched = parse_schedule(job["schedule"])
    fire = most_recent_fire(sched, now)
    if fire is None:
        return (False, None, False)
    last = last_attempt_start(name)
    if last is not None and last >= fire:
        return (False, fire, False)
    if sched["kind"] == "biweekly" and last is not None and (fire - last) < dt.timedelta(days=13):
        return (False, fire, False)
    late = (now - fire) > dt.timedelta(minutes=LATE_THRESHOLD_MIN)
    return (True, fire, late)


def parse_timeout(s):
    s = (s or "30m").strip().lower()
    m = re.match(r"(\d+)\s*([smh]?)$", s)
    if not m:
        return 1800
    n, unit = int(m.group(1)), m.group(2) or "m"
    return n * {"s": 1, "m": 60, "h": 3600}[unit]


# ------------------------------------------------------------------ managed clone + per-run worktree
def git(args, cwd=None, check=True):
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def ensure_base_clone(cwd, log):
    """Ensure a warm per-repo base clone (shared object store), fetched. Returns (base_path, origin_main_sha).

    The base is never checked out for a run — each run gets its own disposable worktree off it
    (make_worktree), so concurrent/queued jobs can't corrupt each other's tree."""
    src = Path(os.path.expanduser(cwd)).resolve()
    if not (src / ".git").exists():
        raise RuntimeError(f"cwd is not a git repo: {src}")
    origin = git(["remote", "get-url", "origin"], cwd=src)
    slug = src.name
    base = CLONES_DIR / slug
    if not (base / ".git").exists():
        log(f"cloning {slug} (base clone) from local checkout (origin {origin})")
        CLONES_DIR.mkdir(parents=True, exist_ok=True)
        git(["clone", "--quiet", str(src), str(base)])
        git(["remote", "set-url", "origin", origin], cwd=base)
    git(["fetch", "--quiet", "--prune", "origin"], cwd=base)
    sha = git(["rev-parse", "--short", f"origin/{DEFAULT_BRANCH}"], cwd=base)
    return base, sha


def make_worktree(base, name, ts, log):
    """Add a disposable worktree detached at origin/DEFAULT_BRANCH — pristine, isolated, discarded after the run."""
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    wt = WORKTREES_DIR / f"{name}-{ts}"
    git(["worktree", "add", "--detach", "--force", "--quiet", str(wt), f"origin/{DEFAULT_BRANCH}"], cwd=base)
    git(["clean", "-fdxq"], cwd=wt)
    sha = git(["rev-parse", "--short", "HEAD"], cwd=wt)
    log(f"worktree: detached @ origin/{DEFAULT_BRANCH} ({sha}) — disposable, isolated")
    return wt


def remove_worktree(base, wt, log):
    git(["worktree", "remove", "--force", str(wt)], cwd=base, check=False)
    if Path(wt).exists():
        shutil.rmtree(wt, ignore_errors=True)
    git(["worktree", "prune"], cwd=base, check=False)
    log("worktree discarded")


# ------------------------------------------------------------------ usage parsing
def parse_usage(result):
    u = (result or {}).get("usage", {}) or {}
    inp = u.get("input_tokens", 0) or 0
    out = u.get("output_tokens", 0) or 0
    cc = u.get("cache_creation_input_tokens", 0) or 0
    cr = u.get("cache_read_input_tokens", 0) or 0
    return {
        "input": inp, "output": out, "cache_creation": cc, "cache_read": cr,
        "total": inp + out + cc + cr,
        "cost_usd": (result or {}).get("total_cost_usd"),
    }


def detect_candidates(result_text, report_path):
    m = re.search(r"CANDIDATES\s+(\d+)", result_text or "")
    if m:
        return int(m.group(1))
    try:
        txt = Path(report_path).read_text()
        n = len(re.findall(r"(?i)recommendation\s*strength", txt))
        if n:
            return n
    except OSError:
        pass
    return None


AUTH_MARKERS = ("invalid api key", "please run /login", "authentication", "oauth",
                "not logged in", "login expired", "unauthorized", "re-authenticate",
                "subscription", "credit balance")


def looks_like_auth_failure(text):
    t = (text or "").lower()
    return any(k in t for k in AUTH_MARKERS)


# ------------------------------------------------------------------ run a job
def run_job(name, job, now, fire, late, reason):
    ts = now.strftime("%Y-%m-%dT%H-%M-%S")
    run_dir = RUNS_DIR / name / ts
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "run.log"
    report_path = run_dir / "report.html"
    result_path = run_dir / "result.json"

    log_lines = []

    def log(msg):
        line = f"{iso(now_local())}  {msg}"
        log_lines.append(line)
        with open(log_path, "a") as f:
            f.write(line + "\n")

    meta = {
        "job": name,
        "started_at": iso(now),
        "schedule": job["schedule"],
        "fire": iso(fire) if fire else None,
        "late": bool(late),
        "status": "running",
        "pid": os.getpid(),
        "reason": reason,
        "model": None,
        "commit": None,
        "tokens": None,
        "cost_usd": None,
        "duration_s": None,
        "candidates": None,
        "report": None,
        "error": None,
    }
    write_json(run_dir / "meta.json", meta)
    log(f"start: job={name} reason={reason}" + (" (late/catch-up)" if late else ""))

    t0 = time.time()
    try:
        base, sha = ensure_base_clone(job["cwd"], log)
        meta["commit"] = sha
        wt = make_worktree(base, name, ts, log)
    except Exception as e:
        meta.update(status="failed", error="setup", duration_s=round(time.time() - t0, 1),
                    ended_at=iso(now_local()), pid=None)
        write_json(run_dir / "meta.json", meta)
        log(f"FAILED (setup): {e}")
        log(f"notify: {notify(job, name, ts, meta)}")
        prune_runs(name)
        return meta

    env = dict(os.environ)
    env["CLAUDE_JOBS_REPORT_PATH"] = str(report_path)
    env["CLAUDE_JOBS_HOME"] = str(ROOT)
    env["CLAUDE_JOBS_RUN_DIR"] = str(run_dir)
    budget_file = run_dir / "tq_budget.json"
    write_json(budget_file, {"remaining": int(os.environ.get("CLAUDE_JOBS_TQ_BUDGET", "30"))})
    env["CLAUDE_JOBS_TQ_BUDGET_FILE"] = str(budget_file)
    cmd = [CLAUDE_BIN, "-p", job["prompt"],
           "--output-format", "json",
           "--permission-mode", "bypassPermissions",
           "--add-dir", str(wt)]
    model = os.environ.get("CLAUDE_JOBS_MODEL") or job.get("model")
    if model:
        cmd += ["--model", model]
    if os.environ.get("CLAUDE_JOBS_EFFORT"):
        cmd += ["--effort", os.environ["CLAUDE_JOBS_EFFORT"]]
    log(f"exec: claude -p (bypassPermissions) cwd={wt}")
    timeout = parse_timeout(job.get("timeout"))

    result_text, result_obj, stderr_text, rc, timed_out = "", None, "", None, False
    try:
        proc = subprocess.run(cmd, cwd=str(wt), env=env, capture_output=True,
                              text=True, timeout=timeout)
        rc = proc.returncode
        result_path.write_text(proc.stdout or "")
        stderr_text = proc.stderr or ""
        if stderr_text.strip():
            with open(log_path, "a") as f:
                f.write("--- stderr ---\n" + stderr_text + "\n")
        result_obj = None
        try:
            result_obj = json.loads(proc.stdout)
        except ValueError:
            result_obj = None
        if isinstance(result_obj, dict):
            result_text = result_obj.get("result", "") or ""
            meta["model"] = next(iter((result_obj.get("modelUsage") or {}).keys()), None)
    except subprocess.TimeoutExpired:
        timed_out = True
        rc = -1
    finally:
        remove_worktree(base, wt, log)

    dur = round(time.time() - t0, 1)
    meta["duration_s"] = dur

    if timed_out:
        meta.update(status="failed", error="timeout")
        log(f"FAILED (timeout after {timeout}s)")
    elif result_obj is None:
        err = "auth" if looks_like_auth_failure(stderr_text) else "crash"
        meta.update(status="failed", error=err)
        log(f"FAILED ({err}, rc={rc}) — no JSON result")
    elif result_obj.get("is_error") or rc not in (0, None):
        err = "auth" if looks_like_auth_failure(result_text + stderr_text) else "error"
        meta.update(status="failed", error=err)
        log(f"FAILED ({err}, rc={rc}): {result_text[:200]}")
    else:
        usage = parse_usage(result_obj)
        cand = detect_candidates(result_text, report_path)
        meta.update(
            status="ok",
            tokens=usage,
            cost_usd=usage["cost_usd"],
            candidates=cand,
            report="report.html" if report_path.exists() else None,
        )
        prompt = job.get("prompt", "")
        skill_hint = prompt.split()[0] if prompt.lstrip().startswith("/") else "report-only"
        log(f"skill: report-only via {skill_hint}")
        if cand is not None:
            log(f"{cand} candidates" + (" · report.html written" if report_path.exists() else ""))
        log(f"usage: in {human_tok(usage['input'])} · out {human_tok(usage['output'])} "
            f"· cache {human_tok(usage['cache_creation'] + usage['cache_read'])} "
            f"· {human_tok(usage['total'])} total")

    meta["ended_at"] = iso(now_local())
    meta["pid"] = None
    write_json(run_dir / "meta.json", meta)
    log(f"notify: {notify(job, name, ts, meta)}")
    prune_runs(name)
    return meta


def prune_runs(name):
    d = RUNS_DIR / name
    if not d.exists():
        return
    runs = sorted([p for p in d.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
    for old in runs[RETENTION:]:
        shutil.rmtree(old, ignore_errors=True)


# ------------------------------------------------------------------ notifications
def have(bin_name):
    return shutil.which(bin_name) is not None


def notify(job, name, ts, meta):
    """Post a desktop notification. Returns a short status string for the run log (never raises)."""
    policy = job.get("notify", "always")
    status = meta["status"]
    if status == "ok":
        if policy == "on-failure":
            return "skipped (on-failure)"
        if policy == "on-finding" and not (meta.get("candidates") or 0):
            return "skipped (on-finding, no findings)"
    run_url = f"http://localhost:{PORT}/runs/{name}/{ts}"
    report_file = RUNS_DIR / name / ts / "report.html"
    if status == "ok":
        title = f"claude-jobs ✓ {name}"
        tok = human_tok((meta.get("tokens") or {}).get("total"))
        cand = meta.get("candidates")
        cand_s = f"{cand} candidates · " if cand is not None else ""
        msg = f"{cand_s}{tok} tok"
        open_target = f"file://{report_file}" if report_file.exists() else run_url
    else:
        title = f"claude-jobs ✗ {name}"
        err = meta.get("error") or status
        msg = f"{status} ({err}) — open run log"
        open_target = run_url

    def osascript_banner():
        script = f'display notification {json.dumps(msg)} with title {json.dumps(title)}'
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        return r.returncode == 0

    if have("terminal-notifier"):
        r = subprocess.run([
            "terminal-notifier", "-title", title, "-message", msg,
            "-group", f"claude-jobs-{name}", "-open", open_target,
        ], capture_output=True, text=True)
        if r.returncode == 0:
            return "terminal-notifier"
        lines = (r.stdout or r.stderr or "").strip().splitlines()
        hint = lines[0] if lines else f"rc={r.returncode}"
        # Common cause: notifications disabled for terminal-notifier in System Settings. Fall back.
        if osascript_banner():
            return f"osascript fallback (terminal-notifier failed: {hint})"
        return f"FAILED — notifications disabled? grant terminal-notifier in System Settings ▸ Notifications ({hint})"
    return "osascript" if osascript_banner() else "FAILED — grant notification permission in System Settings"


# ------------------------------------------------------------------ tick
def reconcile_orphans():
    """Any run still marked running whose pid is dead → interrupted."""
    if not RUNS_DIR.exists():
        return
    for job_dir in RUNS_DIR.iterdir():
        for run in job_dir.iterdir() if job_dir.is_dir() else []:
            mp = run / "meta.json"
            m = read_json(mp)
            if m and m.get("status") == "running" and not pid_alive(m.get("pid")):
                m["status"] = "interrupted"
                m["error"] = "interrupted"
                m["ended_at"] = iso(now_local())
                m["pid"] = None
                write_json(mp, m)


def write_heartbeat(now, dispatched, paused):
    write_json(VAR_DIR / "heartbeat.json", {
        "last_tick": iso(now),
        "next_tick_approx": iso(now + dt.timedelta(hours=1)),
        "dispatched": dispatched,
        "paused": paused,
    })


def cmd_tick(now=None):
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(VAR_DIR / "tick.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another tick is running; skipping")
        return
    now = now or now_local()
    reconcile_orphans()
    paused = is_paused()
    dispatched = []
    if not paused:
        jobs = load_jobs()
        for name in sorted(jobs):
            job = jobs[name]
            ok, fire, late = due(name, job, now)
            if ok:
                print(f"dispatch {name} (fire {iso(fire)}{' late' if late else ''})")
                run_job(name, job, now_local(), fire, late, reason="scheduled")
                dispatched.append(name)
    else:
        print("globally paused; no jobs dispatched")
    write_heartbeat(now, dispatched, paused)
    print(f"tick done; dispatched={dispatched} paused={paused}")


def cmd_run(name):
    jobs = load_jobs()
    if name not in jobs:
        print(f"no such job: {name}")
        sys.exit(1)
    now = now_local()
    sched = parse_schedule(jobs[name]["schedule"])
    fire = most_recent_fire(sched, now)
    run_job(name, jobs[name], now, fire, False, reason="manual")


def cmd_status():
    hb = read_json(VAR_DIR / "heartbeat.json") or {}
    print(f"heartbeat: last_tick={hb.get('last_tick','—')} paused={is_paused()}")
    for name, job in sorted(load_jobs().items()):
        rs = runs_for(name)
        last = rs[0] if rs else None
        state = "on" if job.get("enabled", True) else "off"
        if last:
            tok = human_tok((last.get("tokens") or {}).get("total"))
            print(f"  {name:28s} [{state:3s}] {job['schedule']:18s} last={last['status']} {tok} tok  {human_ago(parse_iso(last['started_at']))}")
        else:
            print(f"  {name:28s} [{state:3s}] {job['schedule']:18s} (no runs)")


# ------------------------------------------------------------------ dashboard
PAGE_CSS = """
:root{color-scheme:light dark;
--bg:#f5f7fa;--surface:#fff;--surface2:#eef1f6;--border:#d8dee8;--border2:#c3ccda;
--text:#1b2430;--muted:#5e6b7e;--faint:#8a97a8;--accent:#3b5bdb;--accentsoft:#e7ecfd;
--ok:#2f9e44;--oksoft:#e5f5e8;--warn:#b7791f;--warnsoft:#fbf3e0;--crit:#e03131;--critsoft:#fdeaea;
--idle:#7a8699;--idlesoft:#eceff3;
--mono:ui-monospace,"SF Mono",Menlo,monospace;--sans:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;}
@media (prefers-color-scheme:dark){:root{
--bg:#0f141b;--surface:#161d27;--surface2:#1b2430;--border:#29333f;--border2:#38475a;
--text:#e6ebf2;--muted:#98a6b8;--faint:#6b7a8d;--accent:#748ffc;--accentsoft:#1c2740;
--ok:#51cf66;--oksoft:#14271a;--warn:#f3c14b;--warnsoft:#2b2410;--crit:#ff6b6b;--critsoft:#2c1618;
--idle:#8595a8;--idlesoft:#1d2531;}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);font-size:17.5px;line-height:1.6;-webkit-font-smoothing:antialiased}
.wrap{max-width:1120px;margin:0 auto;padding:34px 28px 90px}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.mast{display:flex;align-items:center;gap:12px;border-bottom:1px solid var(--border);padding-bottom:14px;margin-bottom:8px}
.logo{font-size:23px;font-weight:700;letter-spacing:-.01em}
.ro{font-family:var(--mono);font-size:11px;color:var(--faint);border:1px solid var(--border);border-radius:5px;padding:2px 7px}
.hb{margin-left:auto;font-family:var(--mono);font-size:12px;color:var(--muted)}
.hb .dead{color:var(--crit);font-weight:600}
.crumb{font-family:var(--mono);font-size:12px;color:var(--faint);margin:14px 0 18px}
.banner{background:var(--warnsoft);border:1px solid var(--warn);color:var(--warn);border-radius:8px;padding:9px 13px;font-size:13px;margin:12px 0;font-family:var(--mono)}
table{width:100%;border-collapse:collapse;font-size:16px}
th{text-align:left;font-family:var(--mono);font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--faint);font-weight:600;padding:9px 11px;border-bottom:1px solid var(--border)}
td{padding:13px 11px;border-bottom:1px solid var(--border);vertical-align:middle}
tr:last-child td{border-bottom:none}
.jobname{font-weight:640;font-size:17px}.sub{color:var(--muted);font-size:13.5px;font-family:var(--mono)}
.pill{display:inline-block;font-family:var(--mono);font-size:12.5px;padding:3px 9px;border-radius:20px;font-weight:600}
.p-on{background:var(--accentsoft);color:var(--accent)}.p-off{background:var(--idlesoft);color:var(--idle)}
.s-ok{background:var(--oksoft);color:var(--ok)}.s-failed{background:var(--critsoft);color:var(--crit)}
.s-late{background:var(--warnsoft);color:var(--warn)}.s-interrupted{background:var(--idlesoft);color:var(--idle)}
.s-running{background:var(--accentsoft);color:var(--accent)}
.bar{position:relative;height:7px;width:120px;background:var(--surface2);border-radius:4px;overflow:hidden;border:1px solid var(--border)}
.bar>span{position:absolute;left:0;top:0;bottom:0;background:var(--accent);border-radius:4px}
.bar.heavy>span{background:var(--warn)}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:18px 0}
.card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:13px 15px}
.card .k{font-family:var(--mono);font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--faint)}
.card .v{font-size:25px;font-weight:680;margin-top:4px}
h2{font-size:13.5px;font-family:var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--faint);font-weight:600;margin:32px 0 12px;border-bottom:1px solid var(--border);padding-bottom:9px}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:6px 16px}
.chartwrap{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px}
.cand{background:var(--surface);border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:9px;padding:12px 15px;margin:9px 0}
.cand .h{font-weight:640;margin-bottom:3px}.cand .d{color:var(--muted);font-size:13.5px}
pre.log{background:var(--surface2);border:1px solid var(--border);border-radius:9px;padding:14px 16px;font-family:var(--mono);font-size:12.5px;overflow-x:auto;color:var(--text);line-height:1.5}
.btn{display:inline-block;font-family:var(--mono);font-size:13px;background:var(--accentsoft);color:var(--accent);border:1px solid var(--accent);border-radius:7px;padding:7px 13px;margin:6px 0}
.empty{color:var(--muted);padding:30px 10px;text-align:center;font-style:italic}
"""


def page(title, body, crumb=""):
    hb = read_json(VAR_DIR / "heartbeat.json") or {}
    lt = parse_iso(hb.get("last_tick"))
    stale = (lt is None) or ((now_local() - lt) > dt.timedelta(minutes=HEARTBEAT_STALE_MIN))
    if lt:
        nt = parse_iso(hb.get("next_tick_approx"))
        hb_html = (f'<span class="dead">last tick {lt.strftime("%H:%M")} ⚠ stale</span>'
                   if stale else
                   f'last tick {lt.strftime("%H:%M")} ✓ · next {nt.strftime("%H:%M") if nt else "—"}')
    else:
        hb_html = '<span class="dead">no tick yet ⚠</span>'
    pause_banner = '<div class="banner">⏸ globally paused — no jobs will run until un-paused (via the /jobs skill)</div>' if is_paused() else ""
    crumb_html = f'<div class="crumb">{crumb}</div>' if crumb else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{PAGE_CSS}</style></head><body><div class="wrap">
<div class="mast"><span class="logo">⌁ claude-jobs</span><span class="ro">read-only</span>
<span class="hb">{hb_html}</span></div>
{pause_banner}{crumb_html}{body}
</div></body></html>"""


def weight_bar(total, avg, heavy=False):
    if not total:
        return '<span class="sub">—</span>'
    ref = max(avg or total, total, 1)
    pct = min(100, round(100 * total / ref))
    cls = "bar heavy" if heavy else "bar"
    return f'<div class="{cls}" title="{total:,} tok"><span style="width:{pct}%"></span></div><span class="sub">{human_tok(total)}</span>'


def view_jobs():
    jobs = load_jobs()
    if not jobs:
        return page("claude-jobs", '<div class="empty">No jobs yet. Create one with the <code>/jobs</code> skill.</div>')
    rows = []
    for name in sorted(jobs):
        job = jobs[name]
        rs = runs_for(name)
        last = rs[0] if rs else None
        totals = [(r.get("tokens") or {}).get("total") for r in rs if (r.get("tokens") or {}).get("total")]
        avg = sum(totals) / len(totals) if totals else None
        state = "on" if job.get("enabled", True) else "off"
        sub = (job.get("cwd") or "").replace(os.path.expanduser("~"), "~")
        sched = schedule_label(parse_schedule(job["schedule"]), job["schedule"])
        if last:
            st = last["status"]
            st_label = "late" if (st == "ok" and last.get("late")) else st
            last_total = (last.get("tokens") or {}).get("total")
            heavy = bool(avg and last_total and last_total > 1.15 * avg)
            status_pill = f'<span class="pill s-{st_label}">{st_label}</span>'
            lastrun = f'<a href="/runs/{esc(name)}/{esc(last["_ts"])}">{human_ago(parse_iso(last["started_at"]))}</a>'
            bar = weight_bar(last_total, avg, heavy)
        else:
            status_pill = '<span class="sub">—</span>'
            lastrun = '<span class="sub">never</span>'
            bar = '<span class="sub">—</span>'
        rows.append(f"""<tr>
<td><div class="jobname"><a href="/jobs/{esc(name)}">{esc(name)}</a></div><div class="sub">{esc(sub)}</div></td>
<td class="sub">{esc(sched)}</td>
<td><span class="pill p-{state}">{state}</span></td>
<td class="sub">{lastrun}</td>
<td>{status_pill}</td>
<td>{bar}</td></tr>""")
    body = f"""<table><thead><tr>
<th>Job</th><th>Schedule</th><th>State</th><th>Last run</th><th>Status</th><th>Last weight</th>
</tr></thead><tbody>{''.join(rows)}</tbody></table>"""
    return page("claude-jobs", body)


def sparkline(runs):
    pts = [(r.get("tokens") or {}).get("total") for r in reversed(runs) if r.get("status") == "ok"]
    pts = [p for p in pts if p]
    if len(pts) < 1:
        return '<div class="chartwrap sub">No token data yet.</div>'
    w, h, pad = 820, 150, 26
    mx = max(pts)
    n = len(pts)
    bw = (w - 2 * pad) / max(n, 1)
    bars = []
    for i, p in enumerate(pts):
        bh = (h - 2 * pad) * (p / mx) if mx else 0
        x = pad + i * bw + bw * 0.15
        y = h - pad - bh
        last = (i == n - 1)
        fill = "var(--accent)" if last else "var(--border2)"
        bars.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw*0.7:.1f}" height="{bh:.1f}" rx="2" fill="{fill}"></rect>')
    latest = human_tok(pts[-1])
    return f"""<div class="chartwrap">
<div class="sub" style="margin-bottom:8px">{latest} tokens · latest &nbsp;—&nbsp; last {n} ok runs</div>
<svg viewBox="0 0 {w} {h}" width="100%" preserveAspectRatio="xMidYMid meet">{''.join(bars)}</svg></div>"""


def view_job(name):
    jobs = load_jobs()
    if name not in jobs:
        return None
    job = jobs[name]
    rs = runs_for(name)
    oks = [r for r in rs if r.get("status") == "ok"]
    totals = [(r.get("tokens") or {}).get("total") for r in oks if (r.get("tokens") or {}).get("total")]
    avg = sum(totals) / len(totals) if totals else None
    sched = schedule_label(parse_schedule(job["schedule"]), job["schedule"])
    cards = f"""<div class="cards">
<div class="card"><div class="k">Schedule</div><div class="v">{esc(sched)}</div></div>
<div class="card"><div class="k">State</div><div class="v">{'enabled' if job.get('enabled',True) else 'disabled'}</div></div>
<div class="card"><div class="k">Runs</div><div class="v">{len(rs)}</div></div>
<div class="card"><div class="k">Avg weight</div><div class="v">{human_tok(round(avg)) if avg else '—'}</div></div>
</div>"""
    rows = []
    for r in rs:
        st = r["status"]
        st_label = "late" if (st == "ok" and r.get("late")) else st
        tok = (r.get("tokens") or {}).get("total")
        started = parse_iso(r["started_at"])
        when = started.strftime("%Y-%m-%d %H:%M") if started else r["_ts"]
        if st == "ok" and r.get("report"):
            link = f'<a href="/report/{esc(name)}/{esc(r["_ts"])}">view →</a>'
        else:
            link = f'<a href="/runs/{esc(name)}/{esc(r["_ts"])}">log →</a>'
        rows.append(f"""<tr>
<td class="sub"><a href="/runs/{esc(name)}/{esc(r["_ts"])}">{esc(when)}</a></td>
<td><span class="pill s-{st_label}">{st_label}</span></td>
<td class="sub">{human_dur(r.get("duration_s"))}</td>
<td class="sub">{f'{tok:,}' if tok else '—'}</td>
<td>{link}</td></tr>""")
    table = (f"""<table><thead><tr><th>Run</th><th>Status</th><th>Duration</th><th>Tokens</th><th>Report</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>""" if rs else '<div class="empty">No runs yet.</div>')
    body = f"""<h1 style="font-size:30px;margin:8px 0 2px">{esc(name)}</h1>
{cards}<h2>Token weight · last {len(oks)} ok runs</h2>{sparkline(oks[:12])}
<h2>Run history</h2><div class="panel">{table}</div>"""
    return page(name, body, crumb=f'<a href="/">jobs</a> / {esc(name)}')


def extract_candidate_cards(report_path, limit=4):
    try:
        txt = Path(report_path).read_text()
    except OSError:
        return []
    cards = []
    for m in re.finditer(r"(?is)<h[23][^>]*>(.*?)</h[23]>", txt):
        head = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if head and not re.match(r"(?i)(architecture|before|after|top recommendation|problem|solution|benefits)", head):
            cards.append(head)
        if len(cards) >= limit:
            break
    return cards


def view_run(name, ts):
    run_dir = RUNS_DIR / name / ts
    meta = read_json(run_dir / "meta.json")
    if not meta:
        return None
    st = meta["status"]
    st_label = "late" if (st == "ok" and meta.get("late")) else st
    tok = (meta.get("tokens") or {}).get("total")
    started = parse_iso(meta["started_at"])
    cards = f"""<div class="cards">
<div class="card"><div class="k">Status</div><div class="v"><span class="pill s-{st_label}">{st_label}</span></div></div>
<div class="card"><div class="k">Tokens</div><div class="v">{human_tok(tok)}</div></div>
<div class="card"><div class="k">Duration</div><div class="v">{human_dur(meta.get("duration_s"))}</div></div>
<div class="card"><div class="k">Candidates</div><div class="v">{meta.get("candidates") if meta.get("candidates") is not None else '—'}</div></div>
</div>"""
    report_file = run_dir / "report.html"
    summary = ""
    if st == "ok" and report_file.exists():
        heads = extract_candidate_cards(report_file)
        cand_html = "".join(f'<div class="cand"><div class="h">{esc(h)}</div></div>' for h in heads)
        summary = f"""<h2>Candidates — summary</h2>
<a class="btn" href="/report/{esc(name)}/{esc(ts)}" target="_blank">Open full report →</a>
{cand_html}"""
    try:
        logtxt = (run_dir / "run.log").read_text()
    except OSError:
        logtxt = "(no log)"
    log_tail = "\n".join(logtxt.strip().splitlines()[-18:])
    body = f"""<h1 style="font-size:27px;margin:8px 0 2px">run · {esc(started.strftime("%Y-%m-%d %H:%M") if started else ts)}</h1>
{cards}{summary}
<h2>$ tail run.log</h2><pre class="log">{esc(log_tail)}</pre>"""
    return page(f"run {ts}", body, crumb=f'<a href="/">jobs</a> / <a href="/jobs/{esc(name)}">{esc(name)}</a> / {esc(ts)}')


SAFE_SEG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, code=200, ctype="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = unquote(self.path.split("?", 1)[0])
        parts = [p for p in path.split("/") if p]
        try:
            if not parts:
                return self._send(view_jobs())
            if any(not SAFE_SEG.match(p) for p in parts):
                return self._send(page("not found", '<div class="empty">Not found.</div>'), 404)
            if parts[0] == "jobs" and len(parts) == 2:
                html_out = view_job(parts[1])
                return self._send(html_out or page("not found", '<div class="empty">No such job.</div>'), 200 if html_out else 404)
            if parts[0] == "runs" and len(parts) == 3:
                html_out = view_run(parts[1], parts[2])
                return self._send(html_out or page("not found", '<div class="empty">No such run.</div>'), 200 if html_out else 404)
            if parts[0] == "report" and len(parts) == 3:
                rf = RUNS_DIR / parts[1] / parts[2] / "report.html"
                if rf.exists():
                    return self._send(rf.read_bytes())
                return self._send(page("not found", '<div class="empty">No report for this run.</div>'), 404)
            return self._send(page("not found", '<div class="empty">Not found.</div>'), 404)
        except Exception as e:
            return self._send(page("error", f'<div class="empty">Error: {esc(e)}</div>'), 500)


def cmd_serve():
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"claude-jobs dashboard on http://localhost:{PORT} (read-only)")
    srv.serve_forever()


# ------------------------------------------------------------------ main
def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)
    cmd = args[0]
    if cmd == "tick":
        cmd_tick()
    elif cmd == "serve":
        cmd_serve()
    elif cmd == "run" and len(args) == 2:
        cmd_run(args[1])
    elif cmd == "status":
        cmd_status()
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
