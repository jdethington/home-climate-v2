# NaN sensor alert — design plan

## The gap it closes

Outdoor2's DHT sensor got stuck on 2026-11-30 at ~3:48 PM and sent Not a Number (NaN) for about 6 hours. The node kept reporting every 5 minutes, so the #54 health checker never tripped — it watches for _silence_, and a NaN sensor is not silent. The dashboard showed a blank temp/Relative Humidity (RH), but nothing told you. The General-Purpose Input/Output (GPIO) power-switch (issue #75, firmware 1.1.8) will recover a stuck sensor on its own; this alert is the other half — it tells you within 30 minutes that a sensor is stuck, instead of hours later when you happen to look at the dashboard.

## How it fits what exists

The checker already runs every 5 minutes (`homeclimate-healthcheck.timer`), reads the database, and sends ntfy alerts with an episode state file (`health_state.json`). The NaN check rides on that same timer and the same alerting pattern — it is a second kind of episode, not a second system.

- **Detection lives in `pi/healthcheck.py`.** A new `check_nan_sensors(db, streak)` asks the database for each visible node's recent readings and returns the nodes whose last N readings are all NULL. N = 6 readings = 30 minutes at the 5-minute cycle. That threshold matches the health checker's 30-minute silence bar, and it is long enough that a single glitched read never alerts.
- **The database needs one new query.** `database.py` has `get_last_seen()` but no per-node recent-readings lookup. Add a method that, for one node, returns how many of its last N readings have `temp_c IS NULL` (humidity is NULL whenever temp is, since the node sends both as NaN together — checking temp alone is enough). A single SQL statement per node does it:
  `SELECT COUNT(*) FROM (SELECT temp_c FROM readings WHERE node_id = ? ORDER BY ts DESC LIMIT 6) WHERE temp_c IS NULL` — a count of 6 means a 30-minute NaN streak.
- **Hidden nodes are excluded**, same as the silence check — a removed node never reports again, so it must not become a permanent false alarm.
- **Alerting reuses the notifier.** `send_notification()` already takes `respect_quiet_hours`. Unlike a system-down alert (which bypasses quiet hours), a stuck sensor **respects quiet hours** — it is not urgent enough to wake you at 2 AM, and it will still be there in the morning. Outdoor2 went NaN at 3:48 PM, so a 30-minute alert would have fired around 4:18 PM, well before quiet hours.
- **State is per-node, in its own file.** The system-down state (`health_state.json`) tracks one episode for the whole system. A NaN episode is per node — outdoor2 can be stuck while indoor1 is fine — so it needs its own state: which nodes are currently stuck, when each episode started, when each was last alerted, and whether it was acknowledged. Put it in a separate file (`nan_state.json`, gitignored like `health_state.json`) so the two kinds of episode never interfere.
- **Re-alert and recovery mirror #54.** Alert once when the streak first hits 30 minutes, re-alert every hour while it stays stuck, and alert on recovery when the sensor reads good again. That is the same rhythm Jacob already knows from the system-down alerts.

## Decisions to lock

Each one has a recommended default. Accept it, change it, or park it with a question.

### D1. Threshold: 6 consecutive NULL readings (30 minutes)

**Recommended:** 6 readings. A single failed read is a glitch; three is the node's own re-detection window; six is a real stuck sensor. It also matches the 30-minute silence threshold, so the two alerts speak the same language. Make it a config value (`health.nan_streak_readings: 6`) so it is tunable without a code change.

### D2. Quiet hours: respected (unlike system-down)

**Recommended:** NaN alerts respect quiet hours (10pm–7am). A stuck sensor loses data but nothing is at risk overnight, and the power-switch will already be trying to recover it. If a sensor goes NaN at 11 PM, the alert waits until 7 AM. Decide: is there any sensor whose stuck state is urgent enough to wake you? For now the answer is no.

### D3. Acknowledge: reuse the dashboard button, or skip it for v1

**Recommended:** Skip a separate NaN acknowledge for v1 and keep the hourly re-alert. The dashboard Acknowledge button today writes an ack timestamp for the _system-down_ episode. Wiring a per-node NaN ack into it is real work (the button, the API, and the state all assume one episode). The hourly re-alert already bounds the noise to one message an hour, which is tolerable for a stuck sensor. If the hourly ping gets annoying, a per-node ack is the follow-up, not a blocker for v1.

### D4. Dashboard: show the stuck state on the card

**Recommended:** Yes — a one-line "Sensor stuck — no reading for X" on the affected node's card, in the same style as the existing "Suspect sensor" flag. The dashboard already shows blank temp/RH for NaN, but blank is ambiguous (it could be a fresh node that never reported). An explicit stuck line makes it unmistakable, and it costs one line in `index.html` plus the stuck list in `/api/status`. This is a small part of the same module, not a separate issue.

**Duration format (decided 2026-12-01):** show the stuck duration in a human-friendly form — `X min` under an hour, `X hours X minutes` under a day, `X days X hours X minutes` for a day or more. (A helper formats the minutes; the same format fits the recovery alert's "stuck for X" wording.)

### D5. Recovery: alert when the sensor reads good again

**Recommended:** Yes, same as #54. The recovery alert is what closes the loop — without it you never know the sensor came back on its own (or that the power-switch fixed it). The message names the node and how long it was stuck, so you can tell a brief glitch from a sensor that needs replacing.

## Implementation modules (Pi-side, no hardware)

In the same module-by-module pattern as #52 and #64 — one module at a time, tests with each, live check at the end. No firmware, no gateway changes; the 5-minute timer already runs the checker.

1. **Detection + tests** — `database.py`: the per-node NULL-streak query. `healthcheck.py`: `check_nan_sensors(db, streak)` returning the stuck nodes, hidden nodes excluded. Tests: a node with 6 NULLs is flagged; 5 NULLs is not; a node with a good reading mixed in is not; a hidden node with NULLs is not. Pytest only — no live change yet.
2. **Alerting + state** — `nan_state.json` (gitignored) with per-node episode state; `format_nan_alert()` for stuck / re-alert / recovered; `decide_nan_alert()` mirroring `decide_alert()` but with `respect_quiet_hours=True`; wire it into the checker's `run_check` so the timer run sends it. Config: `health.nan_streak_readings: 6` and `health.nan_realert_hours: 1` in `config.yaml` (and add both to the #64 validator's OPTIONAL schema so a typo is caught at startup). Tests for the state transitions.
3. **Dashboard flag** — `/api/status` gains the stuck-node list; `index.html` renders "Sensor stuck — no reading for X min" on the card. Verify live by watching a stuck node (or a forced NaN publish) show the flag, then clear on recovery.
4. **Docs + Pull Request (PR)** — README section (where the health-monitoring section is); branch review; PR. This is a new issue or a follow-up to #54 — decide when starting whether it gets its own issue number or rides as part of the sensor-health follow-up.

## What this does not do

- It does not reboot or power-cycle anything — that is the GPIO power-switch (issue #75, firmware 1.1.8, in progress). This alert only shortens the time before you know.
- It does not change the silence check or the system-down alert. Those keep working exactly as they do today; the NaN check is an additional check in the same timer run.
- It does not alert on a single NaN reading. One failed read is normal (the node retries next wake, and the #52 filter already passes NaN through as the dead-sensor signal). Only a sustained 30-minute streak alerts.

## Decision log — decided 2026-12-01

- [x] D1 — Threshold is 6 consecutive NULL readings (30 min), as `health.nan_streak_readings`
- [x] D2 — NaN alerts respect quiet hours (unlike system-down)
- [x] D3 — No per-node acknowledge in v1; hourly re-alert instead
- [x] D4 — Dashboard shows "Sensor stuck" on the affected card; duration formatted as X min, X hours X minutes, or X days X hours X minutes
- [x] D5 — Recovery alert names the node and how long it was stuck

Open questions to bring to the build:

-
-
