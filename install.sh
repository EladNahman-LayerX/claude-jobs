#!/bin/zsh
# claude-jobs installer — idempotent. Run on any Mac you own:
#   ./install.sh            install / reinstall the launchd agents + /jobs skill
#   ./install.sh uninstall  remove the agents (leaves runs/ and jobs/ intact)
set -u
ROOT="${0:A:h}"
LABEL_TICK="com.claude-jobs.tick"
LABEL_SERVE="com.claude-jobs.serve"
LA="$HOME/Library/LaunchAgents"
GUI="gui/$(id -u)"

note() { print -P "%F{cyan}▸%f $*"; }
ok()   { print -P "%F{green}✓%f $*"; }
warn() { print -P "%F{yellow}⚠%f $*"; }
die()  { print -P "%F{red}✗%f $*"; exit 1; }

load_agent() {
  local label="$1" plist="$2"
  launchctl bootout "$GUI/$label" 2>/dev/null
  launchctl bootstrap "$GUI" "$plist" 2>/dev/null || launchctl load -w "$plist" 2>/dev/null \
    || die "could not load $label"
}

if [[ "${1:-}" == "uninstall" ]]; then
  note "unloading agents"
  launchctl bootout "$GUI/$LABEL_TICK" 2>/dev/null
  launchctl bootout "$GUI/$LABEL_SERVE" 2>/dev/null
  rm -f "$LA/$LABEL_TICK.plist" "$LA/$LABEL_SERVE.plist"
  ok "agents removed. runs/, jobs/, and the /jobs skill symlink are left in place."
  exit 0
fi

# --- resolve interpreters (portable across machines) ---
if [[ -x /usr/bin/python3 ]]; then PYTHON=/usr/bin/python3
else PYTHON="$(command -v python3)" || die "python3 not found"; fi
ok "python3: $PYTHON"

CFG_CLAUDE="$($PYTHON -c "import json,os;p='$ROOT/config.local.json';print((json.load(open(p)) if os.path.exists(p) else {}).get('claude_bin',''))" 2>/dev/null)"
CLAUDE="${CFG_CLAUDE:-$(command -v claude || echo /opt/homebrew/bin/claude)}"
if [[ -x "$CLAUDE" ]]; then
  ok "claude: $CLAUDE  ($("$CLAUDE" --version 2>/dev/null | head -1))"
else
  warn "claude CLI not found on PATH. Set \"claude_bin\" in config.local.json, or install it. Jobs will fail until then."
fi

# --- preflight: a job's prompt usually invokes a skill via its /slash form; that skill must
#     exist in ~/.claude/skills on this machine and be headless-aware (write its report to
#     $CLAUDE_JOBS_REPORT_PATH, never `open` or prompt). The runner can't check your skills for
#     you — just make sure each job's skill is present before enabling it. ---

# --- storage dirs ---
mkdir -p "$ROOT/runs" "$ROOT/clones" "$ROOT/var"
ok "storage dirs ready under $ROOT"

# --- install the repo's skills (travel with the repo) ---
mkdir -p "$HOME/.claude/skills"
for sk in "$ROOT"/skills/*/; do
  [[ -f "$sk/SKILL.md" ]] || continue
  name="$(basename "$sk")"
  ln -sfn "${sk%/}" "$HOME/.claude/skills/$name"
  ok "/$name skill linked → ~/.claude/skills/$name"
done

# --- terminal-notifier (clickable Alerts); osascript banner is the fallback ---
if command -v terminal-notifier >/dev/null 2>&1; then
  ok "terminal-notifier present"
elif command -v brew >/dev/null 2>&1; then
  note "installing terminal-notifier via brew"
  brew install terminal-notifier && ok "terminal-notifier installed" \
    || warn "brew install failed — notifications fall back to osascript banners"
else
  warn "no terminal-notifier and no brew. Notifications fall back to osascript banners (not clickable)."
fi
# Fire a test notification so terminal-notifier registers in System Settings, and detect if
# notifications are DENIED (the usual reason "notifications don't work" — the OS silently drops them).
if command -v terminal-notifier >/dev/null 2>&1; then
  tn_out="$(terminal-notifier -title 'claude-jobs' -message 'installed ✓ (test notification)' -group 'claude-jobs-install' 2>&1)"
  if [[ $? -ne 0 || "$tn_out" == *"turned off"* ]]; then
    warn "notifications are DISABLED for terminal-notifier — jobs will run but you'll see no alerts."
    print "       Fix: System Settings ▸ Notifications ▸ terminal-notifier ▸ Allow Notifications (style: Alerts)."
    print "       Or reset so macOS re-asks:  tccutil reset UserNotification fr.julienxx.oss.terminal-notifier"
  else
    ok "test notification fired — if you didn't see it, enable terminal-notifier in System Settings ▸ Notifications"
  fi
fi

# --- render + load launchd agents ---
mkdir -p "$LA"
for pair in "tick:$LABEL_TICK" "serve:$LABEL_SERVE"; do
  kind="${pair%%:*}"; label="${pair##*:}"
  src="$ROOT/launchd/$label.plist"
  dst="$LA/$label.plist"
  sed -e "s|__PYTHON__|$PYTHON|g" -e "s|__ROOT__|$ROOT|g" "$src" > "$dst" \
    || die "failed to render $label"
  load_agent "$label" "$dst"
  ok "loaded $label"
done

# bring the dashboard up right now
launchctl kickstart -k "$GUI/$LABEL_SERVE" 2>/dev/null
PORT="$($PYTHON -c "import json,os;print((json.load(open('$ROOT/config.local.json')) if os.path.exists('$ROOT/config.local.json') else {}).get('port',8787))" 2>/dev/null || echo 8787)"

print ""
ok "claude-jobs installed."
print -P "  dashboard  %F{cyan}http://localhost:$PORT%f  (read-only; always up)"
print    "  add a job  run the /jobs skill inside Claude Code"
print    "  tick runs hourly; a missed tick catches up on next wake"
print ""
note "one-time niceties:"
print    "  • Notifications: enable terminal-notifier in System Settings ▸ Notifications (Allow, style 'Alerts')."
print    "    If alerts never appear, that grant is almost always the reason; the runner logs 'notify: FAILED …' when dropped."
print    "  • after a major macOS upgrade you may need to re-grant Full Disk Access / re-run this installer"
