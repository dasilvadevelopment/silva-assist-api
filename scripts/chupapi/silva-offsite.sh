#!/bin/sh
# Nightly off-site backup of Silva's files and database dumps with restic
# (chupapi, root). Settings in /root/.config/silva-offsite.env.
set -eu
. /root/.config/silva-offsite.env
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE

restic backup --tag silva --host chupapi \
  /datapool/silva/files /datapool/silva/backups
restic forget --tag silva --host chupapi --prune \
  --keep-daily 7 --keep-weekly 4 --keep-monthly 6
# Sundays: verify 5% of the data as well
if [ "$(date +%u)" = 7 ]; then restic check --read-data-subset=5%; fi

mkdir -p /var/lib/silva-offsite
date +%s > /var/lib/silva-offsite/last-success
