#!/bin/sh
# Silva health check for chupapi (root, systemd timer every 5 minutes).
# Alerts via the ntfy topic from ZED (/etc/zfs/zed.d/zed.rc): once when a
# check starts failing, again every 6 hours while it keeps failing, and a
# "recovered" message when it passes again.
set -u

URL="https://silva.taile3e54e.ts.net/health"
BACKUPS=/datapool/silva/backups
OFFSITE_STAMP=/var/lib/silva-offsite/last-success
STATE=/var/lib/silva-healthcheck
REPEAT=21600   # seconds between repeated alerts

. /etc/zfs/zed.d/zed.rc
mkdir -p "$STATE"
now=$(date +%s)

notify() { # title, message, priority, tags
  [ -n "${ZED_NTFY_TOPIC:-}" ] || return 0
  if [ -n "${ZED_NTFY_ACCESS_TOKEN:-}" ]; then
    curl -fsS -m 20 -H "Authorization: Bearer $ZED_NTFY_ACCESS_TOKEN" \
      -H "Title: $1" -H "Priority: $3" -H "Tags: $4" -d "$2" \
      "${ZED_NTFY_URL:-https://ntfy.sh}/$ZED_NTFY_TOPIC" >/dev/null
  else
    curl -fsS -m 20 -H "Title: $1" -H "Priority: $3" -H "Tags: $4" -d "$2" \
      "${ZED_NTFY_URL:-https://ntfy.sh}/$ZED_NTFY_TOPIC" >/dev/null
  fi
}

# check NAME OK MESSAGE
check() {
  name=$1 ok=$2 msg=$3 file="$STATE/$1"
  if [ "$ok" = yes ]; then
    if [ -f "$file" ]; then
      rm -f "$file"
      notify "Silva: $name OK again" "$name recovered." default white_check_mark
    fi
    return
  fi
  last=$(cat "$file" 2>/dev/null || echo 0)
  if [ $((now - last)) -ge $REPEAT ]; then
    echo "$now" > "$file"
    notify "Silva: $name" "$msg" high warning
  fi
  echo "FAIL $name: $msg"
}

# 1. API reachable and healthy (3 tries, so a deploy restart doesn't alert)
ok=no
for i in 1 2 3; do
  if curl -fsS -m 15 "$URL" >/dev/null 2>&1; then ok=yes; break; fi
  sleep 30
done
check api "$ok" "$URL is not answering (CT 119 on hooyah)."

# 2. Newest database dump younger than 26 hours
newest=$(find "$BACKUPS" -maxdepth 1 -name '*.dump' -printf '%T@\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1)
if [ -n "$newest" ] && [ $((now - newest)) -lt 93600 ]; then ok=yes; else ok=no; fi
check backup "$ok" "No database dump in $BACKUPS from the last 26 hours."

# 3. Off-site backup succeeded in the last 50 hours (only once it is set up)
if [ -f /root/.config/silva-offsite.env ]; then
  last=$(cat "$OFFSITE_STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -lt 180000 ]; then ok=yes; else ok=no; fi
  check offsite "$ok" "No successful off-site backup in the last 50 hours (journalctl -u silva-offsite)."
fi
exit 0
