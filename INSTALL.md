# Running Silva on its own LXC (hooyah)

This moves the API from the laptop to **CT 119 `silva`** on the Proxmox
node **hooyah** (the Dell, 192.168.0.10): an unprivileged Debian 13
container with Docker Compose (API + PostgreSQL/pgvector) and Tailscale
Serve publishing it as **https://silva.taile3e54e.ts.net** (tailnet only,
no port forwarding). The uploaded files stay on chupapi's ZFS mirror
`datapool/silva`, shared to hooyah over NFS. That keeps chupapi's RAM for
the LLM.

```
phone / laptop ──tailnet──► silva (CT 119 on hooyah)
                            ├─ tailscale serve :443 → 127.0.0.1:8000
                            ├─ docker: api  (uvicorn, e5 + whisper + Piper on CPU)
                            │          db   (pgvector/pg17, volume on the CT rootfs, hooyah local-lvm)
                            ├─ /data/files   ← NFS chupapi:/datapool/silva/files
                            ├─ /data/backups ← NFS chupapi:/datapool/silva/backups
                            └─ /data/deploy  = hooyah:/var/lib/silva-deploy (snapshot requests)
            ──► VM 116 llama-swap  http://100.108.35.113:8080/v1  (qwen4)
            ──► SearXNG, Nextcloud (CalDAV), ntfy.sh (push)
```

Updates deploy automatically: every push to the `development` branch is
tested on GitHub and then deployed by a runner inside the container, with
a snapshot first (sections 4 and 8).

Where each command runs:

- **chupapi** — the Proxmox host 192.168.0.50, as root (no `sudo` — it
  isn't installed there).
- **hooyah** — the Proxmox host 192.168.0.10, as root. From chupapi:
  `ssh -o HostKeyAlias=hooyah -o UserKnownHostsFile=/etc/pve/nodes/hooyah/ssh_known_hosts root@192.168.0.10`
  (Proxmox 9 keeps each node's host key there, not in `known_hosts`, so a
  plain `ssh root@192.168.0.10` fails with "Host key verification
  failed"). The same goes the other way, hooyah → chupapi.
- **CT** — inside the container (`pct enter 119` on hooyah; you are root).
- **laptop** — PowerShell on the Windows laptop.

Sizing: 4 cores and **6 GB RAM** + 2 GB swap. The e5 embedder (~2.5 GB),
whisper `small` (~1 GB) and two Piper voices (~0.3 GB) all stay loaded;
with 4 GB the container gets OOM-killed as soon as voice is used next to
an upload.

---

## 1. Files on datapool, shared to hooyah (chupapi)

```bash
zfs create datapool/silva
zfs create datapool/silva/files
zfs create datapool/silva/backups
# Unprivileged CT: container uid N is host uid 100000+N (NFS keeps the numbers).
# The API runs as uid 1000 in Docker → 101000; dumps are written as CT root → 100000.
chown 101000:101000 /datapool/silva/files
chown 100000:100000 /datapool/silva/backups
```

Share both datasets with hooyah only (each dataset is its own filesystem,
so both are exported):

```bash
apt install -y nfs-kernel-server
cat >> /etc/exports <<'EOF'
/datapool/silva/files   192.168.0.10(rw,sync,no_subtree_check)
/datapool/silva/backups 192.168.0.10(rw,sync,no_subtree_check)
EOF
exportfs -ra
```

Check:

```bash
zfs list -r datapool/silva
ls -ldn /datapool/silva/files /datapool/silva/backups
exportfs -v
```

`ls -ldn` shows `101000 101000` for files and `100000 100000` for
backups; `exportfs -v` lists both paths for 192.168.0.10.

## 2. Mounts and the container (hooyah)

Mount the shares:

```bash
apt install -y nfs-common
mkdir -p /mnt/silva/files /mnt/silva/backups
cat >> /etc/fstab <<'EOF'
192.168.0.50:/datapool/silva/files   /mnt/silva/files   nfs4 rw,hard,_netdev 0 0
192.168.0.50:/datapool/silva/backups /mnt/silva/backups nfs4 rw,hard,_netdev 0 0
EOF
systemctl daemon-reload
mount /mnt/silva/files
mount /mnt/silva/backups
```

Check:

```bash
findmnt -t nfs4
setpriv --reuid=100000 --regid=100000 --clear-groups touch /mnt/silva/backups/.nfs-test && ls -ln /mnt/silva/backups/.nfs-test && rm /mnt/silva/backups/.nfs-test
setpriv --reuid=101000 --regid=101000 --clear-groups touch /mnt/silva/files/.nfs-test && ls -ln /mnt/silva/files/.nfs-test && rm /mnt/silva/files/.nfs-test
```

Both mounts are listed, and the test files are owned by `100000` and
`101000`: the container's root and its API user can write. (Root on
hooyah itself can't — it is "squashed" to nobody on the share — that's
intended.)

The folder the deploy uses to ask hooyah for a snapshot (section 8):

```bash
mkdir -p /var/lib/silva-deploy
chmod 1777 /var/lib/silva-deploy
```

A hookscript that refuses to start the container while the NFS shares are
missing (otherwise uploads would land on hooyah's own disk when chupapi
is down):

Hookscripts live on a storage with the `snippets` content type. See what
`local` allows now and add `snippets` to that list:

```bash
grep -A4 '^dir: local$' /etc/pve/storage.cfg
```

For example, when it shows `content iso,vztmpl,backup,import`:

```bash
pvesm set local --content iso,vztmpl,backup,import,snippets
```

```bash
mkdir -p /var/lib/vz/snippets
cat > /var/lib/vz/snippets/silva-nfs-check.sh <<'EOF'
#!/bin/sh
# Proxmox hookscript for CT 119: only start with chupapi's NFS shares mounted.
phase="$2"
if [ "$phase" = "pre-start" ]; then
  for m in /mnt/silva/files /mnt/silva/backups; do
    mountpoint -q "$m" || mount "$m" || { echo "silva: $m is not mounted (is chupapi up?)" >&2; exit 1; }
  done
fi
exit 0
EOF
chmod 755 /var/lib/vz/snippets/silva-nfs-check.sh
```

Get the current Debian 13 template:

```bash
pveam update
pveam available --section system | grep debian-13
```

Download the newest one listed (the name below is an example — use the one
from the list):

```bash
pveam download local debian-13-standard_13.1-2_amd64.tar.zst
```

Create CT 119 (unprivileged, nesting + keyctl for Docker, 32 GB rootfs on
`local-lvm`, starts on boot after the other guests):

```bash
pct create 119 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst \
  --hostname silva \
  --cores 4 --memory 6144 --swap 2048 \
  --rootfs local-lvm:32 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 \
  --features nesting=1,keyctl=1 \
  --ostype debian --onboot 1 --startup order=90,up=0 \
  --hookscript local:snippets/silva-nfs-check.sh
pct set 119 -mp0 /mnt/silva/files,mp=/data/files \
  -mp1 /mnt/silva/backups,mp=/data/backups \
  -mp2 /var/lib/silva-deploy,mp=/data/deploy
```

TUN device for Tailscale:

```bash
cat >> /etc/pve/lxc/119.conf <<'EOF'
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file
EOF
pct start 119
```

Check:

```bash
pct status 119
pct config 119
pct exec 119 -- ls -ldn /data/files /data/backups /data/deploy /dev/net/tun
```

`status: running`; the config shows `features: keyctl=1,nesting=1`, the
hookscript, `mp0`–`mp2` and the two `lxc.` lines; inside, `/data/files`
is owned by `1000 1000` and `/dev/net/tun` exists.

## 3. Base system, Docker and Tailscale (CT)

On hooyah:

```bash
pct enter 119
```

```bash
apt update && apt full-upgrade -y
apt install -y curl git ca-certificates openssl nano unattended-upgrades
curl -fsSL https://get.docker.com | sh
curl -fsSL https://tailscale.com/install.sh | sh
```

Check:

```bash
docker info --format '{{.ServerVersion}} {{.Driver}}'
docker compose version
docker run --rm hello-world
tailscale version
```

The storage driver is `overlay2` (or `overlayfs`).

**Tailscale tag.** In the Tailscale admin console → Access controls, make
sure the tag exists (and, if your policy restricts traffic, that silva can
reach the LLM VM, SearXNG and Nextcloud, and your devices can reach silva):

```json
"tagOwners": {
  "tag:silva": ["autogroup:admin"]
},
"grants": [
  { "src": ["autogroup:member"], "dst": ["tag:silva"], "ip": ["443"] },
  { "src": ["tag:silva"], "dst": ["tag:llm"], "ip": ["8080"] }
]
```

(Only add grants if you use them already; with the default allow-all
policy nothing is needed besides `tagOwners`.)

Bring it up (open the printed login URL on the laptop):

```bash
tailscale up --hostname=silva --advertise-tags=tag:silva
```

Check:

```bash
tailscale status
tailscale ip -4
curl -fsS http://100.108.35.113:8080/v1/models | head -c 300; echo
```

The last command lists `qwen4` — the LLM is reachable from the container.

## 4. Deploy user, GitHub runner and the code (CT)

Code reaches the container only through GitHub Actions: every push to the
`development` branch runs the tests on GitHub, then a **self-hosted
runner inside this CT** copies the code to `/opt/silva/api` and runs
`scripts/deploy.sh` (dump, snapshot, build, migrate, restart, health
check, roll back the image when unhealthy). The runner only makes
outgoing connections to GitHub — nothing is opened up. The workflow is
`.github/workflows/deploy.yml`; it only reacts to pushes and the "Run
workflow" button, never to pull requests (keep the repo private).

A dedicated user runs the runner and the deploys:

```bash
apt install -y rsync
useradd -m -s /bin/bash deploy
usermod -aG docker deploy
mkdir -p /opt/silva/api
chown -R deploy:deploy /opt/silva
```

Check:

```bash
id deploy
su - deploy -c 'docker ps'
ls -ld /opt/silva/api
```

`id` lists the `docker` group; `docker ps` works as deploy (an empty list).

**Register the runner.** On GitHub: the silva-assist-api repo → Settings
→ Actions → Runners → **New self-hosted runner** → Linux, x64. That page
shows the download commands with the current version and a one-hour
registration token. Run them as `deploy`, with these options for
`config.sh`:

```bash
su - deploy
mkdir actions-runner && cd actions-runner
# paste the "Download" commands from the GitHub page here (curl … and tar xzf …)
./config.sh --url https://github.com/dasilvadevelopment/silva-assist-api \
  --token <TOKEN-FROM-THE-PAGE> --name silva-ct119 --labels silva --unattended
exit
```

Back as root, install its dependencies and run it as a service:

```bash
cd /home/deploy/actions-runner
./bin/installdependencies.sh
./svc.sh install deploy
./svc.sh start
```

Check:

```bash
./svc.sh status
```

It says `active (running)`, and on GitHub (Settings → Actions → Runners)
**silva-ct119** is listed as *Idle* with the label `silva`.

**First code.** On the laptop, commit the work (including
`.github/workflows/deploy.yml`) and push it to `development`. In the
repo's **Actions** tab, "Test and deploy" runs: the tests, then the
deploy job on silva-ct119, which puts the code in `/opt/silva/api` and
stops with "there is no .env yet". (Without a new commit: Actions → Test
and deploy → **Run workflow** → branch `development`.)

Check (CT):

```bash
ls /opt/silva/api
```

shows `app`, `alembic`, `docker-compose.prod.yml`, `scripts`, ….

### 4b. Settings (CT)

Create the production `.env`:

```bash
cd /opt/silva/api
cp .env.example .env
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" >> .env
chown deploy:deploy .env
chmod 600 .env
nano .env
```

Set at least these (the rest can keep the defaults):

```ini
DEBUG=false
LLM_BASE_URL="http://100.108.35.113:8080/v1"
LLM_DEFAULT_MODEL="qwen4"
TIMEZONE="Europe/Amsterdam"

# DATABASE_URL and STORAGE_ROOT are set by docker-compose.prod.yml — leave the lines as they are.

AUTH_USERNAME="kevin"
# AUTH_PASSWORD_HASH='…'   ← next step (or copy the line from the laptop's .env)

SEARXNG_URL="https://searxng.taile3e54e.ts.net"

CALDAV_URL="https://nextcloud.taile3e54e.ts.net/remote.php/dav"
CALDAV_USERNAME="kevin"
CALDAV_APP_PASSWORD="xxxxx-xxxxx-xxxxx-xxxxx-xxxxx"
CALDAV_TODO_LIST="Silva"

VAPID_SUBJECT="mailto:you@example.com"
BRIEFING_TIME="07:30"

WHISPER_MODEL="small"
```

Notifications need nothing else: the API pushes to the UnifiedPush
endpoint that ntfy on the phone registered (encrypted Web Push, via
ntfy.sh); the VAPID keys are generated on first start and stored in the
database.

Build the image, then make the login hash (it asks for the password
twice and prints one line):

```bash
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml run --rm --no-deps api python scripts/hash_password.py --print
```

Paste the printed `AUTH_PASSWORD_HASH='…'` line into `.env` (keep the
single quotes — the hash contains `$`).

Check:

```bash
grep -E '^(AUTH_USERNAME|AUTH_PASSWORD_HASH|LLM_BASE_URL|LLM_DEFAULT_MODEL|CALDAV_URL|POSTGRES_PASSWORD)=' .env | sed 's/=.*/=…set/'
docker image ls silva-api
```

## 5. Database (CT)

```bash
cd /opt/silva/api
docker compose -f docker-compose.prod.yml up -d db
```

Check:

```bash
docker compose -f docker-compose.prod.yml ps
docker compose -f docker-compose.prod.yml exec db psql -U silva -c 'select version();'
```

### 5a. Bring over the data from the laptop (optional)

Skip this for a fresh start.

**laptop** — in `C:\github\silva\silva-assist-api`, with the dev database
running (`docker compose up -d`) and the dev API stopped:

```powershell
docker compose exec db pg_dump -U silva -Fc -f /tmp/silva.dump silva
docker compose cp db:/tmp/silva.dump .\silva.dump
scp .\silva.dump root@192.168.0.50:/datapool/silva/backups/laptop.dump
scp -r .\data\files root@192.168.0.50:/datapool/silva/
```

(The second `scp` merges the laptop's `data\files` into
`/datapool/silva/files`.)

**chupapi** — give the files to the API's user:

```bash
chown -R 101000:101000 /datapool/silva/files
chown 100000:100000 /datapool/silva/backups/laptop.dump
```

**CT** — restore into the fresh database:

```bash
cd /opt/silva/api
docker compose -f docker-compose.prod.yml exec -T db pg_restore -U silva -d silva --clean --if-exists --no-owner /backups/laptop.dump
```

Check:

```bash
docker compose -f docker-compose.prod.yml exec db psql -U silva -c 'select count(*) from files;'
find /data/files -type f | wc -l
```

Both numbers should be about the same.

### 5b. First start (CT)

The same script the pipeline runs: build, migrations, start, wait until
healthy.

```bash
su deploy -c 'sh /opt/silva/api/scripts/deploy.sh'
```

The first start downloads the e5 embedding model (~2 GB) into the
`models` volume, so it takes a few minutes before it prints `==> manual
is up`. Whisper (~480 MB) and the Piper voices (~60 MB each) download the
first time you talk to Silva. From now on every push to `development`
deploys by itself.

Check:

```bash
cd /opt/silva/api
docker compose -f docker-compose.prod.yml run --rm api alembic current
docker compose -f docker-compose.prod.yml ps
curl -fsS http://127.0.0.1:8000/health; echo
```

`alembic current` shows the newest revision with `(head)`; both services
are `healthy`; health answers `{"status":"healthy",…}`.

## 6. HTTPS on the tailnet (CT)

```bash
tailscale serve --bg http://127.0.0.1:8000
```

Check:

```bash
tailscale serve status
curl -fsS https://silva.taile3e54e.ts.net/health; echo
```

From the phone (Tailscale on): open https://silva.taile3e54e.ts.net/health
in the browser → `{"status":"healthy","service":"Silva API"}`.

## 7. Backups

What lives where:

- uploaded files and database dumps: chupapi's `datapool` mirror
  (`datapool/silva/files`, `datapool/silva/backups`);
- the running database, model cache and code: the CT rootfs on hooyah's
  single disk — covered by the nightly dump below, the deploy snapshots
  (section 8) and a weekly vzdump.

**Nightly database dump (CT)** into `datapool/silva/backups`, keeping 14
days (`scripts/backup_db.sh`):

```bash
cat > /etc/systemd/system/silva-backup.service <<'EOF'
[Unit]
Description=Silva PostgreSQL dump
After=docker.service

[Service]
Type=oneshot
ExecStart=/bin/sh /opt/silva/api/scripts/backup_db.sh
EOF
cat > /etc/systemd/system/silva-backup.timer <<'EOF'
[Unit]
Description=Nightly Silva PostgreSQL dump

[Timer]
OnCalendar=*-*-* 02:30
Persistent=true

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now silva-backup.timer
systemctl start silva-backup.service
```

Check:

```bash
systemctl list-timers silva-backup.timer
journalctl -u silva-backup.service -n 5 --no-pager
ls -lh /data/backups/
```

**Weekly vzdump of the CT (hooyah).** The cluster's `backups` storage is
chupapi-only, so this job writes to hooyah's `local` storage and keeps 3.
The NFS bind mounts are not part of it (they are on datapool already).

```bash
pvesh create /cluster/backup --id silva-weekly --node hooyah --vmid 119 \
  --storage local --schedule 'sun 03:00' --mode snapshot --compress zstd \
  --prune-backups keep-last=3 --enabled 1
```

Check:

```bash
pvesh get /cluster/backup/silva-weekly
vzdump 119 --storage local --mode snapshot --compress zstd
pvesm list local --content backup | grep vzdump-lxc-119
```

(The `vzdump` line runs one right away to test it.)

**Daily snapshots of the files (chupapi)**, keeping 14:

```bash
cat > /etc/cron.d/silva-snapshots <<'EOF'
15 3 * * * root zfs snapshot datapool/silva/files@daily-$(date +\%F) && zfs list -H -t snapshot -o name -s creation datapool/silva/files | grep '@daily-' | head -n -14 | xargs -r -n1 zfs destroy
EOF
```

Check (the day after):

```bash
zfs list -t snapshot -r datapool/silva/files
```

## 8. Updates (automatic from `development`) and rollback

Push to `development` → GitHub runs the tests → when they pass, the
runner in CT 119 deploys (`scripts/deploy.sh`):

1. pre-deploy database dump `silva-<date>-predeploy-<commit>.dump` in
   `/datapool/silva/backups` (the 10 newest are kept);
2. snapshots, made by hooyah (set up below): `pct snapshot` of the CT
   (database, models, code) and a ZFS snapshot of `datapool/silva/files`
   on chupapi, with the same name;
3. build the image, run the migrations, restart;
4. wait until the API is healthy — if it isn't, the previous image is
   started again and the run is marked failed (red in the Actions tab).

Follow a deploy in the repo's **Actions** tab, or in the CT:

```bash
journalctl -u 'actions.runner.*' -f
```

**Snapshots per deploy (hooyah).** The CT can't snapshot itself:
`deploy.sh` writes a request into `/data/deploy` and this unit on hooyah
makes the snapshots (keeping the 10 newest `deploy…` ones). It reaches
chupapi over the cluster's root SSH (with the node's host key from
`/etc/pve/nodes/chupapi/ssh_known_hosts`).

Check that SSH first:

```bash
ssh -o HostKeyAlias=chupapi -o UserKnownHostsFile=/etc/pve/nodes/chupapi/ssh_known_hosts -o BatchMode=yes root@192.168.0.50 zfs list datapool/silva/files
```

```bash
cat > /usr/local/sbin/silva-snapshot <<'EOF'
#!/bin/sh
# Snapshot CT 119 (pct) and chupapi's datapool/silva/files (ZFS) when the
# silva deploy asks for it (request file written by scripts/deploy.sh).
set -eu
dir=/var/lib/silva-deploy
[ -f "$dir/.snapshot-request" ] || exit 0
token=$(head -c 80 "$dir/.snapshot-request" | tr -cd 'A-Za-z0-9._-')
rm -f "$dir/.snapshot-request" "$dir/.snapshot-done"
commit=$(echo "$token" | cut -d- -f1 | tr -cd 'A-Za-z0-9' | cut -c1-7)
snap="deploy$(date +%Y%m%d%H%M%S)${commit:+_$commit}"
pct snapshot 119 "$snap" --description "before deploy $token"
ssh -o HostKeyAlias=chupapi -o UserKnownHostsFile=/etc/pve/nodes/chupapi/ssh_known_hosts -o BatchMode=yes root@192.168.0.50 zfs snapshot "datapool/silva/files@$snap"
# keep the 10 newest deploy snapshots on both sides
pct listsnapshot 119 | grep -o 'deploy[0-9]\{14\}[A-Za-z0-9_]*' | sort | head -n -10 | xargs -r -n1 pct delsnapshot 119
ssh -o HostKeyAlias=chupapi -o UserKnownHostsFile=/etc/pve/nodes/chupapi/ssh_known_hosts -o BatchMode=yes root@192.168.0.50 \
  "zfs list -H -t snapshot -o name -s creation datapool/silva/files | grep '@deploy' | head -n -10 | xargs -r -n1 zfs destroy"
echo "$token $snap" > "$dir/.snapshot-done"
chmod 644 "$dir/.snapshot-done"
EOF
chmod 755 /usr/local/sbin/silva-snapshot
cat > /etc/systemd/system/silva-snapshot.service <<'EOF'
[Unit]
Description=Snapshots for a silva deploy

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/silva-snapshot
EOF
cat > /etc/systemd/system/silva-snapshot.path <<'EOF'
[Unit]
Description=Watch for silva deploy snapshot requests

[Path]
PathExists=/var/lib/silva-deploy/.snapshot-request

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now silva-snapshot.path
```

Check (hooyah):

```bash
systemctl is-active silva-snapshot.path
echo test-1 > /var/lib/silva-deploy/.snapshot-request; sleep 10
cat /var/lib/silva-deploy/.snapshot-done
pct listsnapshot 119
ssh -o HostKeyAlias=chupapi -o UserKnownHostsFile=/etc/pve/nodes/chupapi/ssh_known_hosts root@192.168.0.50 zfs list -t snapshot -o name datapool/silva/files | grep deploy
```

`.snapshot-done` holds `test-1 deploy<timestamp>_test`; the snapshot is
listed for the CT and for the files. A deploy log then shows
`==> Snapshot deploy…`.

**Deploy by hand** (e.g. after changing `.env`) — same steps, without
GitHub (CT):

```bash
su deploy -c 'sh /opt/silva/api/scripts/deploy.sh'
```

(Only `.env` changed? `docker compose -f docker-compose.prod.yml up -d`
in `/opt/silva/api` is enough.)

**Rollback** — when a deploy is bad, also after its migration already ran
(the CT snapshot holds the old database and code). Pick the snapshot made
*before* the bad deploy (its name ends with that deploy's commit):

hooyah:

```bash
pct listsnapshot 119
SNAP=deploy20261210093000_abc1234
pct stop 119
pct rollback 119 "$SNAP"
ssh -o HostKeyAlias=chupapi -o UserKnownHostsFile=/etc/pve/nodes/chupapi/ssh_known_hosts root@192.168.0.50 zfs rollback -r "datapool/silva/files@$SNAP"
pct start 119
```

Check:

```bash
pct exec 119 -- curl -fsS http://127.0.0.1:8000/health; echo
```

Then revert or fix the bad commit on `development` — the next push
deploys again. (The database alone can also go back with the pre-deploy
dump: `pg_restore … --clean --if-exists` as in 5a.)

## 9. The app: built by GitHub (phone)

`silva-assist-ui/.github/workflows/android.yml` builds the Android apps on
GitHub — no Android Studio needed:

- every push to `development` in silva-assist-ui → **Silva** (release build,
  talks to `https://silva.taile3e54e.ts.net`, no laptop needed);
- Actions → **Android builds** → Run workflow → `development` or `both` →
  also **Silva Dev** (the development build, for `npm start` on the laptop).

Each run publishes a GitHub release `android-<n>` with the APK(s). On the
Fold: open the repo's **Releases** in the browser or GitHub app (logged in,
the repo is private) → download `silva-<sha>.apk` → open it → Install
(allow "install unknown apps" for the browser once). Updates install over
the previous one; your login and settings stay. The 5 newest Android
releases are kept.

Both apps install side by side and are signed with the Expo template's
debug key — fine for your own phone, and every build uses the same key.

On the phone, in **Silva**: log in → Settings → Notifications → Turn on →
Send test notification. Settings → Voice → Open assistant settings →
Digital assistant app → **Silva** (not Silva Dev), and set the side button
(Settings → Advanced features → Side button → Press and hold → Digital
assistant; if your One UI doesn't offer that, use Double press → Open app →
Silva, and the "Talk to Silva" shortcut / Quick Settings tile).

## 10. Final checklist

CT running on hooyah, on boot, right features (hooyah):

```bash
pct status 119
pct config 119 | grep -E 'onboot|features|hookscript|mp[0-2]|memory|cores'
findmnt -t nfs4
```

Tailscale up and serving (hooyah):

```bash
pct exec 119 -- tailscale status --self
pct exec 119 -- tailscale serve status
```

Runner online and the last deploy green (GitHub → Actions → "Test and
deploy"), and the snapshot hook armed (hooyah):

```bash
pct exec 119 -- bash -c 'cd /home/deploy/actions-runner && ./svc.sh status | head -3'
systemctl is-active silva-snapshot.path
```

Containers healthy, migrations at head (hooyah):

```bash
pct exec 119 -- bash -c 'cd /opt/silva/api && docker compose -f docker-compose.prod.yml ps && docker compose -f docker-compose.prod.yml run --rm api alembic current'
```

Health over HTTPS (also open it in the phone's browser):

```bash
curl -fsS https://silva.taile3e54e.ts.net/health; echo
```

Login (replace the password):

```bash
curl -fsS -X POST https://silva.taile3e54e.ts.net/api/auth/login -H 'Content-Type: application/json' -d '{"username": "kevin", "password": "…", "device": "checklist"}'
```

→ `{"token": "…"}`. Then, with that token:

```bash
TOKEN=paste-the-token-here
curl -fsS https://silva.taile3e54e.ts.net/api/llm/models -H "Authorization: Bearer $TOKEN"; echo
curl -fsS https://silva.taile3e54e.ts.net/api/planner/status -H "Authorization: Bearer $TOKEN"; echo
curl -fsS https://silva.taile3e54e.ts.net/api/voice/status -H "Authorization: Bearer $TOKEN"; echo
```

Models include `qwen4`; the planner says CalDAV is configured; voice is
enabled.

Upload and chat — in the Silva app: upload a receipt photo (Home →
Camera) → it gets filed; in Chat ask "what did I just upload?" → the
answer cites the file. The file is on datapool (chupapi):

```bash
find /datapool/silva/files -mmin -30 -type f
```

Notification test (after turning notifications on in the app):

```bash
curl -fsS -X POST "https://silva.taile3e54e.ts.net/api/push/test?channel=Reminders" -H "Authorization: Bearer $TOKEN"; echo
```

→ `{"delivered": 1}` and a Silva notification on the phone.

Voice: hold the side button, ask "wat staat er vandaag op mijn agenda?" →
the answer is shown and read aloud.

Backups (chupapi, then hooyah):

```bash
ls -lh /datapool/silva/backups/
```

```bash
pvesm list local --content backup | grep vzdump-lxc-119
```

## 11. Monitoring (chupapi)

Every 5 minutes chupapi checks that the API answers, that last night's
database dump exists and (once section 12 is done) that the off-site backup
ran. Alerts go through chupapi's `/usr/local/bin/notify` helper (same ntfy
topic as ZFS/SMART; problems at priority 4, recoveries at 3): once when something breaks, every 6 hours while it
stays broken, and once when it recovers. (Script also in the API repo:
`scripts/chupapi/silva-healthcheck.sh`.)

```bash
cat > /usr/local/sbin/silva-healthcheck <<'EOF'
#!/bin/sh
# Silva health check for chupapi (root, systemd timer every 5 minutes).
# Alerts via chupapi's /usr/local/bin/notify helper: once when a
# check starts failing, again every 6 hours while it keeps failing, and a
# "recovered" message when it passes again.
set -u

URL="https://silva.taile3e54e.ts.net/health"
BACKUPS=/datapool/silva/backups
OFFSITE_STAMP=/var/lib/silva-offsite/last-success
STATE=/var/lib/silva-healthcheck
REPEAT=21600   # seconds between repeated alerts

mkdir -p "$STATE"
now=$(date +%s)

notify() { # title, message, priority (high|default), tags
  case "$3" in high) p=4 ;; *) p=3 ;; esac
  printf '%s\n' "$2" | /usr/local/bin/notify -t "$1" -p "$p" -g "$4"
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
EOF
chmod 755 /usr/local/sbin/silva-healthcheck

cat > /etc/systemd/system/silva-healthcheck.service <<'EOF'
[Unit]
Description=Silva health check
After=network-online.target tailscaled.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/silva-healthcheck
EOF

cat > /etc/systemd/system/silva-healthcheck.timer <<'EOF'
[Unit]
Description=Silva health check every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now silva-healthcheck.timer
```

Check it ran clean (no `FAIL` lines):

```bash
systemctl start silva-healthcheck.service; journalctl -u silva-healthcheck -n 5 --no-pager
```

Alert test — stop the API on hooyah for a few minutes:

```bash
pct exec 119 -- docker stop silva-api-1
```

→ within ~7 minutes an ntfy "Silva: api" alert. Then start it again and
wait for "Silva: api OK again":

```bash
pct exec 119 -- docker start silva-api-1
```

## 12. Off-site backup (chupapi)

Everything above lives in the house (chupapi + hooyah). This copies the
uploaded files and the database dumps, encrypted, to a Hetzner Storage Box
every night with restic, keeping 7 daily, 4 weekly and 6 monthly versions.

**Storage Box** (one-time, in the browser): Hetzner Robot → Storage Box →
order BX11 (1 TB) → in its settings turn on **SSH support** and
**External reachability**, and set a password. Note the username (`uXXXXXX`).

Install restic and give chupapi an SSH key for the box (enter the box
password once):

```bash
apt install -y restic
ssh-keygen -t ed25519 -N '' -f /root/.ssh/silva-offsite
BOX=uXXXXXX
cat /root/.ssh/silva-offsite.pub | ssh -p 23 $BOX@$BOX.your-storagebox.de install-ssh-key
cat >> /root/.ssh/config <<EOF

Host silva-offsite
    HostName $BOX.your-storagebox.de
    User $BOX
    Port 23
    IdentityFile /root/.ssh/silva-offsite
EOF
```

Check the key works (no password prompt):

```bash
ssh silva-offsite ls
```

Repository password and settings — **store a copy of the password in your
password manager**; without it the backup can't be read:

```bash
mkdir -p /root/.config && chmod 700 /root/.config
openssl rand -base64 32 > /root/.config/silva-offsite.pass
chmod 600 /root/.config/silva-offsite.pass
cat > /root/.config/silva-offsite.env <<'EOF'
RESTIC_REPOSITORY=sftp:silva-offsite:silva-restic
RESTIC_PASSWORD_FILE=/root/.config/silva-offsite.pass
EOF
chmod 600 /root/.config/silva-offsite.env
set -a; . /root/.config/silva-offsite.env; set +a
restic init
cat /root/.config/silva-offsite.pass
```

Script and nightly timer (script also in the API repo:
`scripts/chupapi/silva-offsite.sh`):

```bash
cat > /usr/local/sbin/silva-offsite <<'EOF'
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
EOF
chmod 755 /usr/local/sbin/silva-offsite

cat > /etc/systemd/system/silva-offsite.service <<'EOF'
[Unit]
Description=Silva off-site backup (restic)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/silva-offsite
Nice=10
IOSchedulingClass=idle
EOF

cat > /etc/systemd/system/silva-offsite.timer <<'EOF'
[Unit]
Description=Silva off-site backup nightly

[Timer]
OnCalendar=*-*-* 04:30
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now silva-offsite.timer
```

First run now (the first upload takes a while):

```bash
systemctl start silva-offsite.service; journalctl -u silva-offsite -n 20 --no-pager
```

Check the snapshot is there:

```bash
set -a; . /root/.config/silva-offsite.env; set +a; restic snapshots
```

A failed or missed run shows up as an ntfy "Silva: offsite" alert (section
11) after 50 hours.

**Restore** (example: one folder of files, to a temporary place):

```bash
set -a; . /root/.config/silva-offsite.env; set +a
restic restore latest --target /tmp/silva-restore --include /datapool/silva/files/bills
```

A database dump restores the same way (`--include /datapool/silva/backups`),
then load it with `pg_restore … --clean --if-exists` as in 5a.

## 13. Mail: two Gmail mailboxes and Proton (hooyah + CT 119)

Silva downloads every mailbox once (newest mail first, then the backlog,
a few hundred messages per round, resuming after restarts), keeps the
raw mail under `/data/files/_mail`, sorts senders into categories, files
PDF/scan attachments like uploads and pushes a notification for new
important mail. It **only reads**: nothing is deleted, moved or marked
read on Gmail/Proton.

### 13a. Gmail (per account, in the browser)

1. Google account → Security → 2-Step Verification must be on.
2. Google account → Security → App passwords (or
   <https://myaccount.google.com/apppasswords>) → name it "Silva" →
   copy the 16-character password (spaces don't matter).

Gmail allows about 2.5 GB of IMAP download per day; a large mailbox
simply continues the next day.

### 13b. Proton Mail Bridge in its own container (hooyah)

Proton mail is only reachable through Proton Mail Bridge (needs a paid
plan). It runs in CT 120 `mailbridge` and is only reachable from CT 119
over Tailscale.

```bash
pct create 120 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst \
  --hostname mailbridge \
  --cores 2 --memory 2048 --swap 512 \
  --rootfs local-lvm:16 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 --features nesting=1,keyctl=1 \
  --ostype debian --onboot 1
pct set 120 -dev0 /dev/net/tun
pct start 120
pct enter 120
```

Inside CT 120 (Bridge needs a keyring: `pass` with a GPG key without a
passphrase, for a dedicated user):

```bash
apt update && apt install -y curl gnupg pass socat
# Current .deb link: https://proton.me/mail/bridge (Linux → .deb)
curl -fLo /tmp/bridge.deb "<link to protonmail-bridge_…_amd64.deb>"
apt install -y /tmp/bridge.deb
useradd -m -s /bin/bash bridge
su - bridge -c 'gpg --batch --passphrase "" --quick-gen-key "Bridge <bridge@localhost>" default default never'
su - bridge -c 'pass init "Bridge <bridge@localhost>"'
su - bridge -c 'protonmail-bridge --cli'
```

In the Bridge CLI: `login` (your Proton address, password, 2FA code),
wait for "Account … was added successfully", then `info` — note the
**IMAP username and password** (Bridge's own password, not your Proton
password), then `exit`.

Bridge as a service, plus socat to make its IMAP port (only on
127.0.0.1) reachable on the CT's Tailscale address:

```bash
cat > /etc/systemd/system/protonmail-bridge.service <<'UNIT'
[Unit]
Description=Proton Mail Bridge
After=network-online.target

[Service]
User=bridge
ExecStart=/usr/bin/protonmail-bridge --noninteractive
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --advertise-tags=tag:mailbridge --hostname=mailbridge
TSIP=$(tailscale ip -4)
cat > /etc/systemd/system/bridge-imap.service <<UNIT
[Unit]
Description=Bridge IMAP on the tailnet
After=protonmail-bridge.service tailscaled.service
Requires=protonmail-bridge.service

[Service]
ExecStart=/usr/bin/socat TCP-LISTEN:1143,bind=$TSIP,fork,reuseaddr TCP:127.0.0.1:1143
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now protonmail-bridge bridge-imap
```

Check (Bridge needs a minute to start):

```bash
systemctl is-active protonmail-bridge bridge-imap
ss -ltnp | grep 1143
tailscale ip -4
```

Tailscale policy: add `"tag:mailbridge": ["autogroup:admin"]` to
`tagOwners` and this grant:

```json
{ "src": ["tag:silva"], "dst": ["tag:mailbridge"], "ip": ["tcp:1143"] }
```

### 13c. Tell Silva (CT 119)

Add one line to `/opt/silva/api/.env` (one line, single quotes around
the JSON; `address` is what Silva shows):

```bash
MAIL_ACCOUNTS='[{"name": "gmail", "address": "you@gmail.com", "host": "imap.gmail.com", "username": "you@gmail.com", "password": "abcdabcdabcdabcd"}, {"name": "gmail2", "address": "other@gmail.com", "host": "imap.gmail.com", "username": "other@gmail.com", "password": "efghefghefghefgh"}, {"name": "proton", "address": "you@proton.me", "host": "mailbridge.taile3e54e.ts.net", "port": 1143, "security": "starttls", "verify_tls": false, "username": "you@proton.me", "password": "<Bridge IMAP password>"}]'
```

Then restart the API:

```bash
cd /opt/silva/api && docker compose -f docker-compose.prod.yml up -d api
```

Check the download is running (`stored` grows, `error` stays empty):

```bash
docker compose -f docker-compose.prod.yml logs --since 5m api | grep -i mail
```

In the app: Chat → ☰ → Mail → Mailboxes. Downloading years of mail takes
a while (hours to a day); sorting senders and indexing follow behind it.
