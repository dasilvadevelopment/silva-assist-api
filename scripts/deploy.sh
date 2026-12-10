#!/bin/sh
# Build and (re)start Silva on the LXC: dump the database, build the image,
# run the migrations, start, and wait until it is healthy. When the new
# version doesn't come up healthy, the previous image is started again
# (the migration is not undone — restore the pre-deploy dump or roll back
# the ZFS snapshot for that, see INSTALL.md → Updates).
#
# Run by the GitHub Actions deploy job (as user "deploy"), or by hand:
#   sh /opt/silva/api/scripts/deploy.sh [label]
set -eu
cd "$(dirname "$0")/.."
version="${1:-manual}"
compose="docker compose -f docker-compose.prod.yml"

if [ ! -f .env ]; then
    echo "Code is in place, but there is no .env yet: nothing started (INSTALL.md → 5. Settings)."
    exit 0
fi

echo "==> Deploying $version"
if $compose ps --status running --services 2>/dev/null | grep -qx db; then
    sh ./scripts/backup_db.sh "predeploy-$version"
    # Ask hooyah for snapshots of this CT (pct snapshot) and of the files
    # on chupapi's datapool (silva-snapshot.path, INSTALL.md → 8. Updates).
    token="$version-$(date +%s)"
    if [ -d /data/deploy ] && echo "$token" > /data/deploy/.snapshot-request 2>/dev/null; then
        waited=0
        while ! grep -qs "^$token " /data/deploy/.snapshot-done && [ "$waited" -lt 60 ]; do
            sleep 1
            waited=$((waited + 1))
        done
        if grep -qs "^$token " /data/deploy/.snapshot-done; then
            echo "==> Snapshot $(cut -d' ' -f2 /data/deploy/.snapshot-done)"
        else
            echo "!! No snapshot (is silva-snapshot.path set up on hooyah?) — continuing with the dump only" >&2
        fi
    else
        echo "!! /data/deploy is missing — no snapshot, continuing with the dump only" >&2
    fi
fi
if docker image inspect silva-api:latest >/dev/null 2>&1; then
    docker image tag silva-api:latest silva-api:previous
fi

$compose build api
$compose up -d --wait db
$compose run --rm api alembic upgrade head

# The first start downloads the embedding model (~2 GB): allow 20 minutes.
if $compose up -d --wait --wait-timeout 1200; then
    echo "==> $version is up"
    docker image prune -f >/dev/null
    exit 0
fi

echo "!! $version did not become healthy — logs:" >&2
$compose logs --tail 80 api >&2 || true
if docker image inspect silva-api:previous >/dev/null 2>&1; then
    echo "!! Rolling back to the previous image" >&2
    docker image tag silva-api:previous silva-api:latest
    $compose up -d --no-build --force-recreate api || true
fi
exit 1
