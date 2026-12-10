#!/bin/sh
# Nightly PostgreSQL dump for the silva LXC (see INSTALL.md → Backups).
# Writes /data/backups/silva-YYYY-MM-DD.dump (datapool/silva/backups on the
# host) and keeps the last 14 days.
set -eu
cd "$(dirname "$0")/.."
stamp=$(date +%F)
docker compose -f docker-compose.prod.yml exec -T db \
    pg_dump -U silva -Fc -f "/backups/silva-$stamp.dump" silva
find /data/backups -name 'silva-*.dump' -mtime +14 -delete
echo "backup ok: /data/backups/silva-$stamp.dump"
