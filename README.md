<p align="center">
  <img src="https://raw.githubusercontent.com/Pouzor/ev-charge-cost/main/custom_components/ev_charge_cost/brand/icon.png" alt="EV Charge Cost" width="128">
</p>

# EV Charge Cost

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Release](https://img.shields.io/github/v/release/Pouzor/ev-charge-cost)](https://github.com/Pouzor/ev-charge-cost/releases)
[![Validate](https://github.com/Pouzor/ev-charge-cost/actions/workflows/validate.yml/badge.svg)](https://github.com/Pouzor/ev-charge-cost/actions/workflows/validate.yml)

Home Assistant integration (HACS) that automatically detects the charging
sessions of an electric vehicle from a monitored outlet or current clamp, and
records the **duration**, **energy (kWh)** and **cost** of each session —
with a fixed price or a price entity, including when the price changes during
the charge (off-peak / peak hours).

> 🚧 Work in progress — see [FEATURE.md](FEATURE.md) for the scope.

## Screenshots

The charge point device with its sensors and activity:

![Charge point device page](https://raw.githubusercontent.com/Pouzor/ev-charge-cost/main/docs/screenshots/device.png)

Each charge in the history calendar, with its price tranches:

![Charge session in the history calendar](https://raw.githubusercontent.com/Pouzor/ev-charge-cost/main/docs/screenshots/calendar.png)

## Installation (HACS)

1. HACS → ⋮ menu → *Custom repositories* → `https://github.com/Pouzor/ev-charge-cost`, category *Integration*.
2. Install **EV Charge Cost**, then restart Home Assistant.
3. Settings → Devices & services → *Add integration* → **EV Charge Cost**.

## Configuration

- **Power sensor** (W/kW) — required, used to detect charging.
- **Vehicle connected** (optional binary sensor) — on while the cable is
  connected, including when charging is paused. When configured, sessions
  start on connection and finish after the stop delay on disconnection.
  Unknown/unavailable does not mean disconnected. The power threshold still
  defines the charging indicator; start delay and minimum energy filtering
  apply only to power-based detection. All nonzero connected sessions are
  recorded. Duration includes connection time, pauses and the stop delay.
- **Energy meter** (cumulative kWh) — optional, more accurate than integrating the power.
- **Odometer** (car mileage) — optional: each charge gets the km driven since
  the previous one, its consumption (kWh/100 km) and its cost per 100 km.
- **Detection** — threshold (200 W by default), start / stop delays, minimum energy.
- **Price** — fixed or an entity (e.g. €/kWh, c€/kWh, €/MWh). Prices and
  costs use the currency configured in Home Assistant.

All settings can be changed later from the integration options.

## Manual charges

Charges done elsewhere (public chargers) are not seen by the outlet sensor.
Record them from the integration options (**Configure → Add a manual charge**)
or with the `ev_charge_cost.add_charge` service: give the **start date/time**
and the **cost paid**; the rest is filled in from the history:

- the **odometer** is read from the odometer sensor history at the end of the
  charge, giving the distance since the previous charge;
- the **energy** is estimated as that distance × the average consumption of
  the last 10 measured charges (or enter it, e.g. from the charger receipt).

The charge is inserted in date order (the next charge's distance is then
measured from it), appears in the calendar with ✍️, and adds its cost and one
session to the totals — not its energy, which was not drawn from the outlet.

## Entities

Per charge point: a `charging` binary sensor, the energy / cost / duration of
the session in progress and of the last session, total energy, total cost,
session count and current price; with an odometer, the distance, kWh/100 km
and cost per 100 km of the last session — plus a **charge history calendar**
with one event per session (energy, cost, duration, distance and consumption,
price tranches).

The charging-duration sensors count observed seconds above the power threshold,
including preconditioning when it draws power from the charger, but not pauses.
They work with either an energy meter or power integration. Historical/manual
sessions without this measurement report unknown; a restart or unavailable
power can make the measured duration incomplete (see the sensor attribute).
Average-price sensors report cost divided by measured energy. The two
including-active totals are live display figures; the existing totals continue
to count completed sessions only (manual charge costs are included as before).

With an odometer, four additional sensors show distance-weighted consumption
and cost per 100 km over the most recent 10 eligible completed sessions and
over all retained sessions (up to 5,000). Zero-distance sessions contribute
their energy/cost, so stationary preconditioning is not ignored. Sessions
with unknown distance are excluded. Estimated energy is excluded from
consumption; unknown or estimated prices are excluded from cost averages.
Manually entered paid costs can contribute even when their energy is estimated.
No distance means an unknown average, not zero. Sensor attributes give the
sample count, distance and energy or cost used. The averages use retained
history, independent of resetting the cumulative totals.

## Events

`ev_charge_cost_charge_started`, `ev_charge_cost_charge_ended` (duration,
energy, cost, price tranches; distance, kWh/100 km and cost per 100 km with an
odometer), `ev_charge_cost_charge_discarded` and
`ev_charge_cost_charge_added` (manual charge). They also
show up in the logbook.

Example — notify when a charge ends:

```yaml
triggers:
  - trigger: event
    event_type: ev_charge_cost_charge_ended
actions:
  - action: notify.notify
    data:
      message: >
        Charge finished: {{ trigger.event.data.energy_kwh }} kWh,
        {{ trigger.event.data.cost }} {{ trigger.event.data.currency }} in
        {{ (trigger.event.data.duration_s / 60) | round }} min.
```

## Blueprint

A blueprint **"EV Charge Cost — notify when a charge ends"** ships with the
integration and is installed automatically in
`blueprints/automation/ev_charge_cost/` (an existing file is never
overwritten). Create an automation from it in Settings → Automations →
Blueprints, pick the charge point and a phone running the Companion app.

It can also be imported directly:

[![Import blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FPouzor%2Fev-charge-cost%2Fblob%2Fmain%2Fcustom_components%2Fev_charge_cost%2Fblueprints%2Fcharge_ended_notification.yaml)

## Services

- `ev_charge_cost.stop_session` — ends the session in progress now.
- `ev_charge_cost.reset_totals` — resets the totals and the session count.
- `ev_charge_cost.add_charge` — records a charge done elsewhere (see
  [Manual charges](#manual-charges)); returns the recorded session.

## Development

```bash
uv venv -p 3.14 .venv && uv pip install -p .venv/bin/python -r requirements_test.txt
.venv/bin/pytest -q
./scripts/install-hooks.sh   # pre-commit hook: ruff + pytest
./scripts/dev-ha.sh          # throwaway HA in Docker on http://localhost:8125
```
