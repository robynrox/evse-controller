# Running EVSE Controller as a Container Service

This is the recommended installation path for a permanent installation. It
works on a dedicated Raspberry Pi, an old laptop, or an x86 NAS with Docker or
Podman Compose.

## Who this is for

You need to be comfortable with:

- a small headless Linux box or NAS;
- finding and reserving LAN addresses for the Wallbox and Shelly devices;
- installing the Shelly CT clamps safely, or having an electrician do it;
- following a few terminal commands.

You do **not** need Python, Poetry or a compiler on the host. This is not a
plug-and-play consumer appliance: the hardware installation and tariff
configuration still need care. If you can run Home Assistant on a Raspberry
Pi, you can run this.

## Supported hosts

| Host | Status | Notes |
|---|---|---|
| Raspberry Pi 5, 8 GB | Reference | Best Pi for DP planning; wired Ethernet, USB SSD, active cooling |
| Raspberry Pi 4, 4 GB+ | Supported, slower | Use the same install; check planner times and use `learning.mode: off` if DP cannot keep up |
| Old x86 laptop, 4 GB+ | Recommended | Usually the best value and performance; battery acts as a UPS |
| x86 NAS with Docker Compose | Best effort | Prebuilt image, bind-mounted appdata, careful port mapping |
| 32-bit ARM, Pi Zero, 2 GB NAS | Not recommended | Container and planner performance are too variable |

Use a **64-bit OS** on a Pi: Raspberry Pi OS Bookworm 64-bit or Ubuntu Server
24.04 arm64. Avoid an SD card for the data volume; use a USB SSD. Logs and
learned history will wear an SD card out.

### Raspberry Pi, SD cards and write wear

A Pi can run the controller, but a micro SD card is the weakest part of the
system. The controller is not unusually write-heavy for a server, but it does
write continuously, and cheap cards plus power loss are a worse combination
than raw endurance alone.

The main write sources are:

| Source | Approximate behaviour | Notes |
|---|---|---|
| Application log | Rotates at 10 MB per file; 30 files by default | `DEBUG` produces a lot; `INFO` is much lighter |
| Daily energy report | Rewrites the whole JSON roughly once a minute | Typically tens of MB/day; the largest avoidable write |
| Planner history | Two JSON runs per half-hour slot | Several MB/day; needed for backtests and the policy page |
| Battery telemetry | Periodic settled segments | Comparatively small |
| Load profile and state | Per slot or on shutdown | Small |
| InfluxDB | Continuous writes if enabled | Do not run InfluxDB on an SD-card Pi |

For a Pi deployment:

- use a **high-endurance A2 card** or, preferably, a USB SSD for the data
  volume and logs;
- set `logging.file_level: INFO` or `WARNING` in
  `data/config/config.yaml`; `DEBUG` is useful while diagnosing, not for
  long-term operation;
- disable InfluxDB unless it is running on another machine;
- mount the data filesystem with `noatime`;
- use `zram` rather than SD-card swap, and consider `log2ram` for system and
  container logs;
- use a good power supply and, ideally, a UPS; power interruption during a
  write is a more immediate risk than wearing out a decent card;
- copy backups off the Pi regularly.

The daily report and planner history are deliberately atomic/append-only
where practical, but no filesystem can make an unexpected power cut completely
free. A UPS or graceful shutdown is the best protection.

A future low-write profile should write the daily report less often (for
example on slot close or every 15 minutes) and allow planner history to be
compressed or pruned. That is not implemented yet; the current report interval
is about one minute.

The DP planner is CPU-bound. The default 0.1% SoC grid is comfortable on a
laptop or Pi 5; a Pi 4 or low-power NAS may take longer. Performance is a
manual choice through `learning.mode`:

- `off` — heuristic only, lowest CPU; use this if DP planning cannot keep up.
- `preview` — still runs DP and records plans, but the heuristic controls. Use
  it to evaluate the plans, not as a lower-CPU mode.
- `control_hist` / `control_comp` — DP controls the system; use on a laptop,
  Pi 5, or a Pi 4 that keeps up with the plan interval.

There is no automatic performance profile, and none is required for a manual
installation. The 0.1% SoC step is currently hard-coded; a lower-resolution
step (0.5% or 1%) would reduce planner CPU and memory, but would also make the
policy map and low-current decisions coarser. A 0.5% step is the likely
compromise if the planner is too slow on the target host. This needs a
benchmark on the actual Pi before changing the default.

## Prepare the host

On Ubuntu/Debian, install Docker and the Compose plugin. Package names vary by
release; if `docker-compose-v2` is unavailable, use Docker's official
repository.

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"    # log out and back in
```

On Fedora:

```bash
sudo dnf install -y docker docker-compose
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Or use Podman (`sudo dnf install -y podman podman-compose`). For rootless
Podman on a machine that must survive reboot, enable lingering and the user
restart service as described below.

On a Raspberry Pi, flash the 64-bit OS, boot from a USB SSD if possible, use
wired Ethernet, and run the same commands. On an old laptop, install Ubuntu
Server or Fedora Server and disable suspend/lid sleep.

## Quick start

From a downloaded checkout:

```bash
./install.sh
```

If the executable bit was lost (for example after a ZIP download), use
`bash install.sh`. Or use the management script directly:

```bash
./deploy/evse-container.sh install
```

The installer:

1. pulls the published multi-arch image, falling back to a local build if it
   is not available;
2. starts the service in the background with `restart: unless-stopped`;
3. waits for `/healthz` to report healthy;
4. prints the configuration URL and data location.

If no port is supplied and the default host port is already in use, the
installer chooses the first free primary and fallback ports, writes them to
`.env`, and prints the resulting URL. Open that URL and complete the web
wizard. A fresh install writes a default config with the simulator enabled, so
the UI is available before any hardware is configured.

The image is published as `ghcr.io/robynrox/evse-controller`. Anonymous pulls
work when the GHCR package is public; if it is still private, run
`docker login ghcr.io` (or `podman login ghcr.io`) first.

## Install options

Pass options to `install.sh` or `deploy/evse-container.sh install`:

```bash
./install.sh --host-network
./install.sh --data-dir /srv/evse-controller/data
./install.sh --port 5055 --fallback-port 5056
./install.sh --tag 1.1.0
./install.sh --build
```

| Option | Meaning |
|---|---|
| `--data-dir PATH` | Bind-mount this directory at `/c/data` instead of using the named volume |
| `--host-network` | Use host networking (recommended on a dedicated Pi or laptop) |
| `--port PORT` | Publish the web UI on `PORT` instead of the first free port (bridge only) |
| `--fallback-port PORT` | Publish the app's fallback port instead of the next free port |
| `--tag TAG` | Pull a specific image tag |
| `--timezone TZ` | Set the container time zone |
| `--build` | Build from the current source tree instead of pulling |

The installer writes the chosen values to `.env` in the project root. Compose
reads that file on every command. Edit it directly if you prefer, or delete it
to let the installer choose free host ports again. The automatic choice is
only made during `install`; `up` and `update` keep the existing mapping rather
than moving the UI to a different port.

The host ports do not have to match the ports inside the container: the app
still listens on 5000, or its 5001 fallback, and the published host ports are
mapped to those. On macOS, AirPlay Receiver often occupies 5000; the installer
will normally select 5001 and 5002 instead.

### Host networking or bridge?

- **Host networking** is best on a dedicated Pi or laptop. The app binds 5000
  (or 5001 if 5000 is already taken), and device discovery/mDNS behaves more
  like a normal process on the LAN.
- **Bridge networking** is the safe default on a NAS or a machine running other
  services. Published ports are mapped to the container.

Discovery can be unreliable in bridge mode because broadcast traffic does not
cross the Docker bridge. Outbound Modbus and HTTP to configured addresses still
work. The setup wizard and config page default their **Scan networks** field to
`192.168.1.0/24`, so a fresh container can unicast-scan a typical home LAN
without any configured addresses. Change that field for a different subnet;
configured device subnets are added automatically. Set
`EVSE_SCAN_NETWORKS="192.168.1.0/24"` in `.env` to change the default, or run
with `--host-network` on a Linux/Pi host for full mDNS discovery.

## Persistent data

The default is the named volume `evse-controller_data`, mounted at `/c/data`.
It holds everything the controller writes:

- `config/config.yaml` — configuration;
- `logs/` — rotated application logs;
- `state/` — schedules, sessions, OCPP state, planner history, learned models,
  Agile prices and other state;
- `reports/` — daily and generated reports.

Use a bind mount when you want the NAS or host backup tools to see the files:

```bash
./install.sh --data-dir /volume1/docker/evse-controller/data
```

The container currently runs as root, so bind-mounted files will normally be
owned by root. That is intentional for a dedicated appliance; use the backup
command or NAS snapshots rather than editing them as your desktop user.

Removing the named volume with `docker compose down -v` deletes all
configuration and history. Use `backup` instead.

## Ports and healthcheck

The app normally listens on **5000** and falls back to **5001** if 5000 is
already in use. The healthcheck probes both, so a fallback instance is not
reported as unhealthy.

`GET /healthz` is deliberately lightweight: it does not read the Wallbox,
Shelly devices or tariff. It returns:

- `200` while the web process is starting or the control loop is running;
- `503` when the control loop has made no progress for 120 seconds.

The Dockerfile and compose file probe it every 30 seconds after a 60-second
start period. A stalled control loop therefore becomes visible to
`docker compose ps` and can be restarted by the runtime. The normal
`CONTROL LOOP STALLED` stack dump is still written to the log for diagnosis.

The health response also includes a `build` object with the running commit,
ref, dirty state, build time and solver version. The same identity is logged
once at startup as `BUILD commit=...`. A bare-metal checkout resolves it from
Git; a container can provide `BUILD_INFO.json` or the matching
`EVSE_BUILD_COMMIT`, `EVSE_BUILD_REF`, `EVSE_BUILD_TIME` and
`EVSE_BUILD_DIRTY` environment variables at image-build time. No manual
version bump is required.

## Everyday commands

```bash
./deploy/evse-container.sh status    # container state and health
./deploy/evse-container.sh logs      # follow the logs
./deploy/evse-container.sh restart
./deploy/evse-container.sh down      # keep the data volume
./deploy/evse-container.sh up
./deploy/evse-container.sh build     # build from this checkout; updates then rebuild locally
```

Use `podman compose` (or `podman-compose`) in place of `docker compose` if that
is your runtime. The management script detects the available provider.

## Updating

```bash
./deploy/evse-container.sh update
```

`update` takes a backup first, pulls the configured image (or rebuilds it if
the install or `build` command selected local-build mode), recreates the
container and waits for health. If the new image does not become healthy, it
retags the previous image and starts that instead. The pre-update backup stays
in `backups/`.

After `./deploy/evse-container.sh build`, run
`./deploy/evse-container.sh update` (or `docker compose up -d --force-recreate`)
to recreate the container with the new image. `restart` only restarts the
existing container and keeps its current image.

To test code from a local checkout, switch to the branch and run
`./deploy/evse-container.sh build` once, followed by
`./deploy/evse-container.sh update`. `build` records local-build mode in
`.env`, so later `update` runs rebuild from source instead of pulling the
published image. Running `update` alone keeps the previous pull/build mode.

For a pinned release:

```bash
./install.sh --tag 1.1.0
```

## Backup and restore

Back up the whole data volume, including configuration and learned history:

```bash
./deploy/evse-container.sh backup
# or choose a file
./deploy/evse-container.sh backup /path/to/evse-backup.tar.gz
```

The default filename is `backups/evse-controller-YYYYMMDD-HHMMSS.tar.gz`. The
script runs `tar` inside a one-off container, so the archive uses exactly the
same volume and mount as the service. The service does not need to be running.
The current `logs/evse.log` is excluded because it is being written live;
rotated logs are included. A `tar` warning that another file changed during
the read is treated as non-fatal and the archive is kept.

Restore an archive:

```bash
./deploy/evse-container.sh restore /path/to/evse-backup.tar.gz
```

Restore stops the controller, validates the archive, replaces the contents of
`/c/data`, starts the service again and waits for health. Take a fresh backup
before restoring an old one if you may need the current configuration back.

To test an archive without touching the live controller, restore it into a
scratch directory instead:

```bash
mkdir -p /tmp/evse-restore-test
./deploy/evse-container.sh restore --target /tmp/evse-restore-test   /path/to/evse-backup.tar.gz
```

That extracts the archive into the target directory and leaves the running
controller, its volume and its configuration untouched. Inspect the target
afterwards; delete it when finished.

Put the backup command on a daily cron/systemd timer and copy the archive off
the host. A backup that only lives on the same failing device is not a backup.

## Warm standby (advanced)

A second host can be kept ready for a manual failover, for example if the main
machine is unavailable at 23:00. The safe pattern is:

1. Install the same version on the standby host.
2. Copy the latest backup there.
3. Keep the standby controller **stopped or network-isolated** while the
   primary is running.
4. If the primary fails, restore the latest backup on the standby and start it.

```bash
./deploy/evse-container.sh restore /path/to/evse-backup.tar.gz
```

Do not run two controllers against the same Wallbox at the same time. Both
would send Modbus commands and could fight over charge/discharge state. If you
automate failover, add a real fencing step (power off or network-isolate the
primary) before starting the standby; a healthcheck alone is not enough.

## NAS notes

A NAS is a bonus path, not the primary target. It works best when it is x86_64,
has 4 GB+ RAM and exposes Docker Compose.

```bash
git clone https://github.com/robynrox/evse-controller.git
cd evse-controller
./install.sh \
  --data-dir /volume1/docker/evse-controller/data \
  --port 5055 --fallback-port 5056
```

- **Synology/QNAP port conflicts:** many NAS web UIs already use 5000/5001.
  Map the controller somewhere else, as above, then use
  `http://nas-address:5055/config`.
- **macOS port 5000:** AirPlay Receiver commonly listens on 5000. Either disable
  AirPlay Receiver in System Settings or leave the port unspecified and let the
  installer choose a free pair; the chosen URL is printed at the end.
- **Prefer a bind mount:** NAS snapshot and backup tools can then see the data.
- **Expect slower planning:** a low-power NAS may be closer to a Pi 4 than a
  laptop. Let it run and check the logs before relying on frequent DP planning.
- **Discovery:** bridge networking often cannot scan the LAN. Enter the device
  addresses manually, or use host networking if the NAS supports it.
- **Do not expose the UI through the internet.** There is no authentication
  yet. Use LAN-only access, a VPN, or a reverse proxy with authentication.

## Podman notes

The same Compose file works with Podman:

```bash
podman compose pull
podman compose up -d
```

or use the script, which also supports `podman-compose`. The script prefers
`podman-compose` when both providers are installed: `podman compose` goes
through the Podman API socket, which is often not enabled on a fresh rootless
install, while `podman-compose` drives the Podman CLI directly. Rootless Podman
with ports below 1024 would need extra configuration, but this service uses
5000 and 5001. If a rootless bind mount has unexpected ownership, add `:Z` to
that mount or let the named volume handle SELinux labels.

The script prefers Docker when its daemon is running. To force Podman even if
Docker is installed, use:

```bash
EVSE_CONTAINER_ENGINE=podman ./install.sh
```

`EVSE_CONTAINER_ENGINE=docker` forces Docker in the same way. A Docker CLI with
no running daemon is skipped automatically, so a stopped Docker Desktop does
not block a Podman install.

For a rootless deployment that must survive a reboot, enable lingering and the
user restart service:

```bash
loginctl enable-linger "$USER"
systemctl --user enable --now podman-restart.service
```

### Fedora, Silverblue/Bazzite and SELinux

Fedora-family hosts usually have Podman installed already, but the compose
provider and SELinux behaviour differ from Ubuntu:

- On mutable Fedora or Nobara, install the provider with `dnf` if needed:
  `sudo dnf install podman-compose`.
- On Silverblue/Bazzite or another immutable host, layer it with
  `rpm-ostree install podman-compose` and reboot. If you use the
  `podman compose` wrapper instead, it still needs an external compose
  provider; in addition, enable the API socket with
  `systemctl --user enable --now podman.socket`.
- SELinux is enforced. A host bind mount normally needs `:Z`, or use the
  named Podman volume instead. The named volume is the simplest option for an
  immutable host:
  `./install.sh` without `--data-dir`.
- If you publish a host port for remote `/healthz` checks, firewalld may need
  that port opened on the LAN. Do not expose the web UI to the internet; it
  has no authentication.
- The systemd user unit is the same as above. Point `ExecStart=` at the actual
  provider path from `command -v podman-compose` and keep the project
  `WorkingDirectory` on persistent storage.

You do not need to install the controller's Python dependencies on an
immutable host; they are inside the image. Only Podman, the compose provider
and the user unit live on the host.

## Time zone

The image defaults to `Europe/London`. Set it at install time:

```bash
./install.sh --timezone Europe/Paris
```

or edit `.env`:

```dotenv
TZ="Europe/Paris"
```

The scheduler, tariff slots and daily reports use the process time zone.

## InfluxDB

InfluxDB is optional and disabled by default. The dashboard, daily reports,
planner history and learned state work from the local `data` volume without
it. See the main README if you want to point the controller at an existing
InfluxDB OSS v2 instance; do not add it to a basic install unless you are
specifically doing long-term analytics.

### Running InfluxDB in a container

The simplest layout is a separate InfluxDB v2 container publishing port 8086
on the host. The controller reaches it through Podman's host gateway rather
than sharing a network with the controller container.

Generate a token and password first; keep them out of shell history if this is
a shared machine:

```bash
INFLUX_TOKEN="$(openssl rand -hex 32)"
INFLUX_PASSWORD="$(openssl rand -hex 16)"
```

Create persistent volumes and initialise InfluxDB:

```bash
podman volume create influxdb2-data
podman volume create influxdb2-config

podman run -d --name influxdb   --restart unless-stopped   -p 8086:8086   -v influxdb2-data:/var/lib/influxdb2   -v influxdb2-config:/etc/influxdb2   -e DOCKER_INFLUXDB_INIT_MODE=setup   -e DOCKER_INFLUXDB_INIT_USERNAME=admin   -e DOCKER_INFLUXDB_INIT_PASSWORD="$INFLUX_PASSWORD"   -e DOCKER_INFLUXDB_INIT_ORG=evse   -e DOCKER_INFLUXDB_INIT_BUCKET=powerlog   -e DOCKER_INFLUXDB_INIT_ADMIN_TOKEN="$INFLUX_TOKEN"   -e DOCKER_INFLUXDB_INIT_RETENTION=0   docker.io/library/influxdb:2.7
```

The init variables are used only when the data volume is empty. They create
the organisation, bucket and admin token automatically. Check it:

```bash
curl -fsS http://localhost:8086/health
```

Then point the controller at it. In the web UI or
`data/config/config.yaml`:

```yaml
influxdb:
  enabled: true
  url: "http://host.containers.internal:8086"
  token: "the-token-generated-above"
  org: "evse"
  bucket: "powerlog"
```

`host.containers.internal` is Podman's route to the host. With Docker use
`host.docker.internal`; on a Linux Docker installation you may need the host
gateway or host networking instead. The controller currently captures the
InfluxDB settings at startup, so restart it after changing the URL, token,
organisation or bucket.

If you prefer container-to-container networking, attach InfluxDB to the
controller's Podman network and use `http://influxdb:8086` instead. That is
tighter, but the network is recreated with the controller compose project, so
the InfluxDB container may need reconnecting after a compose update.

InfluxDB data is not included in `./deploy/evse-container.sh backup`; that
command backs up only the controller data. Export the InfluxDB volumes or use
`influx backup` separately.

The standalone container starts with `--restart unless-stopped`. If the
controller is managed by a dedicated `evse-controller.service`, give InfluxDB
its own user unit (for example with `podman generate systemd --new --name
influxdb`) or add it to the same compose project; the controller unit does not
manage this separate container.

Do not publish port 8086 beyond the LAN. Keep the token private and back up
the InfluxDB data separately from the controller data.

## Headless low-power host checklist

Before moving production off a laptop, validate the deployment on the target
host:

- [ ] `./install.sh` completes and `/healthz` is 200.
- [ ] The container restart policy is `unless-stopped`; reboot the host and
      confirm the controller returns without manual intervention.
- [ ] Configure the real Wallbox and Shelly addresses; confirm
      `/api/ext_status` shows fresh measurements and a plausible charger state.
- [ ] Let it run through at least one cheap/peak boundary and one scheduler or
      EV readiness action.
- [ ] Confirm logs rotate under `data/logs/` and the disk does not fill.
- [ ] Measure `data/` growth and host disk writes over 24 hours before relying
      on an SD card.
- [ ] Confirm swap is not on the SD card; prefer zram or no swap.
- [ ] Check the DP plan time on the target host. If it cannot keep up, use
      `learning.mode: off` or a lower-resolution planner step in a future
      release.
- [ ] Take a backup, restore it into a scratch volume or host, and confirm the
      configuration and history are intact.
- [ ] Confirm the healthcheck turns `unhealthy` if the control loop is stopped
      (for example during a controlled test), and that the runtime restarts it.
- [ ] Verify the host resumes correctly after a power loss.
