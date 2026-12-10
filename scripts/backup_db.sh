#!/bin/sh
# PostgreSQL dump for the silva LXC (see INSTALL.md → Backups).
# Writes /data/backups/silva-YYYY-MM-DD[-label].dump (datapool/silva/backups
# on the host). Keeps 14 days of dumps, and at most the 10 newest
# pre-deploy dumps (scripts/deploy.sh makes one per deploy).
set -eu
cd "$(dirname "$0")/.."
name="silva-$(date +%F)${1:+-$1}.dump"
db="docker compose -f docker-compose.prod.yml exec -T db"
$db pg_dump -U silva -Fc -f "/backups/$name" silva
# Clean up inside the db container: it owns the files.
$db find /backups -name 'silva-*.dump' -mtime +14 -delete
$db sh -c 'ls -1t /backups/silva-*-predeploy-*.dump 2>/dev/null | tail -n +11 | xargs -r rm -f'
echo "backup ok: /data/backups/$name"
