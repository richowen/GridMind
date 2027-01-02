# GridMind

**Solar battery intelligence system** — FastAPI + React stack for optimising solar battery charging/discharging based on Octopus Energy pricing (Agile or Go).

## Deployment

GridMind runs as two containers on Unraid, connecting to your existing MariaDB and InfluxDB instances. See [`unraid/README.md`](unraid/README.md) for full setup instructions.

| Container | Image | Address |
|-----------|-------|---------|
| gridmind-backend | `ghcr.io/richowen/gridmind-backend:latest` | `192.168.1.75:8009` |
| gridmind-frontend | `ghcr.io/richowen/gridmind-frontend:latest` | `192.168.1.76:3009` |

## Architecture

```
Browser :3009 (React + Tailwind)
    ↕ REST + WebSocket (nginx proxy)
Backend :8009 (FastAPI + APScheduler)
    ↕ SQL
MariaDB :3306 (external — existing Unraid instance)
    ↕ HTTP
InfluxDB :8086 (external — existing Unraid instance)
    ↕ HTTP
Home Assistant :8123 (Fox inverter + immersions)
```

## Key Features

- **LP Optimizer** — 24-48hr price lookahead, fixed SEG export price (not % of import)
- **Solar forecast** — from [Open-Meteo](https://open-meteo.com/), scaled by how far out it has been in the last week, with Solcast's Home Assistant integration as the backup. Open-Meteo is sent your Home Assistant location rounded to about 10 km, and the panels' tilt and direction. To send it nothing, choose Solcast in Settings → **Solar Forecast**
- **Configurable load assumption** — constant kW value editable in Settings UI
- **N immersion devices** — not fixed to 2; add any number via UI
- **Temperature targets** — "ensure X°C by Y time" replaces fixed schedules
- **Configurable rules engine** — all thresholds in DB, editable via UI
- **WebSocket real-time** — dashboard updates live without polling
- **Full audit log** — every HA call logged to `system_actions` table
- **Zero hardcoded values** — all config in DB, editable via Settings page

## First-Time Setup

1. Deploy containers via Unraid Docker GUI (see [`unraid/README.md`](unraid/README.md))
2. Alembic migrations run automatically on backend startup
3. Open `http://192.168.1.76:3009` and go to the **Settings** page to configure:
   - Home Assistant URL + token
   - Octopus Energy tariff (Go or Agile), product codes and region letter
   - Battery capacity and limits
   - InfluxDB connection details
4. Click "Test HA Connection" to verify
5. Click "Refresh Prices" to fetch initial prices for the active tariff
6. Automation starts immediately (every 5min optimization, every 1min immersion evaluation)

## Password protection

By default GridMind has no login, so anyone who can reach the ports can change settings or pause automation.
To require a password, set the **API Key (password)** variable on the backend container (Unraid template, or
`API_KEY` in `.env`) and restart it. Use a long random value, e.g. `openssl rand -hex 24`.

- The web UI then shows a password screen once per browser (the password is remembered in that browser).
- Scripts and other tools send it as `Authorization: Bearer <key>` (or `X-API-Key: <key>`).
- To let a script or AI agent read GridMind without being able to change anything, also set **Read-only API Key**
  (`API_KEY_READONLY`) to a different value and give it that one. It gets a 403 on anything but reads.
- `/health` stays open for container health checks. The `/docs` page lists the API but can't call it without the key.
- To change the password, change the variable and restart; browsers are asked again.
- Leave it empty to turn protection off. The backend logs a warning at startup when it is off.

This is a single shared password intended for a home network. It is not a substitute for HTTPS if you expose GridMind to the internet.

## Power cut backup

For homes wired so the battery runs the house when the grid fails. Everything here is **off** until you switch it on
in Settings → **Power Cut Backup**.

| Feature | What it does |
|---|---|
| **Reserve** | Aims to keep enough battery for the next 3 hours, based on your usual use plus 30% for a busy day, less the solar expected in that time, so the level moves through the day. GridMind dips below that when prices make it worthwhile, but never plans below a fixed minimum (15% by default). It moves the inverter's on-grid minimum to match, so the battery can't drain past it in Self Use. When the plan is to save the battery for later, it holds the minimum at the battery's present level. Switching it off puts the minimum back to `battery_min_soc`. |
| **Risk warnings** | Raises the fixed minimum (to 50% by default) from 12 hours before a Met Office warning or planned power cut starts until it ends. Checked every 15 minutes. |
| **Power cut response** | When the inverter reports it is off grid, turns off the immersions and any thermostats or switches you list, and sends the inverter no commands. Listed devices are kept off for the whole cut, even if a schedule turns them on. Immersion rules and battery control resume once the grid has been up for 5 minutes. Listed devices stay off until you or a schedule turn them on. |

Good to know:

- The inverter has a second minimum for when the grid is down (`number.foxinverter_min_soc`). The battery stops there in a
  power cut, so only what's above it counts as backup. GridMind reads it but never changes it.
- "Usual use" is the house's average for that time of day over the last three weeks, so a much busier evening can still run
  out sooner. Solar counts at Solcast's low estimate (`pv_estimate10`), because a forecast that turns out too high would leave you short.
- GridMind never raises the inverter's minimum above the battery's present level. That would make a Fox inverter charge
  from the grid straight away, whatever the price. It charges first, then raises the minimum.
- To use a listed device during a power cut, take it off the list. An immersion stays on if you override it in GridMind.
- A power cut is noticed within about a minute, so a load bigger than the inverter can supply may trip it first.
- Risk warnings need a Met Office region, and a postcode for power cuts. List the counties near you too, separated by
  commas, or a warning for the far side of the region will raise the reserve. The power cut list covers National Grid Electricity
  Distribution only (Midlands, South Wales, South West). Both feeds are downloaded whole and matched on your server, so your
  area and postcode are never sent anywhere.
- If a feed can't be read, the dashboard and the agent API say so, and warnings already known stay in force until they end.
- With a Discord webhook set, you get a message when the reserve is raised or lowered and when the grid fails or returns.

Contains Met Office warnings (© Crown copyright) and is supported by NGED Open Data.

## API for AI agents

`GET /api/v1/agent` describes three read-only endpoints made for AI agents and scripts: current state, the battery
plan, and summarised history. See [`docs/AGENT_API.md`](docs/AGENT_API.md).

## Switching tariff

Settings → **Octopus Energy** → **Active tariff**: pick *Octopus Go* or *Octopus Agile*, then Save.
Prices for the new tariff are fetched on the next price refresh (or click "Refresh Prices").

| Setting | Purpose |
|---|---|
| `octopus_tariff_type` | `go` or `agile`: the only field to change when switching |
| `octopus_go_product` | Go product code, e.g. `GO-VAR-22-10-14` |
| `octopus_agile_product` | Agile product code, e.g. `AGILE-24-10-01` (Octopus issues new codes for new Agile versions) |
| `octopus_region` | DNO region letter, e.g. `E`. The tariff code is built as `E-1R-{product}-{region}` |
| `octopus_api_base` | API base URL, default `https://api.oegb-kraken.energy/v1` |

Go publishes multi-hour bands (off-peak 00:30–05:30, peak the rest of the day). GridMind splits them into
30-minute slots so the optimizer and immersion rules work the same as on Agile.

## Development

```bash
# Frontend dev server (requires node_modules)
cd frontend && npm install && npm run dev
```

## Project Structure

```
gridmind/
├── backend/
│   ├── app/
│   │   ├── core/          # Business logic (optimizer, rules engine, scheduler)
│   │   ├── models/        # SQLAlchemy ORM models
│   │   ├── routers/       # FastAPI route handlers
│   │   ├── schemas/       # Pydantic request/response schemas
│   │   ├── services/      # External integrations (HA, Octopus, InfluxDB)
│   │   └── websocket/     # WebSocket manager
│   └── alembic/           # Database migrations (001–007)
├── frontend/
│   └── src/
│       ├── api/           # API client functions
│       ├── components/    # React components
│       ├── hooks/         # Custom React hooks
│       ├── pages/         # Page components
│       └── types/         # TypeScript types
├── database/
│   └── seed_data.sql      # Reference seed data (handled by Alembic)
└── unraid/
    ├── gridmind-backend.xml   # Unraid container template
    ├── gridmind-frontend.xml  # Unraid container template
    ├── nginx.conf             # Frontend nginx config (copy to appdata)
    └── README.md              # Full Unraid deployment guide
```
