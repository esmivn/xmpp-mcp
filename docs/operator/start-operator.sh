#!/usr/bin/env bash
# Start, supervise and restart the XMPP operator: a Claude Code session in
# channel mode, running in a background terminal multiplexer session.
#
#   start-operator.sh             start if needed, then attach (detach: Ctrl-b d)
#   start-operator.sh --bg        start if needed, don't attach
#   start-operator.sh --ensure    supervisor check, run every minute by launchd/cron:
#                                 start it if it isn't running, restart it if
#                                 xmpp-mcp stopped writing its heartbeat (dead or
#                                 wedged; Claude Code doesn't restart it)
#   start-operator.sh --restart   restart now (runs detached, so it also works
#                                 when typed into the operator as `! ...`)
#   start-operator.sh --stop      stop it
#
# Lives in the operator folder (next to CLAUDE.md and routes.json). Uses tmux,
# or screen when tmux isn't installed (detach with Ctrl-a d there). Activity is
# logged to supervisor.log in this folder.
set -u
cd "$(dirname "$0")" || exit 1
SELF="$PWD/$(basename "$0")"

NAME=xmpp-operator
KICKOFF="Start operator duty per CLAUDE.md: call whoami, read routes.json, check ListAgents, report in one line, then wait for events."
BEAT=.xmpp-heartbeat.json   # written every 20s by xmpp-mcp (XMPP_CHANNEL=true)
STALE=90                    # no heartbeat for this long -> restart (beat: every 20s)
BACKOFF=600                 # after a restart that never produced a heartbeat, wait this long
LOG=supervisor.log

# Login/boot jobs get a minimal PATH; reuse the one saved at setup time
# (echo "$PATH" > .path) so `claude` and tmux are found.
if [ -f .path ]; then
  PATH="$(cat .path)"
  export PATH
fi

if command -v tmux >/dev/null 2>&1; then
  MUX=tmux
elif command -v screen >/dev/null 2>&1; then
  MUX=screen
else
  echo "Install tmux first (macOS: brew install tmux, Ubuntu: sudo apt install tmux)." >&2
  exit 1
fi

log() {
  if [ -f "$LOG" ] && [ "$(wc -c < "$LOG")" -gt 1048576 ]; then mv -f "$LOG" "$LOG.1"; fi
  echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"
}

mtime() {  # epoch seconds, 0 if missing (GNU stat, then BSD/macOS stat)
  stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null || echo 0
}

running() {
  if [ "$MUX" = tmux ]; then
    tmux has-session -t "$NAME" 2>/dev/null
  else
    screen -ls 2>/dev/null | grep -q "[.]$NAME[[:space:]]"
  fi
}

screen_text() {
  if [ "$MUX" = tmux ]; then
    tmux capture-pane -p -t "$NAME" 2>/dev/null
  else
    local f
    f="$(mktemp)"
    screen -S "$NAME" -p 0 -X hardcopy "$f" 2>/dev/null
    LC_ALL=C tr -d '\000' < "$f"
    rm -f "$f"
  fi
}

press_enter() {
  if [ "$MUX" = tmux ]; then
    tmux send-keys -t "$NAME" Enter
  else
    screen -S "$NAME" -p 0 -X stuff $'\r'
  fi
}

press_down() {
  if [ "$MUX" = tmux ]; then
    tmux send-keys -t "$NAME" Down
  else
    screen -S "$NAME" -p 0 -X stuff $'\033[B'
  fi
}

# In a menu the highlighted option has a marker (e.g. ❯) before its text.
yes_trust_selected() {
  screen_text | LC_ALL=C grep -Eq '^[[:space:]]*[^[:space:]]+[[:space:]]+(1\. )?Yes, I trust this folder'
}

stop_session() {
  if [ "$MUX" = tmux ]; then tmux kill-session -t "$NAME" 2>/dev/null; else screen -S "$NAME" -X quit 2>/dev/null; fi
  # The multiplexer hangs up on claude, which ends its xmpp-mcp child. Give it a
  # moment so the next login doesn't race the old session.
  for _ in 1 2 3 4 5; do running || break; sleep 1; done
  sleep 2
}

start_session() {
  # Started from inside another Claude Code session (e.g. by an agent), the
  # environment carries that session's markers, and with them Claude Code turns
  # channels off. Drop every inherited CLAUDE* variable except real user settings.
  local UNSET=() var
  while IFS='=' read -r var _; do
    case "$var" in
      CLAUDE_CONFIG_DIR|CLAUDE_CODE_USE_BEDROCK|CLAUDE_CODE_USE_VERTEX) ;;
      CLAUDE*|MCP_CONNECTION_NONBLOCKING) UNSET+=(-u "$var") ;;
    esac
  done < <(env)
  # Channels are gated by a feature flag that Claude Code can't fetch when
  # telemetry / non-essential traffic is disabled, so the operator (only) runs
  # without those switches. Your other sessions keep them.
  for var in DISABLE_TELEMETRY CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC; do
    if [ -n "${!var:-}" ]; then
      echo "note: $var is set; unsetting it for the operator, channels need it off" >&2
      UNSET+=(-u "$var")
    fi
  done
  local CMD=(env "${UNSET[@]}" MCP_PROTOCOL_NEGOTIATION=legacy
             claude --dangerously-load-development-channels server:xmpp "$KICKOFF")
  touch .started
  if [ "$MUX" = tmux ]; then
    tmux new-session -d -s "$NAME" -x 160 -y 50 -c "$PWD" "${CMD[@]}"
  else
    screen -dmS "$NAME" "${CMD[@]}"
  fi
  # Claude Code asks two questions this script answers, so the operator starts
  # (and restarts) unattended:
  #  * "trust this folder": first start only. This is the operator folder that
  #    setup created (CLAUDE.md, routes.json, this script);
  #  * "Loading development channels": every start. The channel is your own
  #    local xmpp-mcp server.
  local _ trusted=0
  for _ in $(seq 1 90); do
    sleep 1
    case "$(screen_text)" in
      *"Loading development channels"*) press_enter; return 0 ;;
      *"trust this folder"*)
        # The menu may default to "No, exit": move to "Yes" before confirming.
        if [ "$trusted" = 0 ]; then
          local tries
          for tries in 1 2 3; do
            yes_trust_selected && break
            press_down; sleep 1
          done
          if yes_trust_selected; then
            press_enter; trusted=1
            log "first start: accepted 'trust this folder' for $PWD"
          else
            log "first start: could not select 'Yes, I trust this folder'; attach ($SELF) and confirm it"
            return 0
          fi
        fi ;;
    esac
  done
  log "start: no development-channels prompt seen within 90s"
}

restart_session() {
  log "restart: $1"
  stop_session
  start_session
  touch .restarted
}

ensure() {
  if ! running; then
    log "not running -> start"
    start_session
    return
  fi
  local now beat started restarted last age
  now=$(date +%s)
  beat=$(mtime "$BEAT")
  started=$(mtime .started)
  restarted=$(mtime .restarted)
  last=$(( beat > started ? beat : started ))
  age=$(( now - last ))
  [ "$age" -le "$STALE" ] && return
  # Restarted recently and xmpp-mcp still never came up (bad config, server
  # unreachable at login, ...): don't loop; try again after BACKOFF.
  if [ "$beat" -lt "$restarted" ] && [ $(( now - restarted )) -lt "$BACKOFF" ]; then
    return
  fi
  if [ "$beat" -eq 0 ]; then
    restart_session "no heartbeat ${age}s after start (is XMPP_CHANNEL=true registered in this folder?)"
  else
    restart_session "heartbeat stale for ${age}s (xmpp-mcp dead or wedged)"
  fi
}

with_lock() {  # one supervisor action at a time (cron/launchd + manual runs)
  local lock=.supervisor.lock
  if ! mkdir "$lock" 2>/dev/null; then
    if [ $(( $(date +%s) - $(mtime "$lock") )) -gt 300 ]; then
      rm -rf "$lock"; mkdir "$lock" 2>/dev/null || return 0
    else
      return 0
    fi
  fi
  "$@"
  rmdir "$lock" 2>/dev/null
}

case "${1:-}" in
  --stop)
    stop_session
    log "stopped by user"
    echo "operator stopped"
    exit 0 ;;
  --ensure)
    with_lock ensure
    exit 0 ;;
  --restart)
    # Run from inside the operator, killing the session would kill this script
    # too. Hand the work to a detached copy in its own process group.
    ( set -m; nohup "$SELF" --restart-now >/dev/null 2>&1 & )
    echo "operator restarting in the background (see $PWD/$LOG)"
    exit 0 ;;
  --restart-now)
    sleep 2  # let the caller's tool call finish
    with_lock restart_session "requested (--restart)"
    exit 0 ;;
esac

if ! running; then
  with_lock start_session
  log "started (${1:-attach})"
fi

if [ "${1:-}" != "--bg" ] && [ -t 1 ]; then
  if [ "$MUX" = tmux ]; then exec tmux attach -t "$NAME"; else exec screen -r "$NAME"; fi
fi
echo "operator running in $MUX session '$NAME'"
