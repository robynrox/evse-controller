# EVSE Controller Tools

This directory contains standalone utility scripts for the EVSE controller project.

## Available Tools

### Octopus Intelligent Fetcher
- **File**: `octopus_intelligent_fetcher.py`
- **Purpose**: Fetches information from the Octopus Intelligent tariff system using the GraphQL API
- **Dependencies**: Requires additional dependencies (see `octopus_intelligent_fetcher_requirements.txt`)
- **Documentation**: See `OCTOPUS_FETCHER_README.md` in the project root for detailed usage instructions

### Solar Forecast Model Comparison
- **File**: `compare_solar_forecast_models.py`
- **Purpose**: Fetches fixed-lead Open-Meteo Previous Runs forecasts, compares
  single models and `+` blends against observed irradiance and measured solar
  output using leave-one-month-out calibration, and writes `summary.json` and
  `evaluation.csv`
- **Usage**:
  ```bash
  python -m evse_controller.tools.compare_solar_forecast_models \
      --candidate best_match \
      --candidate ecmwf_aifs025_single+ecmwf_ifs025+icon_seamless \
      --output-dir data/analysis/solar_forecast_model_comparison
  ```

### Agile Price History Cache
- **File**: `fetch_agile_history.py`
- **Purpose**: Downloads and caches historical Octopus Agile import and
  Agile Outgoing export half-hour rates by DNO region, with pagination,
  incremental updates, local-day JSON cache files and a coverage manifest
- **Usage**:
  ```bash
  PYTHONPATH=src python3 -m evse_controller.tools.fetch_agile_history \
      --series both --regions all --start 2024-01-01
  ```

### Agile Price Predictor Comparison
- **File**: `compare_agile_price_predictors.py`
- **Purpose**: Walk-forward comparison of previous-day, rolling median/trimmed
  mean, EWMA/IIR, weekly-lag blends, shrunken weekday and custom FIR-weight
  predictors over an Agile history cache; writes `summary.json` and
  `evaluation.csv`
- **Usage**:
  ```bash
  PYTHONPATH=src python3 -m evse_controller.tools.compare_agile_price_predictors \
      --cache-dir data/analysis/agile_price_history \
      --series both --regions all
  ```

### Agile Tail Impact Evaluator
- **File**: `evaluate_agile_tail_impact.py`
- **Purpose**: Builds a four-day DP horizon for sampled historical days,
  predicts or perturbs only the final two tail days, executes only day one,
  and scores action agreement and actual day-one cost regret against an
  oracle tail using the causal load profile and fitted vehicle model
- **Usage**:
  ```bash
  PYTHONPATH=src python3 -m evse_controller.tools.evaluate_agile_tail_impact \
      --cache-dir data/analysis/agile_price_history \
      --regions all --target-series both --tail-days 4 \
      --predictors blend_prev_median7_0.50,median7,previous_day --sensitivity
  ```

### InfluxDB Export Tool
- **File**: `export_influxdb.py`
- **Purpose**: Exports power logging data from InfluxDB to compressed CSV and JSON files
- **Dependencies**: Uses project dependencies (influxdb-client, pandas, etc.)
- **Usage**: `python src/evse_controller/tools/export_influxdb.py [start_date] [end_date]` (dates in YYYY-MM-DD format)

### Efficiency Analysis
- **File**: `analyse_efficiency.py` (pure analysis helpers in `efficiency_analysis.py`)
- **Purpose**: Segments recorded Wallbox AC/DC data into steady windows, computes charge
  and discharge efficiency and loss, fits `loss = a + b*P_dc^2` per direction, and
  produces a current-indexed model table for the energy planner
- **Dependencies**: Project dependencies only (`influxdb-client` for live queries; no
  pandas required)
- **Usage**:
  ```bash
  # On the production machine, using data/config/config.yaml
  PYTHONPATH=src python -m evse_controller.tools.analyse_efficiency --days 30

  # Or run the file directly from a checkout
  python src/evse_controller/tools/analyse_efficiency.py --days 30

  # Offline from an export (including .csv.gz)
  PYTHONPATH=src python -m evse_controller.tools.analyse_efficiency \
      --input-csv data/backup/influxdb/powerlog_20260901.csv.gz
  ```
  See `reports/efficiency/README.md` for the outputs and interpretation.

### Planner History Archive
- **File**: `archive_planner_history.py`
- **Purpose**: Compresses completed planner-history JSONL files through the day
  before yesterday with xz preset 6 (`.jsonl.xz`), leaving yesterday and today
  plain
- **Usage**:
  ```bash
  poetry run python -m evse_controller.tools.archive_planner_history
  # Optional: choose directory or last inclusive day
  PYTHONPATH=src python3 -m evse_controller.tools.archive_planner_history \
      --directory data/state/planner_history --through 2026-12-16
  ```

### Vehicle Model Fitter / Validator
- **File**: `fit_vehicle_model.py` (helpers in `vehicle_model_fit.py`)
- **Purpose**: Fits smooth per-vehicle capacity/efficiency/power curves and a
  lumped active load from battery telemetry, updates a candidate model through
  the adaptive low-pass filter, and compares it out-of-sample with the active
  model before promotion.
- **Usage**:
  ```bash
  PYTHONPATH=src python3 -m evse_controller.tools.fit_vehicle_model \
      --fresh --telemetry-dir data/state/battery_telemetry --json
  ```
  Add `--write` to persist `state/vehicle_models/<vehicle_id>.json`.
  This is observational; it does not change planner control yet.

The live tariff automatically backfills a recent window of Agile history
for its configured region when the tail predictor has insufficient local
history.  For a manual/research backfill (for example multiple regions or the
full archive), write into the runtime history path::

    PYTHONPATH=src python3 -m evse_controller.tools.fetch_agile_history \
        --series both --regions all \
        --output-dir data/state/agile_price_history --quiet

## Running the Tools

Each tool has different requirements and should be run independently of the main project.

For the Octopus Intelligent Fetcher, see the dedicated README for setup instructions, as it has additional dependencies that may conflict with the main project's dependencies.
