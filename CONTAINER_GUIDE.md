# Running EVSE Controller as a Container Service

Container deployment gives you a consistent environment, automatic restart
after a failure or reboot, and a persistent data volume. Docker and Podman are
both supported through their Compose providers.

## Quick start

From the repository root:

```bash
./deploy/evse-container.sh install
```

That command:

1. builds the image;
2. starts the service in the background with `restart: unless-stopped`;
3. waits for `/healthz` to report healthy;
4. prints the configuration URL.

Open <http://localhost:5000/config> and configure the Wallbox, Shelly devices
and tariff. On a fresh install the controller writes a default config with the
simulator enabled, so the web interface is available before any hardware is
configured.

The script detects `docker compose`, `docker-compose`, `podman compose` or
`podman-compose` automatically. If none is installed, install Docker or Podman
with Compose support first.

### Manual equivalent

```bash
docker compose build
docker compose up -d
docker compose ps
```

Use `podman compose` (or `podman-compose`) in place of `docker compose` if that
is your runtime.

## Everyday commands

```bash
./deploy/evse-container.sh status    # container state and health
./deploy/evse-container.sh logs      # follow the logs
./deploy/evse-container.sh restart
./deploy/evse-container.sh down      # keep the data volume
./deploy/evse-container.sh up
```

## Persistent data

The `data` named volume is mounted at `/c/data` and holds everything the
controller writes:

- `config/config.yaml` — configuration;
- `logs/` — rotated application logs;
- `state/` — schedules, sessions, OCPP state, planner history, learned models,
  Agile prices and other state;
- `reports/` — daily and generated reports.

The volume survives `down`, image rebuilds and upgrades. Removing it with
`docker compose down -v` (or `docker volume rm evse-controller_data`) deletes
all configuration and history, so use the backup command instead.

## Healthcheck

`GET /healthz` is a lightweight liveness endpoint. It does not read the
Wallbox, Shelly devices or tariff, so a slow hardware poll cannot mark the
service unhealthy. It returns:

- `200` while the web process is starting or the control loop is running;
- `503` when the control loop has made no progress for 120 seconds.

The Dockerfile and `compose.yaml` both probe this endpoint every 30 seconds
after a 60-second start period. A stalled control loop therefore becomes
visible to `docker compose ps` and can be restarted by the runtime. The normal
`CONTROL LOOP STALLED` stack dump is still written to the log for diagnosis.

## Backup and restore

Back up the whole data volume, including configuration and learned history:

```bash
./deploy/evse-container.sh backup
# or choose a file
./deploy/evse-container.sh backup /path/to/evse-backup.tar.gz
```

The default filename is `backups/evse-controller-YYYYMMDD-HHMMSS.tar.gz`.
The script runs `tar` inside a one-off container, so the archive uses exactly
the same volume and mount as the service. The service does not need to be
running.

Restore an archive:

```bash
./deploy/evse-container.sh restore /path/to/evse-backup.tar.gz
```

Restore stops the controller, unpacks into `/c/data`, starts it again and waits
for health. Take a fresh backup before restoring an old one if you may need the
current configuration back.

Manual equivalents:

```bash
# backup
docker compose run --rm --no-deps -T --entrypoint sh controller \
  -c 'tar czf - -C /c/data .' > evse-backup.tar.gz

# restore (stop the service first)
docker compose stop controller
docker compose run --rm --no-deps -T --entrypoint sh controller \
  -c 'tar xzf - -C /c/data' < evse-backup.tar.gz
docker compose up -d controller
```

## Upgrading

```bash
git pull
./deploy/evse-container.sh install
```

The rebuild replaces the image but keeps the `data` volume. If a release
changes configuration keys, the controller migrates old values when it loads
the file. Back up first if you want a rollback point.

## Podman notes

The same Compose file works with Podman:

```bash
podman compose build
podman compose up -d
```

or use the script, which also supports `podman-compose`. Rootless Podman with
ports below 1024 would need extra configuration, but this service uses 5000 and
5001. If a rootless volume has unexpected ownership, check that the user running
Podman owns the volume and the process can write to `/c/data`.

## Time zone

The image defaults to `Europe/London` (set in the Dockerfile). Override it in
`compose.yaml` without rebuilding:

```yaml
environment:
  - EVSE_DATA_DIR=/c/data
  - TZ=Europe/Paris
```

The scheduler, tariff slots and daily reports use the process time zone.

## Headless low-power host checklist

Before moving production off a laptop, validate the deployment on the target
host:

- [ ] `./deploy/evse-container.sh install` completes and `/healthz` is 200.
- [ ] The container restart policy is `unless-stopped`; reboot the host and
      confirm the controller returns without manual intervention.
- [ ] Configure the real Wallbox and Shelly addresses; confirm
      `/api/ext_status` shows fresh measurements and a plausible charger state.
- [ ] Let it run through at least one cheap/peak boundary and one scheduler or
      EV readiness action.
- [ ] Confirm logs rotate under `data/logs/` and the disk does not fill.
- [ ] Take a backup, restore it into a scratch volume or host, and confirm the
      configuration and history are intact.
- [ ] Confirm the healthcheck turns `unhealthy` if the control loop is stopped
      (for example during a controlled test), and that the runtime restarts it.
- [ ] Verify the host resumes correctly after a power loss.
