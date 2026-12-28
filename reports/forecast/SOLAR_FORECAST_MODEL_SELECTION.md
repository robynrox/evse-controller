# Solar forecast model selection experiment

## Question

The live weather feed defaults to Open-Meteo `best_match`. Forecast irradiance
errors dominate solar forecast errors, so we compared model-specific historical
forecasts and multi-model averages at fixed lead times.

## Data and method

- 9,416 hourly solar records from 2025-11-23 to 2026-12-27.
- Forecast skill measured with Open-Meteo's Previous Runs API at
  `previous_day1` and `previous_day2` leads (fixed lead time, not stitched
  near-analysis data).
- Each candidate's solar calibration (performance ratio plus sun-position
  shading) was fitted for each month with leave-one-month-out, using that
  candidate's historical-forecast fields, mirroring the daily live-model fit.
- Models compared: `best_match`, `ecmwf_aifs025_single`, `ecmwf_ifs025`,
  `ecmwf_ifs`, and `icon_seamless`.
- Multi-model blends average hourly GTI and component fields before applying
  the solar calibration.

## Results (solar AC power, kW)

Day-1 lead:

| Forecast source | MAE all hours | RMSE all hours | MAE when observed GTI >= 100 |
| --- | ---: | ---: | ---: |
| `best_match` | 0.1628 | 0.3691 | 0.4189 |
| `icon_seamless` | 0.1456 | 0.3168 | 0.3676 |
| `ecmwf_aifs025_single` | 0.1428 | 0.3066 | 0.3544 |
| `ecmwf_ifs025` | 0.1424 | 0.3076 | 0.3547 |
| mean(aifs025_single, ifs025, icon_seamless) | **0.1353** | **0.2902** | **0.3349** |

Day-2 lead:

| Forecast source | MAE all hours | RMSE all hours | MAE when observed GTI >= 100 |
| --- | ---: | ---: | ---: |
| `best_match` | 0.1771 | 0.3820 | 0.4520 |
| `icon_seamless` | 0.1567 | 0.3432 | 0.3954 |
| `ecmwf_aifs025_single` | 0.1453 | 0.3098 | 0.3606 |
| `ecmwf_ifs025` | 0.1506 | 0.3228 | 0.3756 |
| mean(aifs025_single, ifs025, icon_seamless) | **0.1408** | **0.2991** | **0.3486** |

The three-model mean reduced day-1 MAE by about 17% versus `best_match`
(and day-2 by about 20%), and beat every single model on both leads. Adding
`ecmwf_ifs` or `best_match` to the blend did not improve fixed-lead results.
The blend also improved most individual months in the leave-one-month-out
evaluation.

## Implementation

`weather.forecast_model` now accepts a single Open-Meteo model id or a
comma-separated list whose hourly fields are averaged. The setting is used by
the live weather client, historical-forecast fetches, the daily live-model fit
job, and the config page. The default remains `best_match` for compatibility;
recommended site setting after validation:

```yaml
weather:
  forecast_model: ecmwf_aifs025_single,ecmwf_ifs025,icon_seamless
```

Non-default historical-forecast caches use a model-named subdirectory so
existing `best_match` caches are not mixed with new model data.

Reproduce or extend the fixed-lead comparison with the committed tool:

```bash
python -m evse_controller.tools.compare_solar_forecast_models \
    --candidate best_match \
    --candidate ecmwf_aifs025_single \
    --candidate ecmwf_aifs025_single+ecmwf_ifs025+icon_seamless \
    --output-dir data/analysis/solar_forecast_model_comparison
```

It fetches/caches Previous Runs forecasts under
`data/state/weather_previous_runs/`, evaluates leave-one-month-out
calibration with either solar shading model, and writes `summary.json` and
`evaluation.csv`. The tool calibrates on the same fixed-lead data it
evaluates rather than on near-analysis historical-forecast fields, so its
absolute MAE can differ slightly from the production-mirroring table above;
the candidate ranking agrees.

## Direct/diffuse shading model

The follow-up direct/diffuse shading model decomposes forecast tilted
irradiance into direct and diffuse components from DNI/DHI/GHI and the panel
geometry, then fits a ridge-regularised sun-position shading factor for each
component. The legacy scalar model is still fitted and stored alongside the
component fields for fallback and rollback.

Production implementation validation (three-model forecast blend, cached
fixed-lead Previous Runs data):

- Leave-one-month-out day-1 solar MAE: `0.1353 → 0.1316 kW` (RMSE
  `0.2902 → 0.2822`).
- Leave-one-month-out day-2 solar MAE: `0.1408 → 0.1373 kW` (RMSE
  `0.2991 → 0.2923`).
- Expanding-history test (train only on earlier data, both leads):
  combined MAE `0.1732 → 0.1666 kW` (RMSE `0.3431 → 0.3306`).

Implementation:

- Switch: `weather.solar_shading_model: scalar | direct_diffuse` (default
  `scalar`; enable `direct_diffuse` to fit and use component shading).
- DNI/GHI/DHI are carried through component records, live forecast weather,
  forecast-skill replay, diagnostics, solar backtests, the daily model fit and
  the solar forecast tool.
- Missing component weather or panel geometry falls back to the legacy scalar
  prediction slot by slot.
- Component shading is gated at runtime in the live component loader,
  forecast-skill page and diagnostics: disabling the switch returns to the
  stored scalar model immediately; enabling it takes effect after the next
  daily fit writes the component shading fields.
