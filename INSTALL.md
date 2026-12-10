# Running Silva on its own LXC

This moves the API from the laptop to **CT 119 `silva`** on `chupapi`:
an unprivileged Debian 13 container with Docker Compose (API +
PostgreSQL/pgvector), uploaded files on the ZFS dataset `datapool/silva`,
and Tailscale Serve publishing it as **https://silva.taile3e54e.ts.net**
(tailnet only, no port forwarding).

```
phone / laptop ──tailnet──► silva (CT 119)
                            ├─ tailscale serve :443 → 127.0.0.1:8000
                            ├─ docker: api  (uvicorn, e5 + whisper + Piper on CPU)
                            │          db   (pgvector/pg17, volume on the CT rootfs = NVMe)
                            ├─ /data/files   = /datapool/silva/files   (bind mount)
                            └─ /data/backups = /datapool/silva/backups (bind mount)
            ──► VM 116 llama-swap  http://100.108.35.113:8080/v1  (qwen4)
            ──► SearXNG, Nextcloud (CalDAV), ntfy.sh (push)
```

Commands marked **host** run on chupapi as root (no `sudo` — it isn't
installed there). Commands marked **CT** run inside the container
(`pct enter 119`, you are root there). Commands marked **laptop** run in
PowerShell on the Windows laptop.

Sizing: 4 cores and **6 GB RAM** + 2 GB swap. The e5 embedder (~2.5 GB),
whisper `small` (~1 GB) and two Piper voices (~0.3 GB) all stay loaded;
with 4 GB the container gets OOM-killed as soon as voice is used next to
an upload. 4 cores keep a spoken question at a few seconds.

---

## 1. Storage on datapool (host)

```bash
zfs create datapool/silva
zfs create datapool/silva/files
zfs create datapool/silva/backups
# Unprivileged CT: container uid N is host uid 100000+N.
# The API runs as uid 1000 in Docker → host 101000; backups are written as CT root → host 100000.
chown 101000:101000 /datapool/silva/files
chown 100000:100000 /datapool/silva/backups
```

Check:

```bash
zfs list -r datapool/silva
ls -ldn /datapool/silva/files /datapool/silva/backups
```

`ls -ldn` shows `101000 101000` for files and `100000 100000` for backups.

## 2. Create the container (host)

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
`local-zfs`, starts on boot):

```bash
pct create 119 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst \
  --hostname silva \
  --cores 4 --memory 6144 --swap 2048 \
  --rootfs local-zfs:32 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 \
  --features nesting=1,keyctl=1 \
  --ostype debian --onboot 1
```

Bind-mount the datasets:

```bash
pct set 119 -mp0 /datapool/silva/files,mp=/data/files -mp1 /datapool/silva/backups,mp=/data/backups
```

TUN device for Tailscale:

```bash
cat >> /etc/pve/lxc/119.conf <<'EOF'
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file
EOF
```

Start it:

```bash
pct start 119
```

Check:

```bash
pct status 119
pct config 119
pct exec 119 -- ls -ldn /data/files /data/backups /dev/net/tun
```

`status: running`; the config shows `features: keyctl=1,nesting=1`,
`mp0`, `mp1` and the two `lxc.` lines; inside, `/data/files` is owned by
`1000 1000` and `/dev/net/tun` exists.

## 3. Base system, Docker and Tailscale (CT)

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

The storage driver is `overlay2` (or `overlayfs`) — ZFS 2.2+ on Proxmox 9
supports it inside an LXC.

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

## 4. Code and settings (CT)

```bash
mkdir -p /opt/silva && cd /opt/silva
git clone https://github.com/dasilvadevelopment/silva-assist-api.git api
cd /opt/silva/api
```

(The repo is private: when git asks, use your GitHub username and a
fine-grained token with read access to this repository as the password.)

Create the production `.env`:

```bash
cp .env.example .env
chmod 600 .env
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" >> .env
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

**host** — give the files to the API's user:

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

### 5b. Migrations and start (CT)

```bash
cd /opt/silva/api
docker compose -f docker-compose.prod.yml run --rm api alembic upgrade head
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml logs -f api
```

The first start downloads the e5 embedding model (~2 GB) into the
`models` volume; wait for `Application startup complete` and `Embedding
model … ready` (Ctrl+C leaves the log). Whisper (~480 MB) and the Piper
voices (~60 MB each) download the first time you talk to Silva.

Check:

```bash
docker compose -f docker-compose.prod.yml run --rm api alembic current
docker compose -f docker-compose.prod.yml ps
curl -fsS http://127.0.0.1:8000/health; echo
```

`alembic current` shows `0009 (head)`; both services are `healthy`;
health answers `{"status":"healthy",…}`.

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

**Proxmox backup job (host/UI).** Datacenter → Backup → your job to
storage `backups` → Selection: make sure **119 (silva)** is included (a
job in "All" mode includes it automatically). This covers the CT rootfs —
including the Docker volumes with Postgres and the model cache. Bind mounts
(`/data/files`, `/data/backups`) are *not* part of vzdump; they live on the
`datapool` mirror and are covered by the snapshots below.

Check after the next run:

```bash
pvesm list backups | grep vzdump-lxc-119
```

**Nightly database dump (CT)** into `datapool/silva/backups`, keeping 14
days (`scripts/backup_db.sh`):

```bash
cat > /etc/systemd/system/silva-backup.service <<'EOF'
[Unit]
Description=Silva PostgreSQL dump
After=docker.service

[Service]
Type=oneshot
ExecStart=/opt/silva/api/scripts/backup_db.sh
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

**Daily snapshots of the files (host)**, keeping 14:

```bash
cat > /etc/cron.d/silva-snapshots <<'EOF'
15 3 * * * root zfs snapshot datapool/silva/files@daily-$(date +\%F) && zfs list -H -t snapshot -o name -s creation datapool/silva/files | grep '@daily-' | head -n -14 | xargs -r -n1 zfs destroy
EOF
```

Check (the day after):

```bash
zfs list -t snapshot -r datapool/silva/files
```

## 8. Updates (with rollback)

**host** — snapshot the CT rootfs (Postgres, models, code) and the files
first, plus a fresh dump:

```bash
pct exec 119 -- /opt/silva/api/scripts/backup_db.sh
ROOTFS=$(zfs list -H -o name | grep 'subvol-119-disk-0$')
SNAP=pre-update-$(date +%F-%H%M)
zfs snapshot "$ROOTFS@$SNAP"
zfs snapshot datapool/silva/files@$SNAP
echo "$ROOTFS@$SNAP"
```

**CT** — pull, rebuild, migrate, restart:

```bash
cd /opt/silva/api
git pull
docker compose -f docker-compose.prod.yml build
docker compose -f docker-compose.prod.yml run --rm api alembic upgrade head
docker compose -f docker-compose.prod.yml up -d
```

Check:

```bash
docker compose -f docker-compose.prod.yml ps
curl -fsS http://127.0.0.1:8000/health; echo
docker compose -f docker-compose.prod.yml logs --since 5m api | grep -iE 'error|exception' || echo "no errors"
```

**Rollback (host)** — when the update is bad (also after a migration
already ran: the snapshot holds the old database):

```bash
pct stop 119
zfs rollback -r "$ROOTFS@$SNAP"
zfs rollback -r datapool/silva/files@$SNAP
pct start 119
```

(`$ROOTFS` / `$SNAP` from the snapshot step; list them with
`zfs list -t snapshot | grep pre-update`.)

Check:

```bash
pct exec 119 -- curl -fsS http://127.0.0.1:8000/health; echo
```

Clean up old update snapshots once happy:

```bash
zfs list -t snapshot -o name | grep pre-update
zfs destroy "$ROOTFS@$SNAP"
zfs destroy datapool/silva/files@$SNAP
```

## 9. The app: release build for the server (laptop)

The repo builds two Android apps that install side by side
(`app.config.js`): **Silva** (release, talks to the server) and **Silva
Dev** (development build, loads JavaScript from the laptop — see the UI
README). Same Android Studio setup as for the dev build.

Build the release APK pointed at the server (PowerShell, in
`C:\github\silva\silva-assist-ui`):

```powershell
$env:APP_VARIANT = "release"
$env:EXPO_PUBLIC_API_URL = "https://silva.taile3e54e.ts.net"
npx expo prebuild --platform android --clean
cd android
.\gradlew assembleRelease
cd ..
```

Install on the Fold (USB debugging on, cable connected):

```powershell
adb install -r android\app\build\outputs\apk\release\app-release.apk
```

(Or copy `app-release.apk` to the phone and open it.) An update is the
same build + `adb install -r`; your login and settings stay.

The APK is signed with the Expo template's debug key — fine for your own
phone, and every rebuild uses the same key so updates install over it.

Back to development afterwards (regenerates `android/` as Silva Dev):

```powershell
Remove-Item Env:APP_VARIANT
Remove-Item Env:EXPO_PUBLIC_API_URL
npx expo prebuild --platform android --clean
npx expo run:android --device
```

On the phone, in **Silva**: log in → Settings → Notifications → Turn on →
Send test notification. Settings → Voice → Open assistant settings →
Digital assistant app → **Silva** (not Silva Dev), and set the side button
(Settings → Advanced features → Side button → Press and hold → Digital
assistant; if your One UI doesn't offer that, use Double press → Open app →
Silva, and the "Talk to Silva" shortcut / Quick Settings tile).

## 10. Final checklist

CT running, on boot, right features:

```bash
pct status 119
pct config 119 | grep -E 'onboot|features|mp0|mp1|memory|cores'
```

Tailscale up and serving:

```bash
pct exec 119 -- tailscale status --self
pct exec 119 -- tailscale serve status
```

Containers healthy, migrations at head:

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
answer cites the file. Files on disk:

```bash
pct exec 119 -- find /data/files -newer /opt/silva/api/.env -type f
```

Notification test (after turning notifications on in the app):

```bash
curl -fsS -X POST "https://silva.taile3e54e.ts.net/api/push/test?channel=Reminders" -H "Authorization: Bearer $TOKEN"; echo
```

→ `{"delivered": 1}` and a Silva notification on the phone.

Voice: hold the side button, ask "wat staat er vandaag op mijn agenda?" →
the answer is shown and read aloud.

Backups:

```bash
pct exec 119 -- ls -lh /data/backups/
pvesm list backups | grep vzdump-lxc-119
```
