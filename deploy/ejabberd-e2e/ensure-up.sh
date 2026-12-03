#!/usr/bin/env bash
# Keep the xmpp-mcp ejabberd container up. Installed by deploy.py and run by a
# systemd timer (or cron) at boot and every 2 minutes. Idempotent.
#
# Why not just rely on Docker's restart policy? The ports are published on
# BIND_IP, often a VPN (e.g. WireGuard) address. At boot Docker can start before
# that interface exists; the port bind then fails, and Docker never retries a
# container whose start failed. This script waits for the address and brings the
# container up, and also restarts it if its healthcheck reports "unhealthy".
set -u
cd "$(dirname "$0")"

NAME=xmpp-mcp-omemo-ejabberd
LOG=ensure-up.log
BIND_IP=$(sed -n 's/^BIND_IP=//p' .env 2>/dev/null)

log() { echo "$(date -u +%FT%TZ) $*" >> "$LOG"; }
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
  mv -f "$LOG" "$LOG.1"
fi

addr_ready() {
  case "${BIND_IP:-}" in
    ""|0.0.0.0|127.0.0.1) return 0 ;;
  esac
  ip -o addr show 2>/dev/null | grep -q "inet6\? ${BIND_IP}/"
}

# Wait up to 10 minutes for Docker and the bind address (boot ordering).
for _ in $(seq 1 120); do
  if docker info >/dev/null 2>&1 && addr_ready; then
    break
  fi
  sleep 5
done
if ! docker info >/dev/null 2>&1; then
  log "docker not reachable; giving up for now"
  exit 1
fi
if ! addr_ready; then
  log "bind address ${BIND_IP} not present; trying anyway"
fi

state=$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$NAME" 2>/dev/null || echo missing)
case "$state" in
  "running healthy"|"running starting")
    exit 0
    ;;
  "running unhealthy")
    log "container unhealthy -> docker restart"
    docker restart "$NAME" >> "$LOG" 2>&1
    ;;
  *)
    log "container state '${state}' -> docker compose up -d"
    docker compose up -d >> "$LOG" 2>&1 || log "compose up failed (exit $?)"
    ;;
esac
