# GridMind API for AI agents

Read-only endpoints that give an AI agent or script a complete, honest picture of GridMind.

| Endpoint | What it returns |
|---|---|
| `GET /api/v1/agent` | A short description of everything below, for the agent to read first |
| `GET /api/v1/agent/state` | Battery, solar, grid and house power, today's energy totals, prices, latest decision, immersions, Axle event and warnings, in one call |
| `GET /api/v1/agent/plan` | The optimizer's latest plan: charge, discharge, import, export and battery level per half hour |
| `GET /api/v1/agent/history?hours=168&resolution=day` | Past battery, solar, load, price and mode, by `half_hour`, `hour` or `day`, up to 90 days |

The agent can also use the existing read routes, such as `/api/v1/history/actions` and `/api/v1/dev/why`.

## Setting it up

1. Set **API Key (password)** and **Read-only API Key** on the backend container, using two different values, e.g.
   from `openssl rand -hex 24`. Restart it. The web UI asks for the first one.
2. Give the agent the read-only key:

```bash
curl -H "Authorization: Bearer <read-only key>" http://192.168.1.75:8009/api/v1/agent/state
```

The read-only key can't change anything: writes return 403. It can't open the `/ws` WebSocket either.
If **API Key (password)** is empty, the whole API is open, including writes, and the read-only key does nothing.

These addresses only work on the home network. Don't expose GridMind to the internet to reach them.

## Reading the data

- Datetimes are UTC and end in `Z`. Daily history uses UK local days.
- `null` means not known, never zero.
- Each reading in `/state` has a `source`. `live` was read from Home Assistant for that request. `last_record` is the
  last value GridMind stored, at the time in `as_of`. `unavailable` means there is neither.
- `solar.planned_remaining_today_kwh` is the solar GridMind plans with. It comes from `solar.forecast_source`, which is
  `open_meteo`, or `solcast` when that is the chosen source or Open-Meteo is unavailable. It and `solar_kw` in `/plan`
  are already multiplied by `solar.forecast_correction`: last week's solar divided by that source's forecasts for last
  week, between 0.1 and 1.5, and 1 while there is too little history.
- `solar.forecast_remaining_today_kwh` and `solar.forecast_next_hour_kw` are always Solcast's own, uncorrected.
- `warnings` lists problems such as paused automation, an old decision, a missing price or an inverter mode that
  doesn't match GridMind's choice. An empty list means none were found.
- Only the first period of the plan is acted on. GridMind plans again every few minutes, so the rest can change.
  The plan is kept in memory, so it is unavailable for about a minute after a restart.

## Limits

- Grid, battery and house power and today's totals are live only. GridMind doesn't store them, so `/history` doesn't
  have them.
- `house_kw` is unavailable during Force Charge, because the inverter's sensor is wrong in that mode.
- The power and energy sensors are named for the Fox inverter integration in `backend/app/routers/agent.py`. They
  can't be changed in Settings yet.
- `planning_min_soc_percent` limits GridMind's plan. It isn't sent to the inverter, which has its own minimum.
- `load_kwh` comes from the inverter's counter, which reads low during Force Charge.
- `solar_kwh` in `/history` is estimated from the inverter's solar power sensor, which can read lower than its solar
  energy counter (`energy_today.solar_kwh` in `/state`). The gap is largest on dull days.
- History comes from readings about 5 minutes apart. Gaps over 15 minutes are left out, so compare
  `minutes_measured` with the length of the bucket.
