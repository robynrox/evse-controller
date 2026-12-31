# evse-controller

This is a system whose purpose is to control "smart" EVSEs such as the Wallbox Quasar. I have referred to
the source code of the [v2g-liberty](https://github.com/SeitaBV/v2g-liberty/) project to create it, but none of the code
is shared; this is intended to be simpler and more of a standalone project. Having said that, it is capable of being
integrated into other systems such as Home Assistant via the use of MQTT brokers.

I have completed some library routines declaring the interfaces used for controlling EVSEs and reading from power
monitors and I have implemented these for the following devices:

* [Wallbox Quasar](https://wallbox.com/en_ca/quasar-dc-charger) for EV charging and discharging (V2G)
* [Shelly EM](https://shellystore.co.uk/product/shelly-em/) for energy monitoring enabling solar energy capture (like S2V)
  and load following (like V2H). The grid and EVSE channels are configured under
  `shelly.grid` and `shelly.evse` and may be either channel of either device; the
  controller resolves them into a normalised grid-on-ch1, EVSE-on-ch2 view for
  both control and savings accounting. The EVSE feed is used for load following
  and for the stored-energy ledger.

There's also a complete project that uses those libraries to provide V2X
functions along with logging, scheduled events, and web or console control
and its installation and basic use are detailed below.

> **Tester preview:** if you are trying the shared smart-tariff controller,
> start with [TESTERS.md](TESTERS.md). It covers the supported presets,
> outgoing tariffs, Agile import, EV Readiness and what to report.

## Who this is for

This is aimed at a technical homeowner or homelab user, or an installer working
with one. You need a Wallbox Quasar, a Shelly EM with CT clamps, and a small
always-on Linux host. The recommended path is the container install in
[CONTAINER_GUIDE.md](CONTAINER_GUIDE.md); from a downloaded checkout:

```bash
./install.sh
```

That pulls a published multi-arch image (or builds locally if no image is
available), starts the service with a restart policy and healthcheck, and keeps
all data in a persistent volume or directory. A Raspberry Pi 5, Raspberry Pi 4
with 4 GB+, or an old x86 laptop is suitable. Use a 64-bit OS and, on a Pi, a
USB SSD rather than an SD card.

This is not a plug-and-play consumer appliance: the hardware installation and
tariff configuration still need care. The Poetry instructions later in this
file are for development or for hosts where containers are not available.

This code may look more Javaesque than Pythonesque - I have more expertise in Java but I've chosen Python so that I can
learn a little bit more.

This uses code from a library that can use a Web API to control the Wallbox Quasar, but that code is only used to
restart the wallbox in the case of modbus failure, a condition that used to happen to me once every few days but now
rarely happens as this system has been iterated upon. The library can be found here:

* https://github.com/cliviu74/wallbox

This has been tested and seems to work well.

InfluxDB OSS v2 logging is **optional** and disabled by default. The dashboard,
daily reports, planner history and learned state work from the local `data`
directory without it. If you want long-term analytics, configure an existing
InfluxDB v2 instance under `influxdb` in `config.yaml` or on the config page.
For a containerised InfluxDB setup, including automatic token creation and the
host gateway URL, see [CONTAINER_GUIDE.md](CONTAINER_GUIDE.md#influxdb).
This project uses the InfluxDB v2 client API, not v1. The official
documentation is here:

* https://docs.influxdata.com/influxdb/v2/
* https://docs.influxdata.com/influxdb/v2/install/?t=Linux

## Data Storage

All variable data (configuration, logs, and state) is stored in a `data` directory. The default location is within the project root, including:
- `data/config/` - Configuration files including `config.yaml`
- `data/logs/` - Log files
- `data/state/` - State files including schedule, supplier energy sessions and EV-availability windows, EVSE state, EV readiness targets and the recurring readiness schedule, and the Agile rate cache
- `data/state/battery_telemetry/` - Append-only daily JSONL files for passive SoC-step and power/current telemetry
- `data/state/weather_forecast_snapshots/` - Append-only daily JSONL archive of live Open-Meteo forecast snapshots with fetch times
- `data/reports/daily/` - One JSON half-hour energy report per day

You can override the data directory location by setting the `EVSE_DATA_DIR` environment variable:

```bash
# Linux/macOS (source checkout)
export EVSE_DATA_DIR=/path/to/custom/data
poetry run python -m evse_controller.app

# Windows (PowerShell)
$env:EVSE_DATA_DIR = "C:\path\to\custom\data"
poetry run python -m evse_controller.app
```

For a permanent installation, use the container path in
[CONTAINER_GUIDE.md](CONTAINER_GUIDE.md). On a host with Docker or Podman
Compose, `./install.sh` starts the prebuilt image (or builds locally if it is
not available) with a persistent data volume and healthcheck. `EVSE_DATA_DIR`
still applies when running directly from a checkout.

## Detailed Setup Instructions

### Prerequisites

For the recommended container install:

- a 64-bit Linux host: Raspberry Pi 5, Pi 4 with 4 GB+, or an old x86
  laptop. An x86 NAS with Docker Compose is best-effort;
- Docker Engine with Compose, or Podman with a Compose provider;
- a Wallbox Quasar and a Shelly EM;
- a static IP or DHCP reservation for the host and both devices.

Python 3.12 and Poetry are only needed for the development/source path.

### Installation Steps

1. **Get the project**
   ```bash
   git clone https://github.com/robynrox/evse-controller.git
   cd evse-controller
   ```

   You can also download and unpack the ZIP from GitHub. The container install
   does not use the host's Python installation. If the executable bit was lost,
   use `bash install.sh` instead of `./install.sh`.

2. **Install (recommended: containers)**
   ```bash
   ./install.sh
   ```

   This pulls the published multi-arch image, or builds locally if no image is
   available, starts the service with a restart policy and healthcheck, and
   keeps the data in a persistent volume. If the default host port is already
   in use, the installer chooses a free primary/fallback pair and prints the
   URL. Useful options:

   ```bash
   # Dedicated Pi/laptop: host networking, data on an SSD
   ./install.sh --host-network --data-dir /srv/evse-controller/data

   # Shared NAS: avoid its web UI ports and keep data on a shared folder
   ./install.sh --data-dir /volume1/docker/evse-controller/data \
       --port 5055 --fallback-port 5056
   ```

   See [CONTAINER_GUIDE.md](CONTAINER_GUIDE.md) for backups, updates,
   host networking, NAS caveats and the headless checklist. To force Podman
   when Docker is also installed, prefix the command with
   `EVSE_CONTAINER_ENGINE=podman`.

   **Alternative: development or no-container host**

   ```bash
   # Install Poetry if you haven't already
   curl -sSL https://install.python-poetry.org | python3 -

   # From the project directory
   poetry install
   ```

   Use this for development or when containers are not available. It requires
   Python 3.12 and leaves you responsible for service supervision.

   **Alternative: VS Code Dev Container**

   Install Docker and the VS Code Dev Containers extension, open the project,
   and choose "Reopen in Container". This is a development environment, not the
   recommended production deployment.

3. **Configuration**

  The config page includes a **Find devices on your network** card, which is
  the easiest way to locate the Wallbox and Shelly devices. A standalone
  scanner is also available for older setups; see
  `src/evse_discovery/README.md` if you need it.

  If `data/config/config.yaml` does not exist, the controller creates one
  with safe defaults (simulator enabled) on first start. There are two ways
  to configure the application:

  A. Web Interface (recommended):
  Start the controller, then open the URL printed by the installer (normally
  http://localhost:5000/config, or a free port if 5000 was already in use).
  The setup wizard covers device discovery, tariff and SoC floors, the first
  vehicle's battery capacity, and the main control options. In a default container install the
  config file lives in the named data volume; use the web interface, or install
  with `--data-dir /path/to/data` if you want to edit it on the host.

  B. Manual Configuration (advanced):
  - Edit or create `data/config/config.yaml` directly
  - Configuration structure:
    ```yaml
    wallbox:
      url: "WB012345.ultrahub"         # Hostname or IP address
      username: "myemail@address.com"  # Optional, for auto-restart
      password: "yourpassword"         # Optional, for auto-restart
      serial: 12345                    # Optional, for auto-restart
      max_charge_current: 32           # Maximum charging current, integer between 3-32 (amperes)
      max_discharge_current: 32        # Maximum discharging current, integer between 3-32 (amperes)
      start_stop_hysteresis_enabled: true # Enable the 0 A start/stop deadband
      start_stop_hysteresis_a: 0.2     # Start-threshold deadband in amps (advanced)
      limit_override: false            # Allow configured currents to exceed the detected device limits
      nominal_voltage: 240             # Nominal grid voltage for planning (200-260V)
    ev:
      miles_per_kwh: 3.5               # Used to estimate EV Away energy
      away_margin_percent: 10          # Climate/unknown margin for EV Away
    shelly:
      primary_url: "shellyem-123456ABCDEF.ultrahub"  # Shelly 1 (internal key: primary)
      secondary_url: null              # Shelly 2 (internal key: secondary)
      channels:
        primary:                       # Shelly 1 channels
          channel1:
            name: "Shelly 1 Channel 1" # Custom name for the channel
            abbreviation: "S1C1"       # Short name for display
            in_use: true               # Whether this channel is active
            power_scale: 1.0           # Calibration multiplier (advanced; default 1.0)
          channel2:
            name: "Shelly 1 Channel 2"
            abbreviation: "S1C2"
            in_use: true
            power_scale: 1.0
        secondary:                     # Shelly 2 channels, if configured
          channel1:
            name: "Shelly 2 Channel 1"
            abbreviation: "S2C1"
            in_use: true
            power_scale: 1.0
          channel2:
            name: "Shelly 2 Channel 2"
            abbreviation: "S2C2"
            in_use: true
            power_scale: 1.0
      grid:
        device: "primary"              # primary = Shelly 1, secondary = Shelly 2
        channel: 1                     # 1 or 2
      evse:
        device: ""                     # primary/secondary, empty if not used
        channel: null                  # 1 or 2, null if not used
      solar:
        available: true                # Solar generation at this property
        device: "secondary"            # Shelly monitoring it, or "" for none
        channel: 2                     # 1 or 2
      heatpump:
        available: true                # Heat pump at this property
        device: "secondary"            # Shelly monitoring it, or "" for none
        channel: 1                     # 1 or 2
    influxdb:
      enabled: false                   # Whether to enable InfluxDB logging
      url: "http://localhost:8086"     # InfluxDB server URL
      token: ""                        # Authentication token
      org: ""                          # Organization name
      bucket: "powerlog"               # Bucket name for storing data
    logging:
      file_level: "DEBUG"
      console_level: "WARNING"
      directory: "log"
      file_prefix: "evse"
      max_bytes: 10485760              # 10MB
      backup_count: 30
    charging:
      min_discharge_percent: 25        # Absolute discharge floor (all discharge/export)
      max_charge_percent: 97           # Absolute charge cap (all charging)
      solar_period_max_charge: 80      # Cosy only: afternoon solar charge cap
      startup_mode: "SMART"            # SMART or FREERUN
    tariffs:
      preset: "iog_agile"              # selects the tariff controller and prices
      ioctgo:
        buffer_floor_soc: 30           # Routine lower envelope
        buffer_ceiling_soc: 92         # Routine upper envelope
        bulk_floor_soc: 35             # Planned bulk/priority export lower envelope
        bulk_ceiling_soc: 87           # Planned bulk/priority charge upper envelope
    ocpp:
      auto_enabled: false              # Periodic supplier handoff (IOG only)
      frequency_days: 7                # 1 = daily; capped at 30
      duration_slots: 2                # one hour
      window_start: "23:30"
      window_end: "05:30"
      idle_enabled: false              # Hand over planned idle runs
      auto_randomise: false            # Randomised automatic switch times
    learning:
      mode: "preview"                  # off | preview | control_hist | control_comp
      hybrid_discharge: "off"          # off | aggressive
    planner:
      soft_soc:                        # DP-only soft comfort band
        enabled: false
        floor_percent: 50
        ceiling_percent: 80
        low_penalty_p_per_percent_per_slot: 0.1
        high_penalty_p_per_percent_per_slot: 0.1
        max_penalty_p_per_slot: 3.0
    mqtt:
      client_id: wbquasar
      url: ''
      port: 1883
      tls_enabled: false
      username: ''
      password: ''
    weather:                            # Optional; no defaults
      latitude: 51.500000               # WGS84
      longitude: -3.200000              # WGS84
      panel_azimuth: 180                # compass bearing (0=N, 90=E, 180=S, 270=W)
      panel_tilt: 35                    # degrees from horizontal
      array_kwp: 4.7                    # DC array size for the component forecast
      inverter_limit_kw: 3.6            # AC clipping cap; blank if not clipped
      forecast_model: best_match        # Open-Meteo model id, or comma-separated ids to average
      solar_shading_model: scalar       # scalar or direct_diffuse
    live_model:                         # Optional daily live-model fit
      auto_enabled: true
      fit_hour: 3                       # earliest local hour
      min_days: 14                      # do not fit until this many measured days
      history_days: 400                 # refresh/fit window
    local_weather:                      # Optional on-site observations
      enabled: false
      ingest_token: ""                  # required for non-loopback HTTP ingest
      timezone: "Europe/London"
    ```

  Note: The old `configuration.py`/`secret.py` method has been removed. You should remove any existing `configuration.py` and `secret.py` files.

4. **Start the Application**

   If you used the container install above, it is already running. Access the
   web interface at the URL printed by the installer (normally
   http://localhost:5000, or a free port if 5000 was already in use).

   Otherwise use the source/Poetry path below.

   Source/Poetry install:
   ```bash
   poetry run python -m evse_controller.app
   ```
   Access the web interface at http://localhost:5000.

   For a headless source install without the web interface or REST APIs:
   ```bash
   poetry run python -m evse_controller.smart_evse_controller
   ```

### First-time setup: find and test your devices

The configuration page starts with a **Find devices on your network** card.
It scans the local network for a Wallbox Quasar (Modbus port 502) and Shelly EM
devices (HTTP `/status`) and lists anything it finds. The scan runs in the
background and can take up to a minute. Shelly results show each meter
channel's power separately, rounded to the nearest watt, plus an integer
total. Use the **Use as Wallbox / Shelly 1 / Shelly 2** buttons to fill the
address fields.

Every address field also has a **Test** button:

- the Wallbox test opens a short Modbus connection and reads a status register;
- the Shelly test fetches `/status` and reports the number of meters and the
  total power if the device is a Shelly EM.

The scan uses the local interfaces, the **Scan networks** field (pre-filled
with `192.168.1.0/24` for a typical home LAN) and the network of any Wallbox or
Shelly address already in the config. The default matters in a container,
where the only visible interface is often the Docker bridge: the controller
can still reach the home LAN, but it has no reason to scan that subnet unless
it is seeded. Change the field for a different subnet; space/comma-separated
networks are accepted. The default can also be overridden by setting
`EVSE_SCAN_NETWORKS` (for example in `.env` for Compose) to one or more
networks. A fresh config therefore finds LAN devices without needing any
previously entered addresses.

Use the test before saving. A discovered address can still be the wrong device,
and a valid Shelly that is not an EM will be reported as reachable but without
the `emeters` this build expects. A busy Wallbox may need a second scan. The
scan and tests are local-network tools; they are not exposed as a remote
service.

### DHCP resilience: IP plus hostname

Each device address has an optional **fallback hostname** beside the IP. The
controller prefers the last working IP and does not perform DNS lookups while
it is healthy. After repeated failures it resolves the hostname, verifies that
the candidate belongs to the expected device (Wallbox `WBxxxxxx` serial or
Shelly MAC), then updates the stored IP. The configuration page shows the
hostname, optional identity and a **Prefer the IP while healthy** control.
Static-IP installs can leave the hostname blank and keep the original IP-only
behaviour. Discovery fills the hostname and identity when reverse DNS provides
a usable name.

When the dashboard can see that a blocking hardware item is still missing, it
shows a **Finish setting up your controller** checklist. It covers the Wallbox
address, the Shelly address and the grid/EVSE monitor assignments, with links
to the relevant configuration sections. It also offers review links for the
tariff and prices, the SoC floors and the control mode. The card disappears
once the blocking hardware items are ready and the review values are valid.

The configuration page itself carries a live **Setup checklist** in a sticky
right-hand column (below the form on narrow screens). Each item is red until
the relevant fields are valid and turns green with new wording when they are.
Connection-test success or failure is reflected in the Wallbox and monitor
items, and the summary line reports how many items still need attention. This
is the working checklist; the dashboard card is the reminder.

The settings are grouped into categories in a sticky left-hand navigation
panel: Wallbox, Shelly & monitors, EV & charging, Battery & SoC, Tariff &
pricing, Learning & DP, OCPP handoff, Integrations, and Dashboard & logs.
Selecting a category shows only its settings on the right, and the selected
category is remembered across saves and reloads. The **Find a setting** box
filters settings across every category, shows matching counts on the
categories, opens matching advanced disclosures, and leaves the form values
intact while searching. Setup-checklist links to a section inside another
category switch to that category before scrolling.

### First-run setup wizard

The dashboard links to **Setup Wizard** (`/setup`), a single guided form for a
new installation. It has six steps:

1. **Hardware** — scan the LAN, test each address, and assign the Wallbox,
   Shelly 1/Shelly 2, grid monitor and EVSE monitor. Enter `simulator` instead
   of a Wallbox address for a dry run; the wizard stores that as a simulator
   flag rather than trying to open a connection to a host called "simulator".
   The EVSE monitor is required because load-following and the DP need to know
   the Wallbox AC power.
2. **Tariff and prices** — choose the supplier preset, region and optional
   Agile product, then review the six import/export starter prices.
   **Use preset default prices** fills those fields; the preset still supplies
   the time windows. Check the prices against your current statement.
3. **Battery and SoC limits** — absolute floor and cap plus the buffer and
   bulk bands, ordered `absolute floor ≤ buffer floor ≤ bulk floor <
   bulk ceiling ≤ buffer ceiling ≤ absolute cap`. Reasonable defaults are
   pre-filled and can be changed later.
4. **Vehicle** — the first vehicle's label (optional), **nominal battery
   capacity** (required), optional LeafSpy SOH percentage and optional notes.
   Effective dashboard capacity is derived by the same 80% prior or SOH
   relationship as the vehicle profile card. This step is asked only while the
   first vehicle is unconfigured: on a fresh install it writes the existing
   legacy profile in place without resetting the stored-energy ledger, and on
   later wizard runs it shows the configured profile read-only. Recalibration
   and guarded vehicle changes stay on the configuration page.
5. **Control** — Preview, `control_hist`, `control_comp` or Free run. Preview
   is the safe default: the heuristic keeps control while the DP records its
   plan for comparison.
6. **Review** — a read-only summary before saving.

The dashboard setup checklist also shows a **Vehicle profile** item until the
first vehicle is configured.

Each step validates before **Next**, and the server repeats the validation on
submit so a direct POST cannot bypass it. The wizard writes only the settings
it presents; it leaves credentials, current limits, channel names and readiness
schedules alone. Saving returns a completion page with links to the dashboard,
the configuration page and EV Readiness. The optional EV readiness target is
offered there but is not part of the wizard. A controller process that is
already running may need a restart to pick up the new hardware addresses and
learning mode.

### Wallbox simulator mode

Fresh installs and the setup wizard support an explicit **Use Wallbox
simulator** checkbox in the Wallbox section. When selected, the controller
uses the built-in simulated Wallbox (no live Wallbox connection, no Modbus or
OCPP commands) so you can watch learning, tariff decisions and load-following
behaviour before allowing real control. Wallbox address, fallback hostname,
identity, credentials, serial and the hardware-limit override are disabled
and retained while simulator mode is selected, so clearing the checkbox
restores the stored live settings. The config page also exposes the simulator's
initial battery level, battery capacity and simulation speed. The setup
checklist treats simulator mode as a configured Wallbox with the detail
`Simulator (testing)`. Typing `simulator` in an older address field remains
accepted for compatibility.

### Configuration Options

Detailed explanation of each configuration option:

#### Wallbox Section
- `url`: IP address or hostname of your Wallbox Quasar
- `username`: Your Wallbox account email (optional, for auto-restart feature)
- `password`: Your Wallbox account password (optional, for auto-restart feature)
- `serial`: Your Wallbox serial number (optional, for auto-restart feature)
- `max_charge_current`: Maximum charging current, integer between 3-32 (amperes). Set this to the unit's real limit; if the Wallbox is derated, use the derated value. It can only make the detected hardware limit stricter
- `max_discharge_current`: Maximum discharging current, integer between 3-32 (amperes). Set this to the unit's real limit; if the Wallbox is derated, use the derated value. It can only make the detected hardware limit stricter
- `start_stop_hysteresis_enabled`: Enable the load-following start/stop deadband (default `true`, advanced setting). Turn it off to start and stop exactly at the tariff activation thresholds.
- `start_stop_hysteresis_a`: Start-threshold deadband for the 0 A decision, in amps (default 0.2 A, about 48 W at 240 V, advanced setting). A stopped direction requires the tariff's activation threshold plus this band before starting; once running, it stops at the unmodified threshold. Because house power is positive for import and negative for export/surplus, the raised start boundary moves in opposite directions: more house import is needed to start discharging, and more solar surplus is needed to start charging. It only separates 0 A from non-zero operation and never damps changes between non-zero current levels.
- `limit_override`: Allow the configured currents and export power to exceed the limits detected from the charger (default `false`). Leave this off unless the charger's capability register is known to be wrong. The Wallbox still applies its own physical protection, so the override cannot make the hardware exceed its rating
- `nominal_voltage`: Nominal grid voltage used by the planner's load-to-current model and as the fallback when no live sample is available, 200-260V. Default 240V; set 220V or 230V where that is the served nominal. Live activation thresholds still use the measured voltage.

At startup the Wallbox driver reads register `0x200` (maximum available current in amps) and `0x202` (maximum available power in watts) once, caches them and logs the result. An electrician changes these with the hardware switch; they are not live limits and the controller does not poll them again. The device envelope is a 25% discharge floor, a 97% charge ceiling and valid reported SoC at or above 5%; a lower raw SoC reading is treated as invalid sensor data, not as an empty battery. Configured SoC floors and charge caps can only make these stricter.

#### EV Consumption Section
- `miles_per_kwh`: typical EV consumption (default 3.5). Used only to turn an
  EV Away distance into an energy estimate. If your car shows kWh/100 mi,
  divide 100 by that figure (30 kWh/100 mi = 3.3 mi/kWh).
- `away_margin_percent`: safety margin added to the EV Away estimate (default
  10%). It covers climate control, heated seats, wind, terrain and other
  effects that are not modelled separately. Raise it for winter trips.

#### Shelly Section
- `primary_url`: IP address or hostname of Shelly 1 (the internal key stays `primary` for history compatibility)
- `secondary_url`: IP address or hostname of Shelly 2 (optional; internal key `secondary`)
- `grid`, `evse`, `solar`, `heatpump`: each role has a `device` and `channel` assignment. The config page shows these as one dropdown: Shelly 1/2 · Channel 1/2.
- `solar.available` / `heatpump.available`: whether the property has solar generation or a heat pump. If a component is present but no monitoring channel is assigned, the component forecast treats it as zero rather than failing.
- `channels.<primary|secondary>.channel<N>.power_scale`: optional per-channel calibration multiplier (default 1.0), shown under **Advanced: Shelly channel power calibration** on the Shelly & monitors config page. It multiplies that channel's reported watts and accumulated energy to correct a wrong-size CT clamp: use 2.0 if the channel reads half the true power, or 0.5 if it reads double.

#### InfluxDB Section
- `enabled`: Whether to enable InfluxDB logging (true/false)
- `url`: URL of your InfluxDB instance (default: http://localhost:8086)
- `token`: Authentication token for InfluxDB
- `org`: Organization name for InfluxDB

#### Charging Section
- `min_discharge_percent`: Absolute discharge floor for all discharge and export (25 on the Wallbox). It can only raise the hardware floor. Migrates from the old `tariffs.ioctgo.hard_floor_soc`; the legacy key is dropped on the next config save
- `max_charge_percent`: Absolute charge cap for all charging, including readiness targets and free-energy sessions (default 97 on the Wallbox). It can only lower the hardware ceiling. Routine charging normally stops earlier at the buffer or bulk ceiling
- `solar_period_max_charge`: Cosy-only afternoon solar charge cap (default 80)

#### Planner Section
- `soft_soc.enabled`: Use a soft goldilocks SoC band in DP control (default false)
- `soft_soc.floor_percent` / `ceiling_percent`: The no-penalty band (defaults 50–80)
- `soft_soc.low_penalty_p_per_percent_per_slot` / `high_penalty_p_per_percent_per_slot`: Linear cost for moving below/above the band per slot (default 0.1p)
- `soft_soc.max_penalty_p_per_slot`: Cap on the per-slot comfort cost (default 3p)

The band is a preference, not a constraint. Forced supplier sessions are exempt, and the high-side penalty is zero while an EV readiness target is active until it is completed or released. There is no configurable exponent and no stateful urgency.
- `startup_mode`: Whether to start in `SMART` or `FREERUN`. The smart tariff itself is selected by `tariffs.preset`.

#### Weather Section
The optional `weather` section is used for reports, the live component forecast and forecast research. It has no defaults: the four location and panel values must be supplied before the controller will fetch weather, and leaving the section out disables it entirely.
- `latitude`: Location latitude in decimal degrees (WGS84)
- `longitude`: Location longitude in decimal degrees (WGS84)
- `panel_azimuth`: Panel azimuth as a compass bearing: 0° north, 90° east, 180° south, 270° west
- `panel_tilt`: Panel tilt in degrees from horizontal (0° horizontal, 90° vertical)
- `array_kwp`: DC array size in kWp, used by the component solar forecast
- `inverter_limit_kw`: Optional AC clipping cap in kW; leave blank if the array is never clipped
- `forecast_model`: Optional Open-Meteo model id used for live and historical forecast weather (default `best_match`). A comma-separated list averages the named models' hourly values, for example `ecmwf_aifs025_single,ecmwf_ifs025,icon_seamless`. All models in a list must support the requested hourly variables. Non-default historical-forecast caches are kept in a model-named subdirectory.
- `solar_shading_model`: Optional solar shading model, `scalar` (default) or `direct_diffuse`. `direct_diffuse` decomposes tilted irradiance from DNI/GHI/DHI and panel geometry and learns separate direct and diffuse sun-position shading factors. It falls back to the scalar model wherever component weather or panel geometry is unavailable. The fitted model keeps the legacy scalar fields, so disabling `direct_diffuse` takes effect immediately; enabling it takes effect after the next daily fit produces the component fields.

#### Live model section
The optional `live_model` section controls the daily automatic fit:
- `auto_enabled`: Start one fit per day after the configured hour (default `true`)
- `fit_hour`: Earliest local hour, 0–23 (default `3`)
- `min_days`: Minimum distinct measured days before fitting (default `14`)
- `history_days`: How much measured history to refresh and fit on (default `400`)

The fit needs `array_kwp` and the weather location/panel values. If there are
not enough measured days, or the fit fails, the previous live model is kept
and the job retries the next day.

The optional **Use the heat-pump histogram predictor when available** switch
(`live_model.heatpump_histogram_enabled`, default off) fits a sparse 25 W-bin
heat-pump distribution model alongside the scalar fallback. It also gates the
live component loader immediately, so unticking it falls back to the scalar
predictor without waiting for the next daily fit. It requires a
configured heat-pump schedule and enough local history; when fitted and
enabled it replaces the scalar heat-pump point forecast in the component and
DP input. The component combines the heat histogram with non-heat
(baseload/solar) residual quantiles by default so heat-pump variance is not
double-counted. A histogram fit failure is recorded in the job summary and
leaves the scalar model and any previous live model usable.

When configured, the controller fetches and caches the Open-Meteo series
automatically in the background. It checks about every ten minutes, refreshes
a snapshot older than three hours, and retries a failed fetch after fifteen
minutes. Opening the load-profile report triggers the first fetch if the cache
is still empty. Weather is never a control dependency.

To check the configured geometry against the live API manually, run:

```bash
poetry run python -m evse_controller.weather
poetry run python -m evse_controller.weather --cached
poetry run python -m evse_controller.weather --day 2026-11-07
```

The command falls back to the cached snapshot when the fetch fails.

For retrospective solar and heat-pump work, use the archive fetcher instead of
repeatedly querying Open-Meteo:

```bash
# Fetch a year ending yesterday and write a tidy CSV
python -m evse_controller.tools.fetch_weather_history \
    --days 365 --output data/analysis/weather_history.csv.gz

# Fetch or extend a specific range; cached days are skipped
python -m evse_controller.tools.fetch_weather_history \
    --start 2025-11-13 --end 2026-11-12

# Force a refresh of the range
python -m evse_controller.tools.fetch_weather_history \
    --start 2026-01-01 --end 2026-11-12 --force
```

Each day is cached as `data/state/weather_history/YYYY-MM-DD.json`, so
rerunning a range only fetches the missing days. The output is tidy
`timestamp,series,value` CSV with `temperature_c`, `ghi_wm2`, `dni_wm2`,
`dhi_wm2`, `tilted_irradiance_wm2`, `cloud_cover_pct`, the cloud-layer
breakdown (`cloud_cover_low_pct`, `cloud_cover_mid_pct`,
`cloud_cover_high_pct`), `terrestrial_radiation_wm2`, `sunshine_duration_s`
and `wind_speed_10m_kmh`, matching the shape of the InfluxDB range exporter. The archive fetch uses the same configured
latitude, longitude, panel azimuth and tilt as the live weather client.

For a realistic forecast-skill test, fetch the archived forecast runs instead:

```bash
python -m evse_controller.tools.fetch_weather_history \
    --source historical-forecast \
    --start 2025-11-13 --end 2026-11-12 \
    --output data/analysis/weather_forecast_history.csv.gz
```

This uses Open-Meteo's Historical Forecast API, which stitches the first hours
of successive forecast runs into a continuous series. It is the right archive
for testing forecast-driven models, but it is not a fixed lead-time forecast;
use the Previous Runs comparison tool below for day-ahead/day-2 skill.
By default it uses `weather.forecast_model` from config; pass `--model` (or
`--forecast-model`) to override it. Its per-day cache lives under
`data/state/weather_forecast_history/`, or a model-named subdirectory when a
non-`best_match` model or multi-model average is selected.

The fetch tool also accepts `--latitude`, `--longitude`, `--panel-azimuth`
and `--panel-tilt` when running against a copied dataset without the
production weather configuration.

To compare fixed-lead forecast models and multi-model blends:

```bash
python -m evse_controller.tools.compare_solar_forecast_models \
    --candidate best_match \
    --candidate ecmwf_aifs025_single \
    --candidate ecmwf_aifs025_single+ecmwf_ifs025+icon_seamless \
    --output-dir data/analysis/solar_forecast_model_comparison
```

It fetches Open-Meteo Previous Runs hourly forecasts for each model, caches
one JSON file per model under `data/state/weather_previous_runs/`, and
evaluates each candidate or `+` blend against `weather_history.csv.gz` and
the InfluxDB solar series (`influx_analysis.csv.gz`). Calibration is
leave-one-month-out and uses the selected `weather.solar_shading_model`
(`scalar` or `direct_diffuse`). It writes `summary.json` and
`evaluation.csv`; use `--leads 1,2`, `--start`/`--end`, `--refresh` and the
usual geometry/array flags as needed. The default candidates cover
`best_match`, the key ECMWF/ICON models and their three-model blend.

#### Heat-pump service schedule
The optional `heatpump_schedule` config section (shown as its own heading on
the config page) declares recurring local-time windows used by the
heat-pump histogram forecast to separate hot-water loads from space heating:

- `dhw_windows`: one `HH:MM-HH:MM` window per line, daily by default
- `legionella_windows`: optional weekly windows such as `Fri 00:00-00:30`

A line may begin with an effective date (`2026-12-27: 23:30-00:10`) so a
schedule change does not relabel historical days; later dated entries replace
earlier ones from that date. Daily windows may cross midnight. Weekly windows
use their start weekday and may also cross midnight. Legionella takes
precedence over daily DHW where the windows overlap, and space heating is the
remaining time.

#### Local weather observations
Local sensors are optional and are used only for forecast evaluation and model
fitting, never as a control input. Enable ingest in the config page, then POST
one observation or a list:

```bash
curl -X POST http://localhost:8080/api/local-weather \
  -H 'Content-Type: application/json' \
  -H 'X-Ingest-Token: secret' \
  -d '{"timestamp":"2026-11-15T08:00:00Z","temperature_c":9.2,"gti_wm2":120,"source":"home-assistant"}'
```

Or publish the same JSON to the MQTT topic:

```text
<MQTT_CLIENT_ID>/local_weather
```

Fields are `timestamp` (required), `temperature_c`, `gti_wm2`,
`cloud_cover_pct` and `source`; at least one measurement is required. Naive
timestamps use the configured observation timezone. Observations are stored
append-only as `data/state/local_weather/YYYY-MM-DD.jsonl`, deduplicated by
timestamp and source.

If an ingest token is configured, send `X-Ingest-Token` or
`Authorization: Bearer`. With no token, only loopback requests are accepted;
a reverse proxy should set a token rather than exposing the write route.

#### Forecast skill report (`/reports/forecast-skill`)
Shows one selected day with a shared time axis:

- weather forecast vs actual/local observations;
- the historic per-slot solar and heat-pump power distribution as a
  background heatmap;
- the weather-driven forecast (P50, plus P90 for the heat pump), the historic
  P50 and the actual power;
- an error decomposition that reruns the same model with observed weather:
  forecast vs actual is the total, forecast vs actual-weather model is the
  weather-input error, and actual-weather model vs actual is the model error.

The historic distribution uses the daily energy reports over a 60-day
lookback. The model is the holdout `model.json`; a day at or before its
`training_end` is flagged as in-sample. Actual weather uses local observations
where available, otherwise archive/reanalysis. The historical forecast
archive is not a fixed lead time; use the Previous Runs API for a strict
day-ahead comparison.

#### Solar and heat-pump diagnostics (`/reports/solar`, `/reports/heatpump`)
Two selected-day diagnostic pages explain how the current deterministic
component predictor relates to measured history without inventing a filtered
forecast distribution. Each clock-hour row combines the two half-hour slots and
shows:

- the preceding 28-day measured power histogram for that clock hour, with
  recency weights (yesterday 28/28 down to 1/28) normalised to the share of
  observed seconds;
- a model-replay histogram produced by running the current predictor over those
  same historical days with observed weather (archive/reanalysis where
  available, otherwise the historical-forecast weather file as a labelled
  fallback);
- the selected day's measured power histogram;
- forecast markers from archived live Open-Meteo snapshots, translated through
  the current predictor and labelled by their actual forecast age (fetch time
  to target hour start), matched near the `T-24/18/12/6/3h` selection windows;
- observed weather and measured mean power where available.

The solar page flips the profile meter sign so generation is positive and
inverter standby/parasitic drain remains as a small negative power in the
histogram. It uses solar elevation `-6°` (civil twilight) to omit fully dark
hours while retaining any hour overlapping civil twilight/daylight, and reports
civil dawn/dusk times. The heat-pump page retains all 24 hours and shows P50
markers plus P90 ticks. Cloud cover and ambient temperature are context fields,
not inputs to the current solar predictor; the current heat-pump model uses
temperature and slot profile.

Live `OpenMeteoClient.fetch()` calls append each forecast snapshot with its
fetch time to `data/state/weather_forecast_snapshots/YYYY-MM-DD.jsonl`; the
cache still keeps only the latest snapshot. The archive starts collecting from
the first fetch after deployment; historical fixed-lead backfill (Previous Runs
API) and a future histogram-filter model are separate follow-ups.

#### Vehicle profile and change vehicle

Nominal and effective battery capacity now belong to the active **vehicle
profile**, not to the tariff configuration. The old
`tariffs.ioctgo.battery_capacity_kwh` setting is still read when migrating a
legacy installation but is no longer shown in the web configuration.

The controller starts with one legacy profile covering existing history and
the measured Leaf calibration (48.292 kWh effective dashboard capacity for
the 59 kWh reference pack). The first-run setup wizard asks for the first
vehicle's label, nominal capacity, optional LeafSpy SOH percentage and notes
when no vehicle has been configured yet, updating that legacy profile in place
so existing history and ledger stay attached. A profile counts as configured
once the wizard, a calibration or a vehicle change has explicitly set it; an
untouched legacy default is not. On the configuration page, under **Vehicle
profile**, an explicit guarded **Change vehicle** form asks for a label,
nominal pack size, optional LeafSpy SOH percentage and optional notes, and
requires confirmation of the reset. The card also lets the active profile's
capacity be recalibrated from a new LeafSpy SOH reading without resetting the
stored-energy ledger. A vehicle change archives the old profile and its
stored-energy ledger, cancels any active one-off EV readiness target, resets
the SoC estimate, stored-energy ledger, retained DP plan and policy caches,
and saves a fresh provisional profile. Site data — load profile,
solar/heat-pump forecasts, weather, tariffs, supplier sessions, recurring
readiness schedules, daily reports and planner history — is kept.

Capacity normalisation maps the Leaf/e-NV200 marketing sizes to the reference
classes used for scaling: 30 kWh stays 30, 39/40 kWh maps to 39, and 59/60/62
kWh maps to 59. Other entered sizes are accepted and scaled directly. A new
vehicle starts with an effective dashboard capacity of **80% of the
normalised nominal size** (for example 30 → 24.0 kWh, 39/40 → 31.2 kWh,
59/62 → 47.2 kWh) when SOH is not supplied. With LeafSpy SOH it is
`normalised × 0.8846 × SOH` (for example 59 kWh at 90.56% SOH → 47.26 kWh).
The legacy profile retains the measured 48.292 kWh calibration.

If the EV is connected when the form is submitted, the change is **armed**
and persisted; it completes when the old car is unplugged and the new car's
reconnect is confirmed. If the EV is already disconnected it applies
immediately. A pending change can be cancelled from the same section.
The stored profile timeline records start/end timestamps and archived ledger
snapshots for per-vehicle reporting and calibration.

##### Smooth vehicle-model fitting and validation (observational)

The per-vehicle fitter reads clean local battery telemetry and fits:

- a smooth piecewise-linear spline curve `C(s)` of stored Wh per 1% dashboard
  SoC (knots every 10% SoC, regularised toward the previous curve);
- smooth monotonic charge/discharge efficiency and AC-power curves over
  current (`3, 4, 6, 8, 10, 12, 16, 24, 32 A` knots);
- a lumped vehicle auxiliary/thermal load `P_aux` fitted jointly from charge
  and discharge transition energy, so capacity is not biased by session
  duration.

Only directly observed adjacent clean SoC transitions (no `skip_reason`) and
settled power segments are used. Daily observations are fitted robustly
(Huber reweighting) with a data-presence guard and bounded daily changes.
The **candidate** model is updated by the adaptive low-pass filter
`alpha_n = max(alpha_floor, 1 / (n + prior_updates))` (defaults `0.05` and
`4`, so early updates move faster and settle at 5% new data per day).

The **active** model used as the reference stays unchanged until the candidate
is shown to predict held-out data better. Each day, before updating the
candidate, both models are scored on that day's clean observations using
energy-weighted transition prediction error, efficiency error and AC-power
error. Promotion requires a 7-day rolling window with enough observations,
a combined loss at least 5% lower, and no component materially worse
(tolerance 1.05× plus 0.01 absolute). Promotions retain up to three previous
active revisions for rollback. The current planner/SoC estimator still uses
the profile's capacity and efficiency snapshot; it is not switched to the
fitted smooth model until the fitter and validation have been evaluated on
production telemetry.

Run the offline fitter/validator against a data copy with:

```bash
PYTHONPATH=src python3 -m evse_controller.tools.fit_vehicle_model \
    --fresh --telemetry-dir data/state/battery_telemetry --json
```

Add `--write` to persist the active/candidate state under
`data/state/vehicle_models/<vehicle_id>.json`; `--start`, `--end`,
`--alpha-floor` and `--prior-updates` are also available.

#### Smart Octopus Go Tariff Section
The `tariffs.ioctgo` section contains parameters shared by the Intelligent and standard Octopus Go controllers. They can be edited directly in `config.yaml` or from the web interface.

- `buffer_floor_soc` / `buffer_ceiling_soc`: routine operational envelope (defaults 30–92). Ordinary house coverage, solar and off-peak charging stay inside it
- `bulk_floor_soc` / `bulk_ceiling_soc`: narrower envelope for planned bulk/priority operations (defaults 35–87)
- The effective order is `min_discharge_percent <= buffer_floor <= bulk_floor < bulk_ceiling <= buffer_ceiling <= max_charge_percent`. Old `hard_floor_soc`, `absolute_min_soc_percent`, `conservative_soc_lower_limit`, `aggressive_soc_lower_limit`, `min_agile_discharge_soc` and `house_load_margin_percent` values are read as migration fallbacks; `hard_floor_soc` is dropped on the next save

The web config groups the three SoC floors under **Battery and SoC floors** and hides sections that do not apply to the selected tariff: OCPP is shown only for Intelligent Octopus Go, the Cosy afternoon cap only for Cosy, Agile region/product settings only for Agile import/export, and fixed price/window fields only when the selected outgoing tariff uses them.

Legacy controller settings (`enable_bulk_discharge`, `bulk_discharge_start_time`, `bulk_discharge_end_time`, `target_soc_at_bulk_discharge_end`, `soc_threshold_for_strategy`, `grid_import_threshold_high_soc`, `grid_import_threshold_low_soc`) are retained for old configs but are not shown in the web config and are not used by the shared smart controller.

Legacy Smart OCPP keys (`smart_ocpp_operation`, `ocpp_enable_soc_threshold`, `ocpp_disable_soc_threshold`, `ocpp_enable_time`, `ocpp_disable_time`) are also retained for old configs and the legacy `IOCTGO` controller, but they are not shown in the web config or used by the IOG/Agile controller. Current OCPP behaviour is configured under the top-level `ocpp` section; see [Idle OCPP handoff](#idle-ocpp-handoff) and [Automatic OCPP handoff](#automatic-ocpp-handoff).
- `export_slot_soc_loss_percent`: State of charge loss percentage per 30-minute slot during bulk export (0 = use calculated value based on export power). Set this to your measured value for more accurate export planning
- `max_export_power_kw`: Upper bound on export power in kW (default 7.2, the non-derated Wallbox limit). The planner also caps this at the measured AC power for the configured discharge current (~3.53 kW at 16 A, ~7.07 kW at 32 A)
- `non_export_slot_soc_loss_percent`: State of charge loss percentage per 30-minute slot during load-following (non-export) periods. Used to project available SoC for export planning
- `full_charge_slot_soc_gain_percent`: State of charge gain percentage per 30-minute slot while a free-import session is charging at full rate (0 = calculate it from charge power, charge efficiency and battery capacity). Free-import and grid-support session slots are both included in the 23:30 SoC projection; grid-support slots use `export_slot_soc_loss_percent`
- `min_profit_margin_p_per_kwh`: Minimum profit margin in p/kWh delivered before the controller will cycle the battery or export (default 0.3; set 0 to optimise purely on the measured efficiency model). This is a policy hurdle covering marginal wear and unmodelled actuation/forecast overheads, not a measured degradation figure. It is also the start threshold for load-following discharge: once discharging, the controller holds until the trade falls to zero margin, giving start/stop hysteresis without changing current levels. The controller also applies the advanced `wallbox.start_stop_hysteresis_enabled` / `start_stop_hysteresis_a` setting (default on, 0.2 A at the measured voltage) to every load-following 0 A decision, both charge and discharge, raising the start threshold while leaving the stop threshold unchanged

##### Prices, windows and presets

The smart tariffs share one small price model: a **standard** fallback price,
plus **cheap** and **peak** prices. Cheap and peak may each have any number of
half-hour windows; windows may cross midnight, and the end is exclusive.
Standard has no windows. Cheap and peak windows may not overlap.

A preset selects the tariff controller and supplies its window structure;
normally you edit only the six prices under `prices` in `config.yaml` or on
the config page. The advanced window fields are hidden behind a disclosure and
accept comma-separated `HH:MM-HH:MM` values. Startup mode under `charging`
only chooses whether to begin in `SMART` or `FREERUN`.

```yaml
tariffs:
  preset: iog_prime          # import/control preset: iog_* | octopus_go | cosy | flux | agile_import
  export_source: tiers       # optional: agile | tiers | zero | none
prices:
  import:
    standard: 30.0
    cheap: 10.0
    peak: 30.0
    # cheap_windows: ["23:30-05:30"]   # optional override
    # peak_windows: []
  export:
    standard: 9.0
    cheap: 9.0
    peak: 16.0
    # peak_windows: ["16:00-19:00"]
```

The preset selects the import tariff and controller. For convenience it also
supplies a default export choice, but `export_source` overrides that choice for
every import tariff except Flux:

- `iog_agile`: Intelligent Octopus Go import, default Agile Outgoing export.
- `iog_outgoing`: Intelligent Octopus Go import, default flat export.
- `iog_prime`: Intelligent Octopus Go import, default fixed export with a
  peak window (16:00–19:00 by default).
- `iog_no_export`: Intelligent Octopus Go import, default no export tariff
  (price unknown rather than 0p).
- `agile_import`: Octopus Agile import. Import prices are fetched per
  half-hour; there are no fixed cheap windows. It is DP-first: set an EV
  Readiness target for planned charging, and run a control mode so the DP can
  choose the cheapest slots (including negative-price slots). A minimal
  fallback charges from solar, covers the house on price, and charges at
  maximum only for negative import prices. It can pair with any export
  source. It does not auto-trigger OCPP.
- `octopus_go`: standard Octopus Go import. It uses the same heuristic and DP,
  with the 00:30–05:30 cheap import window instead of 23:30–05:30, and it does
  not automatically trigger OCPP.
- `cosy`: Cosy Octopus import. It uses the same heuristic and DP with cheap
  windows 04:00–07:00, 13:00–16:00 and 22:00–24:00, a peak window
  16:00–19:00, and standard at other times. The `solar_period_max_charge`
  setting caps the 13:00–16:00 charge so the afternoon grid charge leaves room
  for solar. It does not auto-trigger OCPP. Starter prices are
  14.10/28.75/43.13p for cheap/standard/peak; edit them under `prices` for
  your area and season.
- `flux`: Octopus Flux. It uses the same heuristic and DP, but import and
  export are coupled: cheap 02:00–05:00, peak 16:00–19:00, standard otherwise.
  It always uses its own export prices and windows and ignores
  `export_source`. It does not auto-trigger OCPP. Starter prices are
  16.14/26.73/37.33p import and 4.71/11.10/30.26p export for
  cheap/standard/peak.

`export_source` is independent of the import preset for every tariff except
Flux:

- `agile`: fetched Agile Outgoing half-hour prices.
- `tiers`: fixed export prices from the `prices.export` block. This covers
  Outgoing Octopus, Prime Outgoing (when an export peak window is set) and
  Flat Rate (the same fixed mechanism with a lower standard price).
- `zero`: a real 0p export price, for installations that are not paid for
  export.
- `none`: no export tariff; the price is unknown rather than 0p.

Each import preset supplies its own cheap window: Intelligent Octopus Go uses
23:30–05:30, standard Octopus Go uses 00:30–05:30, and Cosy uses its three
cheap windows. Flux is coupled: it always uses its own import and export
windows and prices, and ignores `export_source`. Agile import has no fixed
cheap window: its fetched half-hour import series drives the DP and the
price-based heuristic, and it can pair with any export source. The preset is
the single tariff selector; there is no separate import-tariff dropdown under
Charging.

For a readiness target that falls beyond the known price horizon, the planner
extends to the target deadline when prices are available. If tomorrow’s Agile
import prices are not published yet, it uses a **checkpoint target**: the SoC
needed at the end of the known horizon so that charging at maximum in every
remaining slot could still reach the target. This keeps a morning readiness
target reachable without guessing tomorrow’s prices; after 16:00 the next plan
can use the published series.


##### Power history graph

The dashboard graph has a **Graph period** selector: 5, 15 or 30 minutes; 1,
2, 3, 4, 6, 8, 10, 12, 15, 18 or 24 hours. The selected period is a real
wall-clock window, so a communications gap appears as a gap on the time axis
rather than being compressed into the line.

The server keeps a one-hour raw buffer and a 24-hour 10-second bucket buffer.
Each request is downsampled to roughly 240–360 points; the API also returns
per-channel minimum and maximum for each bucket so spikes can be shown later.
The first request for a period returns the whole window. Subsequent polls send
only the buckets since the last one received, and the browser merges them into
the existing trace. `/api/status/history` keeps its original last-300-point
response when called without parameters; `window` is seconds and `since` is the
last bucket timestamp for incremental polling.

The 24-hour buffer is in memory and starts filling when the controller starts.
On a Ctrl-C or SIGTERM shutdown it is written to
`data/state/history_graph.json.gz`; on restart, samples outside the one-hour
raw and 24-hour retention windows are ignored. The short buffer is also
persisted with the existing history file.

##### Link health

The dashboard status panel carries a compact **Link health** row, fed by the
existing one-second `/api/ext_status` poll. For each configured device it shows
the percentage of successful polls over the last 1, 5 and 60 minutes and how
long ago the last success was. Shelly 2 is hidden when no URL is
configured; the Wallbox is shown as `Wallbox` or `Wallbox (sim)`.

A poll is one complete device read. Internal TCP retries are not counted as
separate polls. Green is at least 98%, amber at least 90%, and red below that.
A device with no attempts yet shows `—`, not 0%, so a first start is not
mistaken for a dead link. The tracker keeps a bounded rolling history in
memory and does not add any extra network polling.

##### Wallbox transition states

While an OCPP switch is settling, the **Wallbox State** row shows
`To OCPP (30s)` or `From OCPP (30s)` instead of the underlying
DISCONNECTED/ERROR reading. The label lasts at least a minute, or until the
API confirms and the minimum has elapsed, with a three-minute timeout so a
failed switch eventually reveals the real state.

A charger reboot shows `Restarting (30s)` from the successful reset request
until the first Modbus read after a 90-second minimum, or for ten minutes if
the charger does not come back. The minimum stops an early pre-reboot poll
from clearing the label. A reset label takes priority over an OCPP switch
label. The elapsed seconds are recomputed on every status poll, so they keep
advancing even if the last Shelly sample is stale.

A separate line to the right of **Help** keeps the latest transition and its
age: `OCPP On 30s ago`, `OCPP Off 40s ago` or `Restart 326s ago`. It is amber
while the transition is active, grey once it has settled, and remains visible
for ten minutes after it finishes. This keeps the timer available even after
the Wallbox State row has returned to a valid state such as Disconnected.

The command row has a red **RESET** button, immediately left of **Help**,
when the Wallbox username, password and serial are configured. It asks
“Proceed to manually reset the Wallbox?” and then uses the same API reset
path. A manual reset starts the label immediately, and an automatic reset is
suppressed while any reboot is in progress. The illustrated command icons are
the default; choose **Dashboard → Command button style → Text abbreviations**
in the configuration page to replace them with the text abbreviations. On
desktop the real-time measurements panel sizes to its content and grows
leftwards from its right-hand anchor rather than clipping long values.

A Wallbox that stays in raw `STANDBY` (7) for 15 seconds or more is treated as
an unexpected standby and is automatically reset, at most once in any 24-hour
window. Normal boot transitions through `STANDBY` last only a few seconds
(2–6 s in the site logs), so the 15-second window avoids resetting an expected
boot transition. The budget and recent events are persisted in
`data/state/wallbox_standby_recovery.json` across restarts. A second
unexpected standby within 24 hours does not auto-reset; the charger requires
manual intervention. The dashboard shows an amber caution when an unexpected
standby occurred today, with its start time and automatic-reset/recovery
status, and turns it red with **manual intervention required** if the
24-hour automatic reset has already been used.

##### IOCTGO_AGILEOUT dashboard

The tariff dashboard shows a compact decision line above the 48-slot Agile
Outgoing rate strip. It states the current mode, the reason for it, the
efficiency actually used for the decision, the configured minimum profit
spread, and an estimate of the cost saved today:

```
Harvest 5 A · aggressive discharge   future 24.6p at 16:30–17:00 × 73% − 0.3p margin = 17.7p > 8.1p now — storing solar   η 73% round trip   min gain 0.3p/kWh   harvest 5 A   discharge ≥250 W   stored 8.0p/kWh (8.5–10.9p delivered)   saved today £0.4200 ↑12.3p/h
```

The same decision line is written to the log at INFO once per minute, on the
first control cycle in that minute, with `|` separators.

The strip below the line is 48 half-hour cells, coloured red→green by rate.
A slot the planner will bulk-export in carries an orange border and an `EX`
badge (lowercase `e` for the slot likely to be only partly filled, a green
border and `✓` for one already exported). A planned import/charge slot
carries a blue border and an `IM` badge. Off-peak slots (23:30–24:00 and
00:00–05:30) are normally marked `IM`; peak-rate slots are marked `IM` only
when the planner has added them to meet a later high-value export. The plan is
also listed in words under the strip — `Export plan: 16:00–16:30 @ 30.5p · …`
and `Import plan: 23:30–00:00 @ …` — because a 48-cell strip is only a few
pixels per cell on a phone, where the badges alone are too small to rely on.

High-value export recharge is a live heuristic feature, guarded by
`ENABLE_EXPORT_RECHARGE`. When a priority export would otherwise take the
running minimum below the bulk floor, the planner looks for pre-export slots
where:

```text
export price × measured charge/discharge round trip
    > import price + profit margin
```

It now works backwards from the export deadline: the latest eligible slots are
used first, so the afternoon stays free to harvest solar and a later supplier
session can still displace a charge slot. Earlier slots are added only when one
slot cannot carry enough energy. The top-up leaves a 1% SoC buffer above the
bulk floor (`EXPORT_RECHARGE_BUFFER_SOC`) because that floor is a hard limit.
It never charges inside an export slot or a supplier session, and leaves the
export unserved if no economic charge slot fits before the deadline.
Off-peak/session charging is already planned as the first source; peak top-up
is only the remainder.

The bus has no separate solar accounting: solar offsets import automatically.
Where solar surplus is available it makes the marginal charging cost the lost
export revenue on that surplus, so it is naturally preferred. If solar exceeds
the house plus maximum Wallbox charge, the remainder exports; the controller
does not grid-charge while that surplus is being exported.

- **Mode** uses the actual Wallbox ranges after load-follow configuration, not
  the min/max returned by `get_control_state()` (which load-follow states
  override). When the system is not charging it always states the discharge
  capability, and labels discharge **aggressive** (+0.5 A bias, activation at
  the calculated break-even load) or **conservative** (−0.5 A bias, activation
  floored at the 3 A Wallbox minimum, ~720 W).
- **Discharge ≥N W** is the house import at which discharging starts. A
  load-following discharge cannot go below 3 A (~720 W), so starting for a
  smaller load exports the difference at the current Agile price and can lose
  money. `N` is the break-even load:
  `G* = P_min × (H − P_export) / (P_import − P_export)`, where `H` is the
  stored cost per delivered kWh plus the profit margin. It rises when the
  stored energy was expensive and falls when the export it displaces is worth
  more. If the export price alone clears `H`, any import starts it; if `H`
  exceeds the import price, it never starts.
- **Min gain N.Np/kWh** is the configured profit spread
  (`min_profit_margin_p_per_kwh`, 0.3p by default), not a figure derived from
  it. Control applies this margin to the future price before the round-trip
  efficiency, so a later sale must beat the current price by at least this
  much. Covering the round-trip loss needs a larger spread on the input price
  (about 1.8–2.3p/kWh for cheap grid charging, depending on the modelled
  efficiency); hover the chip for that break-even figure. Free solar has no
  input price to recover, so its break-even spread is the margin itself.
- **Stored N.Np/kWh (L–Hp delivered)** shows both cost bases. `N` is the
  money paid for the energy in the ledger (or the Agile export value forgone
  when it was stored) per kWh actually in the pack, divided by the measured
  charge efficiency. The delivered cost depends on discharge current, so `L`
  is the cost at maximum current and `H` at the 3 A minimum, where the
  discharge loss is greatest. The activation threshold uses the 3 A figure
  because a load-following discharge starts at the minimum output; actual
  savings use the measured current throughout. Energy already in the pack when
  the controller starts is valued at the off-peak replacement price, not zero.
  That existing charge is seeded into the ledger at startup, so a momentary
  charging blip cannot become the price of the whole pack. Hover for the ledger
  size and whether the figure comes from the ledger or the fallback.
- **Reason** comes from the same branch that made the decision. In the
  aggressive house-load modes it also states the discharge trigger and why:
  `Discharge starts at ≥N W house import; below that the 3 A minimum would
  export more than it saves`, `Any import starts discharge because the export
  alone clears the stored cost`, or `Discharge is disabled because stored
  energy costs more than the import it avoids`. Detailed SoC projections and
  slot analysis remain in the text log; hover the line for a fuller
  explanation.
- **Aggressive vs conservative** follows the projected 23:30 SoC and the
  three explicit floors. Aggressive house discharge runs at or above
  `bulk_floor_soc`. Between `buffer_floor_soc` and `bulk_floor_soc` the pack
  is in the buffer zone: house and grid-load coverage are allowed with either
  conservative or aggressive bias, and the per-slot price gate chooses. Below
  `buffer_floor_soc` discretionary house discharge stops and the house
  imports; below `min_discharge_percent` even committed exports are inhibited.
  Planned bulk and priority exports get first claim and stop at
  `bulk_floor_soc`. Conservative coverage comes next; surplus exports and
  aggressive discharge may use the buffer, but not spend below it.
- **Export priority** applies when the quoted export price clears the
  house-offset break-even:
  `η_house ÷ η_export × import price`, using the measured discharge
  efficiencies at the ~3 A self-use reference and the export reference current
  (about 77.8% of the import price at the default table). Both options consume
  the same stored energy, so the ratio is a pure efficiency comparison and no
  profit margin is added. Such a slot is exported at maximum rate and is
  selected before surplus export slots when energy is limited; it stops at
  `bulk_floor_soc`.
- **Efficiency** is the measured value actually used for this decision
  (`charge`, `discharge`, `round trip`, or `solar → house`). The model is
  current-dependent, so there is no single global minimum figure. The solar
  harvest current is estimated from the live surplus and rounded **up** to a
  measured point: efficiency improves with current, so rounding down would
  understate the round trip and can reject a store that pays.
- **Harvest N A** is the charge current the estimator used, from the live
  surplus, so a decision can be checked against what the car is actually
  drawing. It is absent when the branch made no solar decision.
- **A planned export slot is already sold to the pack.** The export plan spends
  the pack's spare SoC on the best slots of the day, so a marginal kWh of solar
  stored now can only be sold in the next *unused* slot. When the best rate is
  already committed, the surplus is exported now even with a strong harvest,
  and the reason says which slot is committed and what the next unused rate
  would yield. `Do not charge` does not mean the day has no higher price left.
- **Aggressive slots are conditional, not guaranteed.** Remaining high-value
  slots can be planned for aggressive load-following only when the rolling
  house-load forecast says conservative coverage would not activate there and
  the running minimum stays above `buffer_floor_soc`. The house is
  covered and the small surplus is exported. The SoC cost is estimated from
  the forecasted load and the integer current the Wallbox would choose, not a
  flat constant, so it fits when a full export no longer does. These slots
  are ranked by export price and labelled `AGGRESSIVE` in the plan table. The
  planner uses a rolling persistence forecast from the last 28 measured days.
  Slots with fewer than 14 usable days use the measured days directly; the
  measured-day count is the confidence signal, not a synthetic prior. Each
  row still carries its live break-even gate: the slot only starts once the
  live grid import reaches that load. Below it, the forced output would export more than it
  saves. The scan evaluates the integer current the Wallbox would actually
  choose, so a load that only pays at 4 A or 5 A is found even when 3 A is
  uneconomic. The reason names the gate and the stored-energy hurdle: the
  higher of the energy's ledger cost and its best **uncommitted** export price
  (converted to DC), delivered at that current, plus the profit margin.
  Planned sales are already committed to the pack, so they do not raise the
  gate; an unplanned higher-priced slot does, because spending the energy now
  could put it out of reach. If even the full output cannot repay the pack,
  the slot is not planned as aggressive at all; it falls through to
  conservative coverage or idle. A planned aggressive slot forces the
  aggressive mode in the buffer zone and above `bulk_floor_soc`; below the
  buffer the current policy wins and the pack is conserved. See `evse.log`'s
  `CONTROL Setting discharge activation power to N W` line for the live
  value.
- **Grid-load forecast.** The controller keeps sparse 25 W time-weighted
  power histograms per half-hour slot and CT clamp under
  `data/state/load_profile/`. The forecast target is the net grid load before
  the Wallbox (`grid − Wallbox AC`), so EV and battery activity are removed.
  The stored profile key is still `house` for continuity with existing files;
  the user-facing label is **Grid load (excl. Wallbox)**. The planner merges
  the most recent 28 days and uses the 90th percentile for conservative
  coverage and the median for aggressive discharge. Forecasts use measured
  days only: missing days are not synthesised as zero or as a base-load prior.
  One measured day is used directly, and the number of measured days is the
  confidence signal. Fourteen or more measured days are the confident window;
  fewer days are shown as low confidence, and DP control will not be enabled
  without at least one measured day. The same histograms are the raw material
  for future grid-load reports. A graceful SIGINT/SIGTERM flushes the open
  slot as well as the completed ones,
  so a restart continues the same half-hour rather than losing it; the
  downtime itself is not bridged.
- **The charge floor and its activation are calculated, not fixed.** When the
  decision is not to store for a later sale, the controller stays in
  `LOAD_FOLLOW_BIDIRECTIONAL`: the pack keeps covering the house while the car
  can still absorb a surplus. Charging may pay off either by keeping the solar
  for the house or by storing it for the best unused slot, so the onset is the
  **lower** of the two break-evens:

  - self-use: smallest measured current where
    `(IMPORT_HIGH − margin) × η_chg(I) × η_dis(3 A)` beats the export price now;
  - store: smallest measured current where
    `(future − margin) × η_chg(I) × η_dis(export)` beats the export price now.

  Efficiency rises with current, so each floor moves with the price. With a
  30p peak and 0.3p margin the self-use floor is 3 A at 11p, 4 A at 13p, 8 A at
  18p and 12 A at 19p; at 19.8p now and 30.4p later the self-use floor is 9 A
  but the store break-even is 5 A, so charging starts at 5 A. If neither floor
  exists, the charge range is explicitly set to 0 A and the mode reads
  `Do not charge — no solar current beats the export price · aggressive
  discharge ≥3 A`.
  When a floor is armed but the live surplus is below it, the mode reads
  `Do not charge yet — will charge from ≥N A surplus · aggressive discharge
  ≥3 A`: below the floor exporting pays more, and charging begins only when
  the surplus reaches it. The charge and discharge ranges are independent, so
  a strong surplus can charge while the house is still covered at 3 A. 6 A is
  an illustrative break-even point, not a policy constant.

  The same break-even test applies when the pack is in conservative,
  reserve-for-export or absolute-floor mode. Those states stop discharge, but
  they do not accept an unconditional 3 A trickle: the charge floor follows
  the live export price, and closes entirely when selling the surplus now is
  worth more than storing it.
- **The charge floor also gates activation.** `LOAD_FOLLOW_BIDIRECTIONAL`
  treats the charge minimum as a floor and tops up from the grid once charging
  starts, so the activation power is set to `floor × 240 W` rather than the
  fixed 720 W. A 3 A surplus therefore cannot trigger a 5 A charge and import
  the other 2 A at the peak price; only the ~0.5 A bias rounding remains at the
  boundary.
- **Saved today** is the money actually captured by cycling stored energy. A
  charge is booked at the price paid (grid) or at the Agile export price it
  displaced (surplus solar), and no saving is shown yet. The saving appears
  when the energy is discharged: it earns the import price it avoids, or the
  Agile export price for anything beyond the house load, minus the stored
  cost including the round-trip loss. So an off-peak charge at 7.62p that later
  displaces 32.26p daytime import books `32.26p − 7.62p / η_rt` per kWh
  delivered. It resets at local midnight, but the stored-energy ledger carries
  over, so energy bought yesterday is priced with yesterday's cost. The ledger
  and today's saving are also written to
  `data/state/ioctgo_agile_outgoing_state.json` on a clean shutdown and when
  switching away from the tariff, then restored when it starts again. The
  ledger always carries over; today's saving and the export markers are kept
  only if the saved day is today, and the interval baseline restarts so time
  spent away is not booked as a saving. A corrupt or unreadable state file is
  ignored, leaving the off-peak fallback and startup SoC seed in charge. At
  startup the charge already in the pack is seeded at the off-peak fallback
  price, and a ledger below 0.05 kWh is treated as metering noise rather than a
  price basis. After the EVSE changes direction, the ledger also ignores power
  for the Wallbox's start/stop settling time (21.9 s from idle, 10.9 s back to
  idle), because the unit draws ~200 W while it powers up or down; current
  changes within an active direction are booked immediately. Export
  prices are only ever numerators. A 0p price makes the controller store rather
  than export; solar that was worth 0p when stored and is exported at 0p books
  £0. A negative figure means either bought energy was sold for less than it
  cost, or stored solar displaced a positive export price and was sold for
  less — forgone revenue, not a running cost. Solar is costed at the export it
  displaced, not at the panel's capital cost; no capital is amortised anywhere
  in this figure. Below £10 the total is shown to four decimal places so small
  changes are visible; when it is moving, a small `↑N.Np/h` or `↓N.Np/h`
  suffix shows the recent rate over the last couple of minutes and is hidden
  while the total is flat.
- **Channels** are resolved from `shelly.grid` and `shelly.evse` before the
  baseline, surplus and ledger are calculated. The controller hands control and
  accounting the same normalised grid/EVSE view, so moving a CT to the other
  channel of the same or the other Shelly does not invert the home power or
  mis-book energy.

##### Why this decision? page (`/decision`)

The dashboard's decision line answers *what* the controller is doing. The
**Explanation →** link on that line — and in the dashboard navigation — opens
a separate page that answers *why*, in plain language and with the exact
numbers the control loop used:

- It freezes the latest decision snapshot when the page is loaded. There is no
  auto-refresh and no polling: the reader can take as long as they need. A
  **Refresh snapshot** link deliberately requests a new copy.
- It declares the state at the moment of the decision: time and half-hour
  slot, SoC, charge cap, import and export prices, the best later export slot,
  harvest estimate, live grid balance, stored-energy cost, the 3 A minimum
  output, the projected 23:30 SoC, and the hard, buffer and bulk floors.
- It walks through the checks in order: whether the pack will last to 23:30,
  what the surplus is worth exported now, what it is worth kept for the house,
  what it is worth stored for a later sale, where each break-even lies, whether
  today's surplus can reach the charge floor, and where discharge starts. An
  export-priority decision also shows the break-even arithmetic against
  offsetting house load; an absolute-floor decision says that discharge and
  export have stopped and what the current break-even solar floor is, which
  can be above 3 A or closed when exporting now pays more.
- It states the answer for both directions. For example: *“Answer 242 W
  because that is the point where the import avoided plus the exported surplus
  exactly covers the cost of the stored energy.”* or *“Do not charge yet; the
  surplus is 3 A but charging starts at ≥8 A, where the stored energy is worth
  19.5p against 19.2p exported.”*
- It shows the **stored-energy ledger** captured at the decision instant:
  DC energy, cost booked, average in-pack cost, delivered cost at the 3 A
  minimum and at the configured maximum, whether the ledger or the off-peak
  fallback is the basis, the startup seed and the saved-today total. A second
  set of steps explains charging (AC × charge efficiency; grid import priced
  at the import rate, surplus solar at the displaced export price), discharging
  (AC ÷ discharge efficiency; cost released at the in-pack average), the
  empty-ledger fallback, and what “saved today” counts.
- It shows the **efficiency table** at every whole-amp current up to the
  configured limits. Rows are charge current (AC → pack), columns are discharge
  current (pack → AC), the header cells show the single-direction efficiency,
  and each cell is the round-trip product. The measured range stops at 16 A;
  above that the model holds the 16 A efficiency while AC power still scales
  with current, and the page says so.
- It closes with the assumptions: whole half-hour slots, the measured
  current-dependent efficiency model, the configured minimum margin, the
  ledger (or its off-peak fallback), the Wallbox minimum output, and the
  no-negative-margin policy.

The page is specific to `IOCTGO_AGILEOUT`, which records the snapshot. Other
tariffs show a short “this tariff does not record a decision explanation”
message rather than failing.

##### Supplier energy sessions and EV availability

Utilities occasionally offer a whole half-hour settlement period on special
terms. The same page can also record when the EV is expected to be away. Three
kinds are supported, named for what they do rather than for one supplier's
marketing:

- **Free Energy Session (Max Charge)** (`free_import`): import costs 0p for
  the window. The controller charges at maximum up to the 97% charge cap, the
  import price used by both the decision logic and the savings ledger becomes
  0p, and the energy is therefore booked at what it actually cost. Free slots are excluded from
  the export plan, because charging at 0p is worth more than selling stored
  energy and the Wallbox cannot do both.
- **Save Energy Session (Max Discharge)** (`grid_support`): the supplier has
  asked for less grid demand. For a battery-backed installation the useful
  response is maximum export for the window, regardless of the quoted export
  price, down to
  `min_discharge_percent` (25% by default). The supplier's reward is not a
  price the tariff can see, so it is deliberately not modelled or booked; the
  dashboard says the request is the reason for exporting.
- **EV Away** (`ev_away`): the EV is expected to be disconnected. These slots
  are forced idle, and an optional expected distance or direct kWh figure is
  subtracted from the pack as an exogenous SoC loss. The DP must leave enough
  energy before the run to return at or above the configured discharge/export
  floor, and a readiness target after the return and the 23:30 projection see
  the lower return SoC. This is a planning assumption only: if the EV is still
  connected, the normal heuristic keeps running and may charge or discharge it
  until the plug is removed or the slot ends. The estimate uses
  `ev.miles_per_kwh` (default 3.5) plus `ev.away_margin_percent` (default 10%)
  for climate control and other unknowns. Leaving the fields blank keeps the
  old zero-loss behaviour. The measured reconnect SoC is recorded with the
  session's estimate so effective consumption can be learned later; there is
  no temperature input. A confirmed return inside the window - whether early
  or in the expected last slot - ends the away window at the start of the
  current slot, so the remaining plan treats the car as connected and is
  rebuilt from the measured SoC.

Five further kinds are temporary control sessions rather than price overlays:

- **Home only** (`home_only`): cover the house load conservatively, with no
  planned export.
- **Bidirectional** (`bidirectional`): allow load-following charge and
  discharge.
- **Solar only** (`solar_only`): charge from solar surplus only.
- **Pause** (`pause`): hold the Wallbox dormant.
- **OCPP handoff** (`ocpp`): give the supplier's OCPP schedule the Wallbox.
  The report books the resulting import at the tariff's off-peak rate only
  when OCPP is on **and** the Wallbox actually charged for at least a minute
  in that slot. A handoff on its own is not enough, because Octopus may enable
  OCPP without the vehicle taking any power. An OCPP override or session is
  authoritative even if the Wallbox API has not confirmed the manager state.
  If the live flag is missing, an OCPP session with measured EVSE/DC charging
  or a rising SoC still qualifies. When an older day is loaded with a tariff
  source active, slots like that are re-priced and the missing `ocpp` flag is
  written into the report.

While a control session owns the Wallbox, the configured tariff keeps running
as an observer: SoC estimates, planner history and decisions continue. A
manual dashboard command outranks a session and lasts until **smart** or a
tariff switch. The pause-for-unplug command (`unplug`) is deliberately a
button rather than a session; it also keeps the tariff observing.

The unplug transition is watched once a second, not only on the 20-second
control tick, so a short unplug cannot be missed. The dashboard says
`Remove plug — waiting for car to disconnect` while waiting, then
`SMART (...) — car disconnected` once it sees the car leave. If OCPP was
active when the unplug button was pressed, the controller first waits one
minute for the Wallbox to finish its OCPP transition before trusting a
`DISCONNECTED` reading; if the car is still absent after that minute it
returns to SMART, otherwise it keeps waiting for the unplug. When the car is
plugged back in, the controller waits for the connected state to remain
stable for 30 seconds before treating it as a real reconnect; a flaky
Wallbox state register can otherwise alternate between connected and
disconnected every few polls and start a SoC probe each time. Once the
reconnect is confirmed, control returns straight to SMART if the reported SoC
is already valid. If it is still below the 5% valid floor or unknown, a
maximum-charge SoC probe runs until a valid reading appears, with a 30-minute
safety cap. The same probe is armed once after a process restart if the first
connected poll reports an invalid or unknown SoC. The probe ends on the next one-second watcher tick once the SoC is
valid; it does not wait for the value to change or for a normal timeout. While
the reconnect is still settling and the SoC is unknown, the controller holds
the charger rather than letting the tariff start its 3 A unknown-SoC fallback.
If the raw invalid SoC rises to a new high below 5%, the probe cap restarts, so
a genuinely charging pack is not cut off. Every other override also names
itself in the dashboard state line.

##### Idle OCPP handoff

An Intelligent Octopus Go installation can hand the Wallbox to OCPP during a
planned run of idle slots. The switch happens at a random point 0–120 seconds
after the run starts and 60–180 seconds before it ends; contiguous idle slots
stay in OCPP through the middle, so a multi-slot run is one handoff rather than
one per slot. The randomness avoids a fleet of controllers switching in
lockstep.

```yaml
ocpp:
  idle_enabled: true
```

A slot counts as idle only when the current plan has no charge, export,
free-import, grid-support or EV-away action for it and it is not off-peak.
The plan it reads follows the **Control** selection: under **Heuristic** the
export planner's actions are used, and under **Learn history** or **Learn
forecast** the selected DP run is used. In DP mode, if there is no valid
current-slot plan - because it is being recalculated, failed, or the
controller has fallen back to the heuristic - no handoff arms. A change of
control or hybrid mode suppresses the handoff for five minutes so the new
plan can settle. While an active idle handoff owns the Wallbox, a
control-mode or hybrid-discharge change is refused with a message asking the
user to cancel the handoff first; a planned-but-not-yet-active switch is
simply cancelled by the mode change. A dashboard command also dismisses the
current idle run, so a temporary manual override is not followed by the same
handoff re-arming when it ends.

A manual command or a scheduled control session outranks the idle handoff.
The setting replaces the old SoC/time Smart OCPP trigger. When an idle
handoff is planned or active, the dashboard shows the planned switch-in and
switch-out times and their source, with a button that cancels a planned
switch or leaves an active one early and returns to smart control.

##### Automatic OCPP handoff

The `ocpp` section can schedule supplier handoffs without manual session
creation. Only Intelligent Octopus Go supports this; standard Go, Cosy and
Flux skip the automatic handoff even when `auto_enabled` is true.

```yaml
ocpp:
  auto_enabled: true
  frequency_days: 7      # 1 = daily, 7 = weekly; capped at 30
  duration_slots: 2      # one hour
  window_start: "23:30"
  window_end: "05:30"
  auto_randomise: false  # optional 0-120 s / 60-180 s switch window
```

When a handoff is due, the scheduler picks the cheapest contiguous block of
the requested length inside the window, skips blocks that overlap any existing
session, and adds a normal OCPP session marked **Auto** on the sessions page.
`auto_randomise` is independent of `idle_enabled`: when enabled, an automatic
session also uses the randomised switch-in and switch-out times. If an idle
handoff already owns OCPP when a session starts, the session adopts it rather
than switching OCPP off and on again.
The interval is measured from the last handoff's start date and is clamped to
30 days, so a handoff happens at least monthly even if a longer interval is
entered. Manual OCPP sessions count towards the interval. Deleting or disabling
the automatic session is still possible; disabling a single window does not
stop the scheduler from choosing another when the next interval is due.

All kinds are selected on the **Energy Sessions & EV Availability** page
(`/sessions`, linked from the dashboard and the schedule page). The page has
**Today** and **Tomorrow** selectors, so the same strip can create sessions for
either day. Click a half-hour cell, or drag across several, choose the kind,
and add the window. On a touch screen, tap one end and then the other. Selections are quantised to
half-hour slots — `start` is floored and the exclusive `end` is ceiled —
because utilities settle on half-hour periods. Overlapping windows are rejected
rather than resolved. Windows persist in `data/state/sessions.json`. Price and
availability sessions only apply while the controller is in smart mode, and a
manual command still takes priority. Sessions may be conceptually related (for
example, two saving sessions earning a free hour), but nothing links them
automatically. Choosing **EV Away** reveals optional **Expected miles** and
**Expected energy** fields and a live planned-kWh/SoC estimate; the upcoming
session list shows the same figures.

On the tariff strip, supplier session slots carry a blue bar (free import), an
amber bar (grid support) or a grey bar (EV away); control sessions carry a
purple bar. All appear in a legend below the strip, in addition to the mode and
reason in the decision line.

##### EV readiness targets (`/ev-readiness`)

A one-off readiness target requests a state of charge by a ready-by date and
time. The page is linked from the dashboard; the dashboard reports the active
target but does not set it. Before the guard window the planner works towards
the target but may still discharge below it if there is time to recharge
cheaply before the guard begins. **Trip complete / UNPLUG** removes the target
and pauses the Wallbox until the plug is removed; a physical unplug after the
ready-by time also completes it. A target above the configured charge cap is
clamped and a warning is shown. If the target is unreachable, the controller
charges at maximum in every feasible slot before the deadline, prioritising
surety over cost, and reports the shortfall.

The final part of the approach is a **guard window**. Its default is the last
half-hour slot before the ready-by time; the length is an integer number of
half-hour slots, at least one, in the hidden advanced readiness setting. In
the guard window the terminal target is still the requested SoC, but the
discharge floor is raised by 0.5 pp. The controller therefore charges to the
target if it is below it, but stops discharging at 0.5 pp above it; it does not
aim for the extra 0.5 pp when charging. After the ready-by time the target
becomes a floor: below it the controller charges at maximum until the target is
reached, at the target it may idle or charge but never discharge, and above the
target normal optimisation resumes with discharge stopping at the target plus
0.5 pp. A full-power slot that would overshoot the charge cap is modelled as
ending at the cap, because the pack stops there; the plan does not pick a
weaker current just to land underneath it. Targets persist
in `data/state/ev_readiness.json`.

The same page also has a **weekly schedule** for a regular departure. Each
event selects weekdays, a target time on the hour or half hour, a target SoC
and a hold period in 30-minute steps. The target time is when the car should
be ready; the hold starts at that time, not when the SoC is reached. For
example, `60% by 07:00 Mon–Thu and 08:00 Fri, held for two hours` releases the
floor at 09:00 and 10:00 respectively. A hold that crosses midnight shows the
next-day marker. Events can be enabled, edited or deleted individually, and
the whole schedule can be paused through a date. A scheduled target is
completed automatically at the end of its hold even if the SoC was not
reached, so a forgotten target cannot hold the car indefinitely. A manual
one-off target takes precedence over the schedule, and cancelling a scheduled
occurrence suppresses just that occurrence. The schedule persists in
`data/state/ev_readiness_schedule.json`. The design decisions and edge cases
are recorded in [`reports/readiness/SCHEDULE.md`](reports/readiness/SCHEDULE.md).

##### Daily energy report (`/reports/daily`)

The **Energy Report →** link in the dashboard navigation opens one persistent
report per local day. It has 48 half-hour rows and works from the minimum
hardware: the grid CT clamp and the Wallbox. Every other configured, in-use
Shelly channel is recorded as a named in/out meter; nothing assumes solar, a
heat pump or a second battery.

Each row records:

- Grid **Imported** and **Exported** kWh.
- EVSE AC **Charged** and **Discharged** kWh.
- EV battery **DC In** and **Out** kWh, from `dc_voltage × dc_current`.
- Every other in-use channel as **In** / **Out** kWh, labelled from config.
- SoC at the start and end of the slot.
- Import and export prices, estimated import cost, export revenue and net
  cost.
- The controller's stored-energy saving, as a separate attribution.

Energy is integrated from instantaneous power, never from the Shelly
cumulative counters: a Wi-Fi recovery power-cycle resets those counters and
would book a large negative slot. An interval is split at a slot boundary, and
a gap longer than 300 s adds no energy and reduces coverage. Anything not
measured is `—`, never zero.

Prices are frozen into the slot when it closes, so a historical report never
recomputes with later rates. The estimate is for `IOCTGO + Agile Outgoing`:
import is 0p in a free-import session, otherwise the configured low/high band;
export is the day's Agile Outgoing rate. It excludes the standing charge, VAT
and supplier adjustments. The controller saving is not added to or subtracted
from the net cost: the actual import and export already include the
controller's behaviour, and summing the two would double-count.

One JSON file is written atomically per day to `data/reports/daily/`, with the
slot in progress flushed at most every five minutes and immediately when a
slot closes or a material change occurs. On restart the partial slot resumes
without bridging the downtime. A clock-change day still has 48 local
rows and is flagged: spring's missing hour has no coverage, and autumn's
repeated hour lands in the same two rows. Daily totals remain correct because
they sum measured energy.

The same data is available as JSON at
`/api/reports/daily/YYYY-MM-DD` and as a CSV download at
`/reports/daily/YYYY-MM-DD.csv`. Today's page refreshes once a minute;
historical pages are static.

The Agile rate cache lives in `data/state/agile_rates/YYYY-MM-DD.json`. The
tariff and the report share one fetch/parse implementation, so the report can
still price a slot while the tariff is stopped. If the cache is absent, the
report fetches the day once and writes it.

##### Load-profile and forecast-accuracy report (`/reports/load-profile`)

The **Load profile** link in the energy-report navigation opens the rolling
grid-load report. It compares the persistence forecast that would have been
available on the previous day with the actual distribution recorded on the
selected day:

- a p10/p50/p90 fan chart for the selected series, with the actual band and
  median overlaid and an axis spanning the rounded minimum-to-maximum range,
  including negative solar/export values;
- a 48-slot × 14-day heatmap of median load, blue for positive and green for
  negative values;
- forecast MAE, bias and p90 coverage;
- the forecast history depth and the number of matched slots;
- a per-slot table and CSV download;
- cached Open-Meteo temperature and irradiance, fetched automatically when
  weather is configured.

The series selector includes the derived `house` series (grid minus Wallbox
AC), the grid and EVSE channels, the battery DC channel, and every named
in-use CT clamp. The report reads the sparse histograms under
`data/state/load_profile/`; it does not interpolate missing data or treat a
blank slot as zero.

##### Shadow DP and SoC estimation

While the heuristic still executes every command, the tariff also runs the
dynamic-programming planner as an observer. It runs at most once per half-hour
slot, and again within a slot only if the reported SoC moves by more than 3%.
It never actuates the Wallbox, so a bug in the planner cannot affect the car
or the house. Each run records the horizon it saw, its chosen actions, the
estimated and reported SoC, the cost and whether the target was reachable.

The plan credits energy left in the pack at the end of the horizon at the
cheap replacement cost per DC kWh plus the policy margin. Without that
continuation value the planner has no reason to fill the last cheap slots,
because energy still in the pack after the final slot looks free. The credit
only chooses the terminal state; the reported `total_cost_p` remains the real
grid cost. The value is recorded as
`terminal_energy_value_p_per_kwh` in each run's planner parameters.

The SoC estimate is continuous: the estimator integrates measured Wallbox AC
power through the current-dependent efficiency model, then applies a capped
Kalman correction when the Wallbox reports a new integer percentage. The
2–3% steps in those reports therefore do not cause the estimate to jump.

An unplug clears the estimate: the car may be driven while away, so the
pre-trip value cannot seed the next plan. A confirmed reconnect re-anchors to
the freshest raw/valid report instead of waiting for the Kalman correction to
walk down from the old value. A reported jump of 10 percentage points or more
while connected is treated the same way, because that is a real pack state
change rather than filter noise. Repeated unchanged reports still feed the
filter while it is catching up, then revert to freshness tracking only. The
estimate and last reported SoC are saved at shutdown and restored when the
controller comes back within 60 seconds for the same vehicle/capacity; a
longer outage or vehicle/capacity change discards them and the first valid
report seeds the filter instead.

##### Learning mode

**Learning mode** is the user-facing name for the dynamic-programming
planner. The DP policy and DP backtest reports are its technical views.

`learning.mode` has four values:

```yaml
learning:
  mode: preview
  hybrid_discharge: off
```

- `preview` (default) — **Heuristic**: the heuristic stays in control while
  Learning mode records plans, SoC estimates and decisions;
- `control_hist` — **Learn history**: DP control using the recorded grid-load
  profile;
- `control_comp` — **Learn forecast**: DP control using the weather-driven
  component forecast;
- `off` — heuristic-only use: stop the planner and its observer history.

The dashboard has a three-button selector — **HEURISTIC**, **LEARN HISTORY**
and **LEARN FORECAST** — and persists the choice in `learning.mode`.
`control` is accepted as an alias for `control_hist`. A DP plan is re-solved
only when its inputs change or the recorded plan no longer covers the current
slot; a new half-hour slot or a different SoC is served by the policy surface
lookup instead of solving the same horizon again. Triggers are: the first
plan; a learning or hybrid-mode change; fetched import or export rates that
actually changed; a changed component model or weather forecast when the
component forecast is in use (Learn forecast or its preview); an enabled
free-import, grid-support or EV-away session added, removed, toggled or
changed; an EV readiness target declared, replaced, completed or cancelled;
vehicle departure/return; and the DP solver version changing
(`SOLVER_VERSION` differs from the recorded run). Control sessions remain
overrides and do not cause a DP solve. Large SoC jumps re-anchor the estimate
only; the policy lookup uses the new SoC without re-solving. While a new DP
plan is being computed, the previous plan is retained for the current slot, so
the controller does not briefly drop to the heuristic or release and re-arm
OCPP at a slot boundary. If the plan has no action for the current slot, that
slot falls back to the heuristic and the dashboard says `heuristic fallback`.

A control plan is based on the load distribution it was given, so a one-off
shower or solar burst can be missing from it. When the plan says `idle` but the
live measurement shows a spike, a temporary override can cover it:

- a house-load spike above the Wallbox minimum is discharged when the import
  avoided now is worth more than the **worst remaining planned export** value.
  A load spike spends the marginal stored energy, which comes first from the
  worst-priced planned export slot, not the best one;
- a solar surplus above the solar charge floor is charged.

The override is recomputed every control cycle, so the controller returns to
the DP plan as soon as the spike ends. It is shown in the dashboard preview as
`Live: …` rather than being silently folded into the plan.

The load-spike half of the override can be switched off with the dashboard's
**Idle load override** toggle, persisted as
`control.live_load_spike_override`. The solar-spike override is independent,
so turning the load override off still allows a live solar surplus to be
absorbed.

`learning.hybrid_discharge` is an opt-in feature, default `off`.
`aggressive` adds unconditional floor-plus-follow discharge arcs for the fixed
currents selected by the baseline plan, plus neighbours and a small fallback
set. The planner first plans normally, then re-plans with those floors. The
floor always discharges and the current follows the house load above it with
the +0.5A aggressive bias; there is no activation gate. The actuator stays in
`LOAD_FOLLOW_DISCHARGE` with the floor as its minimum and the Wallbox maximum
as its ceiling, using an always-on negative activation threshold so it keeps
discharging at least the floor even during solar export and raises the current
continuously as positive house import rises above the floor. A floor at the
discharge limit is pruned because it has no follow headroom.

A paired 732-case SoC-aware replay on production history found the
unconditional variant clearly better than the old conditional gate: 283.5p net
saving versus 157.5p, 43 losing cases versus 78, and a worst case of −4.3p
versus −10.8p. An all-floors experiment, which added a follow arc at every
integer current below the maximum, was worse (175.4p net, 73 losing cases), so
the baseline-selected floor set is retained.

Follow actions use the DP's modelled minimum current as the floor but the
Wallbox maximum as the ceiling. The modelled maximum is not an actuator cap,
so a higher actual house load or solar surplus is still followed. Bidirectional
actions use the Wallbox minimum in both directions and the DP's gate; the
dashboard label reads `solar from +3A house cons from YW (~ZA)`. The charge
range starts at the Wallbox minimum and follows the surplus up to the Wallbox
maximum; the discharge side starts at the gate. When the gate is at or below
the minimum output, the label shows the discharge floor instead — `house cons
≥3A` — rather than a misleading `0W (~0A)`.
The conservative gate is the minimum discharge current (3A) converted at the
measured grid voltage: about 720W at 240V and 690W at 230V. Aggressive
load-following is an economic power break-even, also evaluated at the measured
voltage. Solar charge activation follows the same rule: the charge-floor
current times the measured voltage, so a 3A floor starts at about 690W at
230V rather than a fixed 720W. The planner's internal load-to-current model
uses `wallbox.nominal_voltage` (default 240V; set 220V or 230V where that is
the served nominal), while live activation always uses the measured voltage.
A DP action that would discharge past the absolute floor or charge past the
cap falls back to the heuristic for that slot.

While the Heuristic mode is active, the dashboard also shows the action the
current plan would take, such as `Would: Charge 11A`,
`Would: Harvest solar >=4A` or `Would: Cover house aggr >=4A from 830W
(~3.5A)`. In a control mode the same line starts with `DP:` instead.
The heuristic's own dashboard line shows the **armed policy** — the solar
charge floor and the house gate — rather than the live “waiting for surplus”
state. That keeps it stable within a half-hour slot; the detailed answer still
says whether the live surplus has reached the floor. The line changes when the
plan is recomputed because an input changed — prices, forecast, energy session,
readiness target or an unplug/replug — or when the lookup for the new slot
selects a different action. It does not re-solve the horizon merely because a
new half-hour slot started. The DP policy surface is looked up for the current
estimated SoC. Heuristic is safe to leave on, but it does not actuate. In a
control mode the heuristic still runs as the observer, so the Explanation page
describes its decision; the dashboard line and the actuator follow the DP
action.

When the component model and a recent live weather snapshot are available,
the dashboard also shows a second preview action, for example:

```text
Would: Charge 11A · Component: Charge 12A
```

The first action uses the recorded load profile. The second uses the
weather-driven component forecast:

```text
baseload(slot) + heat_pump(temperature) − solar(irradiance)
```

The component preview is computed in memory only and is not written to the
planner history, so it does not replace the recorded-load baseline used by
the backtest. If the model or weather snapshot is missing or stale, the
component label is omitted and the recorded-load preview continues. Weather
is optional and never a control dependency.

The live preview prefers a model fitted on all recent data and falls back to
the backtest model. Write the live model separately:

```bash
python -m evse_controller.tools.evaluate_net_grid_forecast \
    --fit-all --model-name live_model.json \
    --weather data/analysis/weather_forecast_history.csv.gz \
    --kwp 4.7 --inverter-limit-kw 3.6 \
    --latitude 51.5 --longitude -3.2
```

The backtest keeps using `model.json`, whose holdout cutoff protects the
comparison from training leakage. `live_model.json` is fitted on every
available record and is the better input for the live preview. Re-run the
fit-all command as new measured days arrive; the preview reloads the file
when its modification time changes.

##### Automatic live model fit

The live model can be refitted once a day. In the config page, under
**Automatic live model fit**, enable it and set the earliest local hour,
minimum measured days and history window. It needs the array size and weather
geometry above.

The controller starts one low-priority worker per day after the configured
hour. The worker refreshes the Influx analysis export when InfluxDB is
enabled, or reads the daily report files when it is not, and refreshes the
historical forecast weather. It also refreshes the observed/reanalysis
weather archive (`data/analysis/weather_history.csv.gz`) through yesterday on
a best-effort basis for the diagnostics reports; an archive failure is
recorded on the job without discarding the previous file or blocking the
model fit. It fits on complete historic days only and atomically replaces
`live_model.json`. If there are fewer than the minimum
measured days, or the fit fails, the old model is kept and the job retries the
next day. The last job status and data source are shown on the config page,
and the job files are under `data/state/live_model_fit/`.

The no-InfluxDB path uses `data/reports/daily/YYYY-MM-DD.json`. It needs the
daily reports to include a solar series and a heat-pump series; the fit
matches their labels case-insensitively (`solar`, `heat`). The normal Shelly
channel labels already do this if the solar and heat-pump meters are
configured.

Each live fit also stores a small recent solar forecast correction in
`live_model.json`: for every half-hour slot it compares the fitted model's
replay with the measured solar output over the last 14 complete days and
stores a regularised multiplicative factor (clamped to 0.25–4.0). It uses only
the records already loaded for the fit — daily reports when InfluxDB is
disabled — and the local historical forecast weather archive, so it adds no
InfluxDB requirement. Older model files without the correction keep working;
the correction is reapplied automatically after each daily refit.

Every run records `solver_version` and `solver_mode`. Bump
`evse_controller.planner.version.SOLVER_VERSION` whenever a planner change can
alter the chosen action or its cost, even if the configuration is unchanged.
The policy and backtest pages show the version so a later regression can be
tied to the generation that produced it.

History is append-only JSONL, one file per local day, under
`data/state/planner_history/`:

- `YYYY-MM-DD.runs.jsonl` — one line per shadow plan;
- `YYYY-MM-DD.soc.jsonl` — one line per slot with the estimate, variance,
  reported value and innovation;
- `YYYY-MM-DD.decisions.jsonl` — the heuristic mode and the actual returned
  `ControlState`, written whenever either changes. The plan report shows the
  last decision in each slot and does not carry it into slots the controller
  has not reached yet.
- `YYYY-MM-DD.vehicle.jsonl` — disconnect and reconnect events. Each reconnect
  carries the reported or probed SoC, the SoC before the disconnect, the
  measured delta, the duration and whether the value was measured or timed
  out.

Completed history up to the day before yesterday is compressed with **xz
preset 6** to `YYYY-MM-DD.<kind>.jsonl.xz`. Yesterday and today stay plain
append-only so late events never race the archiver; the controller runs the
pass in a background thread at startup and once per local day. Reports and
replays transparently read either form (and merge a late plain append after an
archived day). To compress existing history immediately:

```bash
poetry run python -m evse_controller.tools.archive_planner_history
# Or inspect an archived day:
xz -dc data/state/planner_history/2026-12-15.runs.jsonl.xz | head
```

`--through YYYY-MM-DD` overrides the inclusive last day to compress.

Set `learning.mode` to `off` to stop both the preview plan and the estimator.
The class-level `ENABLE_SHADOW_PLANNER` remains as a test/instance override,
and tests disable it by default so a control test does not pay for a plan. The
plan-versus-actual report reads this history before the live control is
switched over.

The first plan of each day can also be replayed against the measured grid
load and frozen prices. This first-plan replay is a historical sanity check,
not a rolling simulation: it freezes the plan made at the start of the day,
so it does not capture later replans as the horizon and prices change. A
rolling re-solver is the next confidence step:

```bash
poetry run python -m evse_controller.tools.dp_backtest --days 30
poetry run python -m evse_controller.tools.dp_backtest \
    --start 2026-10-01 --end 2026-10-31 --json
```

The replay replaces the EVSE term with the plan's AC power, prices the
resulting grid flow at the recorded slot prices, and compares it with the
heuristic's actual net cost over the same slots. It also reports SoC MAE and
bias against the estimator and the match rate between planned and actual
charge/discharge/idle action. A positive delta means the DP plan would have
been cheaper on grid cost than what happened. The replay is first-order: it
does not re-solve battery constraints or model supplier rewards, and it is a
sanity check rather than a promise that the plan could have been executed
exactly.

The same result is on the **DP Backtest** page (`/reports/backtest`, with 7,
30 or 90-day windows, CSV and JSON). It appears only after Learning mode
preview has recorded at least one run.

##### Re-running the solver

The backtest page also has **Re-run solver** with two scopes:

- **First plan (fast)** — take the first recorded plan of each day, re-solve
  it with the current planner parameters, and price it against the same
  measured day.
- **Rolling, every slot (slower)** — re-solve at each slot, using the latest
  recorded plan available at that time and carrying the SoC forward.

The baseline can be the **first plan** or the **plan in force** at each slot.
Rolling can use either a **simulated closed-loop SoC** or the **recorded SoC
estimate** at each slot. The latter isolates policy decisions from simulated
SoC drift.

The **Load input** selector keeps the recorded load profile by default. Choosing
**Component forecast** replaces the re-solved run's load inputs with:

```text
net_grid = baseload(slot) + heat_pump(T) − solar(GTI)
```

using the fitted component model and the historical forecast weather. The
baseline always keeps the recorded load, so the A/B comparison shows whether
the better forecast changes decisions. Generate the model and weather files
with:

```bash
python -m evse_controller.tools.fetch_weather_history \
    --source historical-forecast --days 365 \
    --output data/analysis/weather_forecast_history.csv.gz
python -m evse_controller.tools.evaluate_net_grid_forecast \
    --weather data/analysis/weather_forecast_history.csv.gz \
    --kwp 4.7 --inverter-limit-kw 3.6 \
    --latitude 51.5 --longitude -3.2 --test-days 60
```

The default paths are `data/analysis/net_grid_model/model.json` and
`data/analysis/weather_forecast_history.csv.gz`. Use a model whose training
cutoff is before the backtest window; the default 60-day holdout leaves the
most recent 30-day backtest out of training. The job refuses a window whose
first day with recorded runs is on or before the model's recorded
`training_end`, so a component comparison cannot silently score days the
model was fitted on. Empty leading days in the requested window are skipped
and do not trigger that check. A day with missing forecast weather is skipped
and listed on the A/B page; it is never filled with a synthetic zero. Refresh
the weather file through the current day before running (without `--end`,
`--days` stops at yesterday):

```bash
python -m evse_controller.tools.fetch_weather_history \
    --source historical-forecast --days 365 --end "$(date +%F)" \
    --output data/analysis/weather_forecast_history.csv.gz
```

Both are A/B tests of the solver generation, not replacements for the recorded
history. Vehicle disconnect and reconnect events are recorded with the
reported SoC; a rolling re-solve leaves fully disconnected slots idle and
applies the measured reconnect SoC change, clamped to the 10–97% vehicle
range. The A/B summary separates **baseline versus heuristic**, **re-solved
versus heuristic** and **solver improvement**, so the two kinds of saving are
not accidentally added together. The lower historical table remains the
recorded first-plan reference.

The A/B page also shows the **planned end-of-day SoC** for the baseline and
re-solved plans, plus a **terminal-value adjustment**. The raw improvement is
grid cost only; the SoC-adjusted improvement adds the value of the difference
in stored energy at the end of the day, using the planner's configured
capacity and terminal energy value. This matters when one plan ends the day
with more energy than the other: the plan that bought that energy can look
more expensive on grid cost alone.

The job runs in a separate low-priority worker process, so a long re-solve
cannot delay the control loop. One job runs at a time. Progress and results
are written under:

```text
data/state/backtest_jobs/<job_id>/
    job.json       # status, progress, solver version and parameters
    days.jsonl     # baseline and re-solved result for each day
    summary.json   # aggregate comparison
```

The page polls the job status and reloads with an A/B table when it completes.
Recorded planner history is never overwritten. The job id includes the solver
version, so future solver generations can be compared directly. The jobs
table shows the scope, baseline, rolling SoC source and load input for every
run, and the panel has a collapsible explanation of what each setting means.

For timing: one full 48-slot plan is roughly 0.6 s on the development machine,
and production is currently around 1 s per day for a first-plan re-solve.
First-plan is therefore tens of seconds for 30 days and a minute or two for
90 days. Rolling re-plans every slot: roughly 15–30 s per day on the
development machine, or about 10–20 minutes for 30 days and 30–60 minutes for
90 days, with slower production hardware taking longer. Both scopes use the
same background job framework.

##### DP policy map (`/reports/policy`)

The **DP Policy** link replays a recorded Learning mode preview run and shows
the optimal action for every half-hour slot and every SoC state:

- **X axis:** slot time; **Y axis:** SoC from the protection floor to the
  charge cap.
- **Colour:** charge, idle, discharge, free-import charge, grid-support
  discharge or EV-away idle. Shade shows the commanded current.
- **Overlays:** import/export price strip, session strip, faint horizontal
  guides at every labelled SoC (also labelled on the right edge, so they stay
  readable when scrolled), target/floor/cap lines, the run's planned SoC path
  and the estimated SoC that actually happened.
- **Readiness targets:** when the run contains a readiness target, the map is
  rebuilt in two phases at the ready-by slot. Before it the target is a
  terminal target; after it the target is a one-way surety threshold and
  discharge floor. This keeps the heatmap consistent with the recorded plan
  instead of treating the readiness deadline as the end of the whole horizon.
- **Views:** Mode, Decision margin (how much better the chosen mode is than
  the next-best mode), and Current.
- **Resolution:** 1% by default, 0.5% for boundary inspection, with the same
  zoom control as the other charts. SoC labels are every 10% at 1% and every
  5% at 0.5%.
- **Currents:** only commandable integer amps are evaluated: idle at 0 A,
  charge at the configured minimum up to the charge limit, and discharge at
  the configured minimum up to the discharge limit. A non-derated Wallbox
  therefore uses 3–32 A and −3 to −32 A; a derated one uses its own limits.
- **Near ties:** cells within 1p of the next-best mode are hatched. Their exact
  current is not economically meaningful; a small forecast change can flip it.
- **Load forecast:** if the run had no grid-load profile, the page says so
  prominently. Forecasts use measured days only, up to 28 days; missing days
  are not filled with zero or a base-load prior. A short window is shown as
  low confidence through its measured-day count, not as a lower or higher
  load. The DP plans from the net grid-load series (`grid − Wallbox`), whose
  stored key remains `house` for compatibility. Negative values are kept as
  export rather than clipped, so observed solar surplus is visible to the
  follow arcs. The policy page still labels historical runs that used the old
  blended or prior input.
- **Direction uncertainty:** a slot that has never seen surplus (or never seen
  house import above the follow gate) still gets a small synthetic hedge
  sample, weighted as half a pseudo-day (`0.5 / (measured_days + 1)`) and
  split between the missing directions. The hedge keeps a bidirectional arc
  available without assuming the event is certain; the policy page shows the
  assumed weight. It is only added in daylight when solar is configured, and
  never in forced or supplier-session slots.
- **Abandoned extreme-tail hedge:** an experiment added two 0.1% synthetic
  peak-import and lower-tail samples to distinguish fixed from follow arcs at
  load extremes. It was not merged: the 22-day replay gave −7.87p net
  (3 better / 5 worse) and tail-weight sensitivity was noisy. Follow-first
  discharge then removed intermediate fixed arcs from live control, removing
  the original motivation. Details are retained in
  [`reports/dp/TAIL_HEDGE.md`](reports/dp/TAIL_HEDGE.md).
- **Follow modes:** where the heuristic's economic gate is available, the map
  can choose *follow house conservative*, *follow house aggressive*, *follow
  bidirectional conservative/aggressive* or *follow solar*. Fixed
  charge arcs remain available; fixed discharge arcs remain available at
  maximum current and in non-aggressive modes, while aggressive follow-first
  mode removes intermediate fixed discharge currents so floor-follow does not
  compete with near-tied fixed currents. A feasible bidirectional arc replaces the corresponding
  one-direction follows; the one-direction arcs return only when the
  bidirectional arc cannot reach that SoC's floor or cap. The selected slot
  shows the conservative and aggressive house-import gates and floors.
  Follow-house and follow-solar options show the current at which support
  starts (for example `≥3 A`), because the live loop varies with the measured
  load up to the Wallbox limit. Bidirectional follows still show their signed
  charge/discharge range.

Below the map, the selected slot is collapsed into contiguous SoC bands, and
a selected cell lists every feasible action with its immediate cost, future
cost, total energy cost, ranking score and margin over the best action. The
"Why this action?" box explains the chosen mode from the slot price, load,
session and target.

The policy is computed from the run's recorded inputs, not today's forecast,
and from the planner parameters stored with the run. Runs recorded before
parameter capture show a banner: they are replayed with the current efficiency
model and limits, so they can differ from the stored plan. New runs store the
model table, capacity, step, current limits, floors and target.

For today the page defaults to the latest run; for a past day it defaults to
the first run of that day. The run selector allows any recorded run to be
inspected.

The shadow planner defaults to the finest 0.1% SoC grid (1001 states per
slot) and can be configured to 0.25% (401 states), 0.5% (201 states) or 1%
(101 states) via `planner.soc_step_percent` for faster solves. The policy
report displays 1% and 0.5% resolutions. Integer currents still round to the
SoC step; the deduplication keeps the cheapest current for a given step, so
coarser grids trade control granularity for solve speed and can introduce
rounding-created adjacent fixed action pairs. Coarser transitions can also
accumulate stored-energy rounding drift over a long horizon. Near-ties are
marked.

The policy action space now includes fixed half-hour currents plus follow
modes. Each fixed arc is scored using the **expected grid cost over the slot's
grid-load histogram**, not just the median. The sparse 25 W histogram is
passed through unchanged: every non-empty bin is one time-weighted sample at
its bin centre, with no grouping cap. The follow arcs apply a per-sample
rule: follow-house discharges to cover positive grid load above the
heuristic's conservative/aggressive activation gate; follow-solar charges from
negative net load (surplus). A bidirectional follow arc applies both rules to
the same samples: charge when a sample has surplus, discharge when it reaches
the gate, otherwise idle. It is one expected transition, not a charge×discharge
current-pair search, so the algorithm stays linear in the number of arcs and
samples. The DP still keeps only the SoC state; load is exogenous, so these are
additional arcs, not additional dimensions.

A bidirectional arc is offered when the slot has both a usable surplus and at
least one sample that reaches the relevant house-follow gate. When one
direction has never been observed, a small hedge sample supplies it (see
**Direction uncertainty** above), so the arc can still be chosen as a priced
hedge. The conservative and aggressive variants use their own gate and floor.
When a bidirectional arc is feasible from a given SoC it suppresses the
matching one-direction arc (solar, conservative house or aggressive house);
that one-direction arc remains available at SoCs where its bidirectional
counterpart cannot be applied.

A **discharge follow** (hybrid) arc is an unconditional floor plus follow: the
floor always discharges, and the current follows the house load above it. It
has no activation gate. Follow arcs are generated from the fixed discharge
currents selected by a baseline discovery pass, plus neighbours and the
fallback set; that candidate set is shared across the horizon. It is not
generated for every integer current — the all-floors experiment was worse
because the extra arcs added poor options, and a per-slot candidate set was
much cheaper but gave up most of the saving. A floor at the slot's discharge
limit has no follow headroom, so it is pruned: the fixed discharge arc already
represents exactly the same action.

In aggressive hybrid mode, the final live plan removes intermediate fixed
discharge currents and keeps only the maximum fixed discharge alongside the
follow arcs. This makes floor-plus-follow the normal discharge action while
retaining fixed maximum discharge for export and grid-support cases. The
baseline discovery pass still uses the fixed arcs to choose candidate floors,
but those intermediate fixed arcs are not offered to live control.

The **live heuristic gate** uses the worst remaining planned export. The
heuristic re-plans every 20 seconds, so the current action consumes far less
than one export slot and only needs to beat that worst slot.

The **DP follow gates** use the energy-weighted marginal planned export,
because their actions are half-hour slots: a larger action can consume more
than the worst slot, so the gate reaches the next one. The current action's
energy demand consumes the planned export slots from worst price upward; the
gate is the first integer current whose net gain beats that marginal slot, and
its power equivalent is the house load at which the Wallbox would choose that
current. The conservative mode uses the same marginal for its floor output;
the aggressive mode scans integer currents and their measured efficiency. If
no current clears it, that follow arc is omitted for the slot.

For a dynamic-export tariff, the moving horizon runs to the last **contiguous
slot with a published export price**. When today's series reaches midnight and
tomorrow's prices have been published, the horizon continues across midnight
to the end of tomorrow's published series. Unknown future export prices are
never treated as 0p. Fixed-export tariffs still plan to the end of the local
day. The policy page shows the horizon end, marks the day boundary, and says
whether the horizon was limited by export prices.

Agile Outgoing now fetches and stores both today's and tomorrow's series.
Agile publishes 46 or 48 slots per day: a 46-slot day ends at 23:00 and a
48-slot day ends at 23:30. The planner uses the last contiguous published
slot, so tomorrow's surface normally ends at 22:30–23:00 on a 46-slot day.

The shadow DP has **no fixed end-of-day SoC target**. It optimises the priced
horizon within the configured limits:

- protection floor (hard),
- discretionary discharge floor (buffer) for ordinary fixed discharge and
  the follow modes,
- the hard protection floor for supplier grid-support sessions,
- charge cap and current limits.

The old 50% target is gone from the shadow planner; the live heuristic still
uses its own target until the DP takes over. Because the horizon extends into
tomorrow once prices arrive, later value is considered without inventing a
fixed SoC target. A carry-over value beyond the last published price remains a
separate decision.

##### Plan-versus-actual report (`/reports/plan`)

The **Plan vs Actual** link opens the report that joins the three histories
for a day:

- the shadow plan in force for each half-hour slot, and its planned SoC;
- the continuous SoC estimate and the Wallbox's reported SoC;
- the heuristic mode that was actually running;
- actual EVSE charged and discharged energy, prices and session;
- the planner's slot cost beside the measured net cost.

It shows SoC MAE, bias and worst error over the slots where a plan and an
estimate both exist, how many plan runs there were, the forecast depth, and
planned versus actual energy. The SoC chart draws the planned trajectory in
blue, the estimate in green and the coarse Wallbox reports as an orange dashed
line.

A **Plan basis** selector chooses which recorded plan is compared with the
day:

- **Latest in force** (default) — the latest controlling plan run that had
  started by each slot;
- **Midnight run** — the first controlling run of the day, with a labelled
  fallback if there was no slot-0 run.

The **Live action** and **Live A** columns come from the compact
`planner_history/YYYY-MM-DD.live.jsonl` history. The controller records a line
when the selected DP action changes (or a new slot begins), showing the policy
action actually commanded to the actuator rather than the recorded run path.
The **Measured A** column comes from the daily report's per-slot EVSE AC
current summary: signed time-weighted average for the slot and, in brackets,
the peak magnitude observed. Commanded action, live action and measured
current are deliberately separate so actuator tracking can be judged against
what the car/Wallbox actually drew. CSV is available at
`/reports/plan/YYYY-MM-DD.csv` and JSON at `/api/reports/plan/YYYY-MM-DD`;
both accept `?basis=latest|midnight`.

The DP and actual net costs both include the house load and are from different
sources (forecast versus measured), so treat the cost cards as a sanity check,
not as an exact saving.

##### Value and battery-health report (`/reports/value`)

The **Battery Value** link aggregates the daily energy reports over 7, 30 or 90
days. It shows measured battery throughput and health rather than a second
ledger:

- equivalent full cycles, defined as
  `(DC in + DC out) / (2 × current vehicle reference capacity)`;
- measured charge efficiency (`DC in ÷ AC charged`), discharge efficiency
  (`AC discharged ÷ DC out`) and their round trip;
- daily SoC range and end-of-day SoC;
- EVSE AC and battery DC energy, grid import/export and average daily SoC span;
- import cost, export revenue, net grid cost and the controller's own saving;
- saving per equivalent full cycle.

The charts show the daily SoC band, equivalent cycles and daily money. The
table links each day back to its energy report. CSV is at
`/reports/value.csv?days=30` and JSON at `/api/reports/value?days=30`. Missing
measurements stay blank: efficiency is not inferred from a missing counter,
and a day with no throughput contributes no cycles.

##### Component energy and weather (`/reports/component`)

The **Components** link opens a per-series view for any configured energy
channel: a solar CT clamp, a heat-pump meter, the grid, the Wallbox or the
battery DC channel. It shows:

- half-hour energy in and out for the selected series, as bars around zero;
- the day's totals, net flow and measurement coverage;
- a 14-day history of the same series;
- all 48 slots with prices, session, temperature and irradiance;
- the cached Open-Meteo temperature line and tilted-irradiance bars when
  weather is configured and a cached snapshot covers the day.

The series picker uses the labels and direction words stored with the day, so
a solar meter can read “Generated” rather than “Out”. Weather is never fetched
on page load: the report shows the cache and leaves the panel blank when it
does not cover the day. CSV is at
`/reports/component/YYYY-MM-DD.csv?series=...` and JSON at
`/api/reports/component/YYYY-MM-DD?series=...`.

##### Export performance (`/reports/export`)

The **Export** link asks not just how much was exported, but whether it was
sold well. Over 7, 30 or 90 days it compares measured export revenue with:

- the achieved energy-weighted price;
- each day's simple average export price;
- each day's best price and the best slot in the window;
- the share of export energy that landed in the day's top price quartile;
- export at zero or negative prices;
- a capacity-limited perfect-foresight ceiling: the same exported energy moved
  into the highest-priced slots, capped at the day's largest half-hour export.

The ceiling is hindsight, not a plan. The difference between it and actual
revenue is useful for finding days when the controller exported into a weak
part of the curve, but it is not achievable in advance. CSV is at
`/reports/export.csv?days=30` and JSON at `/api/reports/export?days=30`.

##### Data-quality report (`/reports/data-quality`)

The **Data Quality** link checks the inputs behind the other reports and the
shadow planner over 7, 30 or 90 days:

- daily report presence and measured, grid, priced and SoC slot coverage;
- whether a load-profile file exists for the day;
- whether a shadow plan, SoC samples and heuristic decisions were recorded;
- clock-change days;
- weather-cache presence, age and cached hours.

A completed day is **good** only when all 48 slots have measured data, a grid
reading and a frozen price; otherwise it is **partial** or **missing**. Today
is displayed but not scored. Missing measurements are never counted as zero,
so a broken day cannot look like a cheap day. CSV is at
`/reports/data-quality.csv?days=30` and JSON at
`/api/reports/data-quality?days=30`.

##### Battery telemetry (`/reports/battery-telemetry`)

The **Battery telemetry** page is a passive calibration view. It records the
reported SoC, the DC energy flowing into or out of the pack, the commanded
current setpoint and the measured AC/DC power. Nothing on this page changes a
control decision.

The page is filtered to the active vehicle profile's timeline, so earlier
vehicles' telemetry is retained on disk but hidden from the current report.
A capacity card shows the active profile's effective capacity alongside a
robust charge-session estimate: contiguous same-direction charge transitions
are grouped so paired 1%/2% BMS reporting steps cancel, and the
SoC-point-weighted median session slope is reported in kWh. Raw discharge
slopes are not used because they include the vehicle's auxiliary load.

Two tables are built from the local daily JSONL files:

- **Energy per one-point SoC step** — the mean measured DC energy for a 1%
  charge or discharge step, with sample count and standard deviation. This is
  intended to replace the planner's linear fraction of pack capacity once
  enough data has accumulated. Only directly observed adjacent transitions are
  used. Multi-point jumps remain in the raw log for later capacity analysis
  but are not split into invented intermediate rows. The first transition
  after connection/reconnection or a telemetry gap is marked and excluded, as
  is the first transition after a true charge/discharge direction change;
  intervals with mixed direction are discarded. A SoC change while charging
  or discharging was dormant is marked and excluded, and arms exclusion of
  the next transition regardless of direction. The raw transition still
  records the exclusion reason.
- **Power by SoC and current setpoint** — a time-weighted mean AC power in
  each SoC/current cell, plus DC power and efficiency in the hover text. The
  first 30 seconds of each charge or discharge run are ignored so the Wallbox
  startup knee and state transitions do not contaminate the average. A change
  of current setpoint or direction starts a new run; a SoC change starts a new
  segment without restarting the settling delay. A separate summary by current
  setpoint makes it easier to spot a sustained fall in power at a familiar
  current, which is the pattern expected from thermal throttling.

Data lives under `data/state/battery_telemetry/` as one
`.power_segments.jsonl` and one `.soc_steps.jsonl` file per local day. InfluxDB
is not required. There is no temperature sensor in the controller, so
throttling must currently be inferred from power loss rather than measured
directly.

#### Logging Section
- `file_level`: Logging level for file output (DEBUG, INFO, WARNING, ERROR, CRITICAL)
- `console_level`: Logging level for console output (DEBUG, INFO, WARNING, ERROR, CRITICAL)
- `directory`: Directory for log files
- `file_prefix`: Prefix for log filenames
- `max_bytes`: Maximum size of each log file in bytes (default: 10MB)
- `backup_count`: Number of backup log files to keep

## Data Backup

### InfluxDB Data Export
The `export_influxdb.py` script creates daily exports of your InfluxDB data in both CSV and JSON formats, automatically compressed using gzip for efficient storage.

Usage:
```bash
# Export a specific date
python src/evse_controller/tools/export_influxdb.py 2024-01-15

# Export a date range
python src/evse_controller/tools/export_influxdb.py 2024-01-01 2024-01-31

# Export yesterday's data (default behavior)
python src/evse_controller/tools/export_influxdb.py
```

Exports are saved to `data/backup/influxdb/` as gzip-compressed files:
- `powerlog_YYYYMMDD.csv.gz`: CSV format (gzipped)
- `powerlog_YYYYMMDD.json.gz`: JSON format (gzipped)

The compressed files can be read directly by pandas or decompressed using standard tools like `gunzip` or `zcat`.

### Automated Daily Backups
To automatically export each day's data, add this to your crontab:

```bash
# Edit your crontab
crontab -e

# Add this line to run at 1:00 AM daily
0 1 * * * cd /path/to/evse-controller && .venv/bin/python src/evse_controller/tools/export_influxdb.py
```

The script is idempotent - it only exports dates that haven't been backed up yet, making it safe to run multiple times.

### Analysis Export

For research rather than backup, `export_influxdb_range.py` extracts a
selected date range and field set as one tidy long CSV:

```bash
# Discover the field names in the configured bucket
python -m evse_controller.tools.export_influxdb_range --list-fields

# Five-minute means for a year
python -m evse_controller.tools.export_influxdb_range \
    --start 2026-01-01 --end 2027-01-01 \
    --resolution 5m --output data/analysis/influx_2026.csv.gz

# Raw samples for a short investigation
python -m evse_controller.tools.export_influxdb_range \
    --start 2026-11-01 --end 2026-11-08 \
    --fields solar,heat_pump,grid,evse \
    --resolution raw --batch-days 1
```

The output columns are `timestamp,series,value`, so the file can be joined
directly with weather, daily-report or load-profile data. Timestamps are
written in local time with an explicit offset; use `--timezone Europe/London`
for a reproducible zone. Configuration follows the same precedence as
`analyse_efficiency.py`: CLI flags, then `INFLUXDB_*` environment variables,
then the `influxdb` section of `data/config/config.yaml`. The tool uses the
configured bucket and measurement, supports `--resolution raw` or an
`aggregateWindow` duration such as `5m`, `30m` or `1h`, and pages long ranges
with `--batch-days`. It does not require pandas.

This tool is optional and only useful when InfluxDB logging is enabled. The
daily backup script above remains the right choice for long-term backups; the
range exporter is for analysis and weather-correlation work.

### Weather-component audit

Once the InfluxDB and historical-weather CSVs are in `data/analysis`, run:

```bash
python -m evse_controller.tools.analyse_weather_components \
    --latitude 51.5 --longitude -3.2 \
    --output-dir data/analysis/weather_component_audit
```

It aligns both exports in UTC, aggregates the five-minute energy data to
hourly means, and writes:

- `summary.json` — coverage, correlations and counts;
- `solar_by_month_hour.csv` — solar ratio by month and local clock hour;
- `solar_by_sun_position.csv` — solar ratio by actual sun elevation/azimuth;
- `solar_by_gti.csv` — solar output by tilted-irradiance bin, exposing inverter
  clipping;
- `heatpump_by_temperature.csv` — heat-pump power by outdoor-temperature bin;
- `heatpump_daily.csv` — daily heat-pump kWh versus daily mean temperature.

Pass `--inverter-limit-kw` to record the AC limit in the summary and count
hours at or above it. The GTI table shows the plateau directly even when the
measured maximum is slightly below the nominal limit.

The sun-position table uses the NOAA solar equations, including the equation
of time, so the shading analysis follows the sun rather than the clock. The
tool uses the configured weather geometry by default; pass `--latitude` and
`--longitude` when running against a copied dataset without that config.

To fit and evaluate the capped solar model:

```bash
python -m evse_controller.tools.fit_solar_forecast \
    --kwp 4.7 --inverter-limit-kw 3.6 \
    --latitude 51.5 --longitude -3.2 \
    --test-days 60
```

The model is:

```text
P_dc = kWp × GTI/1000 × performance_ratio × shade(elevation, azimuth)
P_ac = min(P_dc, inverter_limit)
```

The performance ratio is fitted from high-irradiance, unclipped samples, and
the shading mask is learned from the installation's own measurements by sun
position. The last `--test-days` are held out for evaluation. Outputs are
written under `data/analysis/solar_model/`: `model.json`, `evaluation.csv` and
`summary.json`. The standalone model is the forecast-quality stage; its solar
component is embedded in the combined net-grid model below, which Learn
forecast uses for DP control.

To fit and evaluate the heat-pump model:

```bash
python -m evse_controller.tools.fit_heatpump_forecast \
    --test-days 60 --output-dir data/analysis/heatpump_model
```

It learns a per-slot daily profile plus a temperature response within each
slot. The slot profile captures regular hot-water cycles and thermostat
behaviour; temperature bins capture weather compensation and cold-day
running. Sparse temperature bins fall back to the slot profile, and P50/P90
are both stored. Outputs are `model.json`, `evaluation.csv` and `summary.json`
under `data/analysis/heatpump_model/`.

To research temperature-filtered heat-pump power histograms and scheduled
water heating (offline only):

```bash
python -m evse_controller.tools.heatpump_histogram_research \
    --influx data/analysis/influx_analysis.csv.gz \
    --weather data/analysis/weather_history.csv.gz \
    --forecast-weather data/analysis/weather_forecast_history.csv.gz \
    --dhw-window 23:40-00:10 \
    --legionella-window "Fri 00:00-00:30" \
    --test-days 60 --window-days 365 \
    --bandwidths 1.0,1.5 --recency-mode uniform
```

It aligns the exported Influx CSV with observed or historical-forecast
weather and classifies each sample as weekly legionella, daily DHW or space
heating using repeatable `--dhw-window` (daily `HH:MM-HH:MM`) and
`--legionella-window` (`Mon HH:MM-HH:MM`) options; windows may cross midnight
and use the start weekday for the weekly cycle. Where windows overlap, the
weekly legionella class takes precedence over daily DHW. A half-hour slot
straddling a schedule boundary mixes the regime-specific historical
distributions in proportion to its share of each regime. For each held-out day it
compares the current slot/temperature-bin model with a recency- or
temperature-weighted mixture of historical power histograms, defaulting to the
25 W bins used by load profiles. Distribution metrics are primary: CRPS,
pinball loss at P10/P50/P90, 80% interval coverage, active-power probability
error (`>=100 W`), and an unconditioned slot-histogram baseline for space
heating. The space-heating kernel can optionally add the mean outdoor
temperature over preceding hours (`--trailing-hours 24`,
`--trailing-bandwidth-c 2.0`) as a thermal-inertia feature; recency weighting
also supports an exponential half-life (`--recency-mode exp
--recency-half-life-days 120`). Optional solar-gain conditioning is available
with `--solar-series ghi_wm2` and `--solar-hours`/`--solar-bandwidth-wm2`.
Causal walk-forward window selection can be tested with
`--adaptive-window-days 28,90,180,365 --adaptive-selection-days 28`: each
test day uses the history window with the lowest CRPS over the preceding
selection days and writes `adaptive_metrics.csv` and `adaptive_choices.csv`.
`--adaptive-min-hold-days`, `--adaptive-switch-margin` and
`--adaptive-weighting soft --adaptive-blend-temperature` are available for
experiments with switching hysteresis or soft blends of window histograms.
Causal active-probability recalibration is available with
`--adaptive-calibration-scope global|slot` and `--adaptive-calibration-days`:
it adjusts active-bin mass using validation-period active bias without
changing the conditioning features. Metrics include signed
`active_probability_bias`, below/above 80%-interval miss rates, CRPS,
pinball loss and interval coverage.
Mean/median MAE and bias remain reference
diagnostics against the current scalar P50 model. Outputs
`metrics.csv`, `schedule_by_weekday.csv`,
`schedule_by_hour.csv` and `summary.json` under
`data/analysis/heatpump_histogram_research/`. This does not change live
forecasting.

To compare the combined component forecast with net-grid persistence:

```bash
python -m evse_controller.tools.evaluate_net_grid_forecast \
    --kwp 4.7 --inverter-limit-kw 3.6 \
    --latitude 51.5 --longitude -3.2 \
    --test-days 60
```

It fits the baseload profile, solar model and heat-pump model on the training
period, then forecasts:

```text
net_grid = baseload(slot) + heat_pump(T) − solar(GTI)
```

and compares it with the per-slot median net grid. Outputs are
`model.json`, `evaluation.csv` and `summary.json` under
`data/analysis/net_grid_model/`.

The comparison should use `data/analysis/weather_forecast_history.csv.gz`,
not the reanalysis archive, for a realistic forecast-skill test. Against the
historical forecast weather, the component forecast beat slot persistence in
all four seasonal holdouts (last 60 days each):

| Test window ends | Component MAE | Persistence MAE |
|---|---:|---:|
| 2026-02-15 | 0.339 kW | 0.369 kW |
| 2026-05-15 | 0.432 kW | 0.939 kW |
| 2026-08-15 | 0.351 kW | 1.110 kW |
| 2026-11-12 | 0.313 kW | 0.462 kW |

The winter improvement is modest; spring and summer improve substantially
because the persistence profile cannot anticipate the solar and heat-pump
seasonal shift. Weather forecast errors were small enough not to erase the
gain: temperature MAE about 0.98°C, tilted-irradiance MAE about 45 W/m².

These are still holdout backtests with a stitched historical forecast series,
not a live control result. The combined component forecast is now available to
the shadow DP as **Learn forecast**, where it controls using the component
load instead of the recorded profile. The backtest pages still score the
recorded baseline; the A/B component comparison and the forecast-skill report
remain the evidence to check before trusting it in control.

## API Documentation

The system provides a REST API that can be explored and tested using the built-in Swagger UI:

1. Start the application with `./install.sh` or
   `poetry run python -m evse_controller.app`
2. Open a web browser and navigate to `http://localhost:5000/api/docs` (or the
   port chosen with `--port`)
3. The Swagger UI provides:
   - Interactive documentation for all API endpoints
   - The ability to test API calls directly from your browser
   - Detailed request/response models
   - Example values and expected responses

Key API features include:
- Control operations (charge, discharge, pause)
- Status monitoring
- Schedule management
- Configuration

### Development Environment Notes

If using VS Code (recommended):
1. The Dev Container configuration will automatically set up the correct environment
2. If developing outside the Dev Container, you'll need to select the correct Python interpreter:
   - Open Command Palette (View > Command Palette, or `Ctrl+Shift+P` / `Cmd+Shift+P`)
   - Type "Python: Select Interpreter"
   - Choose the interpreter from your virtual environment (in the project's `.venv` directory)

## Capturing a control-loop stall

If the controller stops updating or the dashboard overrides appear to be
ignored, capture the live state before restarting it:

```bash
./deploy/capture-stall.sh
```

Run it with `sudo` if you also want the kernel stacks and `dmesg`; otherwise it
still collects the watchdog output (`stall-markers.txt`), the complete
`evse.log*` set, process/CPU state, memory and disk pressure, network sockets,
container/service state, and external Python stacks when `py-spy` is
available. It writes a timestamped `stall-capture-*.tar.gz` in the project
root; copy that to the development machine for analysis.

The watchdog also records the current control-loop phase and recent phase
timings in memory. A stall report therefore names the phase that was running
(for example `tariff.get_control_state`) and includes the recent durations,
current slot, SoC and execution state alongside the thread stacks. Individual
phases taking more than five seconds are logged as `CONTROL LOOP SLOW PHASE`
before they become a full stall.

For a container install, run the same script inside the controller container
with the data directory mounted, or copy the log volume and run the script on
the host against that copy.

## Limitations

- Currently only supports Wallbox Quasar for EVSE and Shelly EM for power monitoring. Other devices would require new interface implementations.
- The scheduling system supports Octopus Go, Cosy Octopus, and Octopus Flux tariff patterns. Agile tariff support is not implemented. Tariffs from other suppliers are also not implemented. There is an interface allowing for reasonably straightforward implementation of additional tariff support.
- The Wallbox occasionally requires automatic restarts due to Modbus communication issues, causing approximately 6 minutes of downtime when this occurs. Manual power cycling might be needed 3-4 times per year. The reset log names the last Modbus error, all documented Wallbox status codes are mapped, and a single raw state-0 read is treated as transient until the next poll confirms it.
- The web interface is designed for local network use and doesn't include authentication or security features for remote access.
- The web interface currently has limited accessibility features. Users requiring screen readers or keyboard-only navigation may experience difficulties. If you need accessibility features, please open an issue on GitHub to discuss your requirements.
- The control loop is a single thread. If it ever stops making progress, `ControlLoopWatchdog` logs `CONTROL LOOP STALLED` with every live thread's stack after 120 seconds. That dump is the first thing to check in `evse.log` if the plan stops updating or dashboard overrides appear to be ignored.

## Roadmap

* Work on a general **smart tariff** driver that would minimise costs for any tariff. The price/session contract and migration plan are in [`reports/smart-tariff/SPEC.md`](reports/smart-tariff/SPEC.md); the daily report now prices through that contract.
* A forecast layer and dynamic-programming planner are designed in [`reports/dp/ROADMAP.md`](reports/dp/ROADMAP.md).

## Explanatory video

I have produced a video that explains my setup, how I use the system, and goes into some detail regarding the flux.py
scheduler. Note that it is long at 66 minutes! It is somewhat outdated now, but most of it still applies. You can find
that here:

* https://youtu.be/4bIpY-AyUUw

## Shelly EM Housing

For safety reasons, the Shelly EM devices must be properly enclosed, especially since they monitor mains voltage. The repository includes OpenSCAD files for a 3D-printable housing solution in the `shelly-housing` directory:

- `shelly-housing-top.scad`: Creates a solid top piece for safety
- `shelly-housing-bottom.scad`: Creates a bottom piece with access holes for LEDs and buttons
- Pre-generated STL files are provided for immediate printing
- No guarantees as to suitability are provided - use at your own risk

### Assembly Notes
- The two halves need to be secured together with screws (specific hardware requirements TBD)
- Orient the bottom piece (with holes) facing away from potential sources of conductive materials
- Ensure all cables are properly strain-relieved

### Alternative Enclosure Options
If you don't have access to a 3D printer, you MUST still properly enclose the Shelly EM devices. Alternatives include:
- Using a sealed electrical junction box with appropriate cable glands
- Using any suitable enclosure rated for electrical equipment
- Professional installation in a proper electrical enclosure

⚠️ **SAFETY WARNING**: Operating Shelly EM devices without proper enclosure is:
- Dangerous due to exposed mains voltage connections
- Likely illegal in most jurisdictions
- A potential fire hazard
- NOT supported by this project

Always follow local electrical codes and safety regulations when installing power monitoring equipment.

## Additional Documentation

This project includes several documentation files:

- [CONTAINER_GUIDE.md](CONTAINER_GUIDE.md) - Recommended permanent installation: container setup, supported hosts, updates, backups and standby notes
- [CONTRIBUTING.md](CONTRIBUTING.md) - Guidelines for contributing to the project
- [TESTING_CHECKLIST.md](TESTING_CHECKLIST.md) - Checklist for testing features and functionality
- [TODO.md](TODO.md) - Current development tasks and roadmap items
- [CONTRIBUTORS.md](CONTRIBUTORS.md) - List of project contributors
- [MQTT.md](MQTT.md) - Primer on how to use this system with an MQTT broker.
