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

## Direct/diffuse shading follow-up

A follow-up experiment decomposed forecast irradiance into direct and diffuse
tilted components from DNI/DHI/GHI instead of relying only on GTI:

- Computing tilted irradiance from components and using it in the scalar
  shading model reduced day-1 LOMO MAE from 0.1353 to 0.1334 kW.
- A ridge-regularised per-sun-position split (separate direct and diffuse
  shading factors) reduced day-1 LOMO MAE to 0.1309 kW and day-2 to 0.1365 kW.
- In a stricter expanding-history test (train only on earlier data), the split
  model reduced combined day-1/day-2 MAE from 0.1732 to 0.1659 kW.

This is a promising next solar-model improvement, but it changes the model
schema and training inputs and has not been enabled in production yet.
