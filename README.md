![Tests](https://github.com/jdethington/home-climate-v2/actions/workflows/tests.yml/badge.svg)

# home-climate-v2

Home climate monitoring, rebuilt from scratch: an ESP32 sensor network reporting
over ESP-NOW to a gateway, with a Raspberry Pi as the brain — Message Queuing Telemetry Transport (MQTT) broker,
recommendation engine, SQLite history, dashboard, remote access, and phone alerts.

v1 (Wi-Fi HTTP polling, Local Area Network (LAN)-only dashboard) lives at
[jdethington/home-climate-esp32](https://github.com/jdethington/home-climate-esp32)
and is untouched by this repo.

## Status

Running in my home. Verified December 18, 2026: 350 automated tests pass, live database schema 19, and La Crosse cloud sensors with recommendation comparisons (#68) are complete — five La Crosse sensors polled store-only every five minutes, cards/history/1-7-30-day graphs, hybrid dashboard loading, and an admin Comparisons page judging Current (official) against With La Crosse from five-minute snapshots. Seasonal recommendations (#65) bank free heat or cooling with dew-point rules and dust and rain vetoes, plus read-only local HomeKit ecobee integration. Comparison coverage is still accumulating; Summer, Spring/Fall, and the vetoes are unit-tested, not yet live-proved.

Built solo: ESP32 node and gateway firmware in C++ (PlatformIO), Python services and dashboard on a Raspberry Pi, SQLite storage, phone alerts, health monitoring, and manual over-the-air firmware updates for nodes and gateway. Older sections below keep the test count from when each feature was verified; 350 is the current count.

## Architecture

```
[DHT22 sensor nodes] --ESP-NOW--> [gateway ESP32] --MQTT--> [Raspberry Pi 2B]
  deep sleep, 5-min cycle          always on                 Mosquitto broker
  MAC-ACK + retries                ESP-NOW -> MQTT bridge    Python brain (dew-point logic)
  battery voltage in payload       RGB/LED local display     SQLite (WAL) history
  fw_version in payload            downlink: Pi -> node cmds  dashboard + Cloudflare Tunnel
                                                             ntfy.sh phone alerts
                                                             NWS dust-storm polling
```

Nodes are dumb pipes: sense, send, sleep. All thresholds, hysteresis, and
decision logic live on the Pi in Python, so tuning is a config edit, not a reflash.

## Gateway LEDs + sensor

The gateway runs on the v1 hub's breadboard with the same wiring, and has
its own indication lights plus a DHT11 sensor (General-Purpose Input/Output (GPIO) 4).

LEDs (all on the gateway board):

- WiFi (GPIO 16) — on when connected to the Access Point (AP).
- RGB (GPIO 13/14/18, common-cathode, Pulse-Width Modulation (PWM)) — green (0,180,0) when the
  Pi's verdict is OPEN, red (200,0,0) when CLOSED. Driven from the
  `homeclimate/recommendation` MQTT topic.
- Indoor (GPIO 19) and outdoor (GPIO 25) — per-node freshness tracking.
  The gateway tracks each node individually (up to 8), so one silent node
  can't hide behind another in the same zone that still reports. A node
  is stale if it hasn't reported within 6 min (one 5-min cycle + 1 min
  of slack):
  - All nodes in the zone fresh → LED at full brightness.
  - A node stale → LED dims to 1/4 brightness, and once per minute it
    blinks the missing node's Pi-assigned display number at full
    brightness (two blinks = display number 2; see Node identity (#63)).
  - A node reporting with a broken sensor (Not a Number (NaN) readings) → fast
    double-blink (two 150 ms flashes, 1 s pause, repeating) at full
    brightness. Sensor-dead takes priority over the stale blink.
  - The gateway's own sensor (`indoor0`) never blinks a number — if it
    fails, that's a sensor failure, shown by the double-blink.
  - Un-named (provisional `node-XXXX`) nodes aren't tracked until named.
- RX (GPIO 2, onboard) — blinks 150 ms on each ESP-NOW packet received.

The gateway tracks devices by Media Access Control (MAC) (see Node identity (#63)), so a
renamed or replaced node keeps its identity — no phantom stale entry.
The known-device list is stored in the gateway's Non-Volatile Storage (NVS) (namespace
`climate`), so it survives a reboot — loaded devices get a 6-min grace
window to report. Stale devices are never removed automatically: the
dashboard's Remove button retires the device (its readings stay logged,
and removed devices are excluded from the recommendation averages) and
tells the gateway to forget it via `homeclimate/gateway/cmd`. A removed
device that reports again comes back active and unassigned, on both sides.

The gateway's own sensor reports as node `indoor0` (location "backdoor")
every 5 min via MQTT, like a node — `fw_version` is the gateway
firmware version and `batt_v` is null (mains-powered). It counts
toward the indoor zone average (the recommender groups by location
type, not by node name). The Pi can trigger its firmware update from
the admin dashboard (see Remote gateway updates (#57)); ElegantOTA at
`http://<gateway-ip>/update` remains a recovery path.

## Health monitoring (#54)

If the Pi, Mosquitto, or the gateway dies, the dashboard just goes
stale — nobody is told. The health checker fixes that.

`pi/healthcheck.py` runs every 5 minutes from a systemd timer
(`homeclimate-healthcheck.service` + `homeclimate-healthcheck.timer`)
and asks the database when each node last reported. A node silent
longer than `health.silence_minutes` (30) triggers an ntfy alert:

- **New episode** — "system down" if no node has reported, or "node
  silent" naming the silent nodes. Health alerts bypass quiet hours.
- **Still silent** — re-alerts every hour (`health.realert_hours`),
  or every 24 hours (`health.realert_after_ack_hours`) once the
  episode is acknowledged.
- **Recovered** — one alert when readings resume.

Acknowledging is a button on the dashboard: when an episode is active
the dashboard shows a red banner naming the silent nodes, with an
Acknowledge button (POST `/api/acknowledge`). It also works from the
command line: `python healthcheck.py --acknowledge`.

State lives in `pi/health_state.json` (gitignored): whether an episode
is active, when it started, which nodes are silent, when the last
alert went out, and when the next one is due. If an alert fails to
send (no topic, or ntfy unreachable) the state is left untouched, so
the next run retries it.

Retired devices (removed from the dashboard) are excluded — a removed
device never reports again, so flagging it would be a permanent false
alarm.

The timer service needs the ntfy topic, like the logging service —
add it with `sudo systemctl edit homeclimate-healthcheck`:

```ini
[Service]
Environment=NTFY_TOPIC=<same value as the homeclimate override>
```

## Stuck-sensor alert (#75, Part 2)

A sensor can fail without going silent: it keeps reporting every 5
minutes, but every reading is NaN. The silence check never trips on
that — the node is talking, it just has nothing to say. The NaN check
catches it.

The same 5-minute timer run (`pi/healthcheck.py`) also asks the
database for each visible node's recent readings. A node whose last
`health.nan_streak_readings` (6) readings are all NULL — 30 minutes of
NaN at the 5-minute cycle — is stuck, and triggers an ntfy alert:

- **New episode** — "sensor stuck" naming the node and how long it
  has sent no reading. Unlike a system-down alert, a stuck sensor
  respects quiet hours (10pm–7am): an episode first seen overnight
  is recorded and alerts at 7 AM instead of waking you.
- **Still stuck** — re-alerts every hour (`health.nan_realert_hours`).
  There is no per-node acknowledge in v1; the hourly re-alert bounds
  the noise to one message an hour.
- **Recovered** — one alert when the sensor reads good again, naming
  the node and how long it was stuck.

The dashboard shows a red "Sensor stuck — no reading for X" line on
the affected node's card, in the same style as the "Suspect sensor"
flag, with the duration in a human-friendly form (X min, X hours X
minutes, or X days X hours X minutes). The flag clears when the
sensor recovers.

State lives in `pi/nan_state.json` (gitignored), one episode per node:
when it got stuck, when the last alert went out, and when the next one
is due. If an alert fails to send the state is left untouched, so the
next run retries it. Retired devices are excluded, same as the silence
check.

The GPIO power-switch (firmware 1.1.8, also #75) is the other half of
this: it power-cycles a stuck sensor on its own after 6 consecutive
failed wakes, so by the time the alert fires the node may already be
recovering. The alert is what tells you it happened.

## Pi backup (#53)

All history lives in one SQLite file on the Pi's SD card. `pi/backup.py`
runs nightly at 2 AM from a systemd timer (`homeclimate-backup.service` +
`homeclimate-backup.timer`) and snapshots the database with SQLite's
online backup API — a consistent copy even while the logging service is
writing — then gzips it and copies `config.yaml` alongside. Each backup is a
complete snapshot of the whole database, not an incremental: the gzipped
file is only ~450 KB at the current ~26k readings, so a month of nightly
backups is ~14 MB. It grows with the database — at the 5-year retention cap
(~2.6M rows) a snapshot is on the order of tens of MB, so a month of cloud
backups is on the order of a GB (Drive's free tier is 15 GB, so this fits).

Destinations are a config list (`backup.destinations` in `config.yaml`):
`rclone:drive:homeclimate-backups` uploads to Google Drive via rclone
(a personal OAuth client — rclone's shared client ID is being retired
during 2026 — configured as the `drive` remote; its token lives in
`~/.config/rclone/rclone.conf`, outside the repo). A plain path
(e.g. `/media/piadmin/USB/backups`) copies to a local drive, but only
if the directory exists — an unmounted USB is skipped, never copied
onto the SD card.

Retention is by age: 7 days locally (`backup.keep_local_days`), 30 days
on Drive (`backup.keep_cloud_days`). Local pruning matches the timestamp
in the filename; cloud pruning is `rclone delete --min-age 30d` (by the
remote file's modified time, which is the backup time). Old backups are
pruned on every run, or alone with `python backup.py --prune-only`
(`--dry-run` previews it).

To restore a backup, download it and restore to a temp database first,
never straight over the live file:

```
rclone copy drive:homeclimate-backups/homeclimate-.db.gz /tmp/
python backup.py --restore /tmp/homeclimate-.db.gz --to /tmp/restored.db
sqlite3 /tmp/restored.db "SELECT COUNT(*), MAX(ts) FROM readings;"
```

`--restore` verifies the file first (gzip + `PRAGMA integrity_check`)
and refuses to write a bad backup. It works even if `config.yaml` is
gone. To put a verified restore into service, stop the logging service
first (it holds the database open), swap the file, and restart:

```
cd ~/home-climate-v2/pi
sudo systemctl stop homeclimate
cp /tmp/restored.db homeclimate.db
sudo systemctl start homeclimate
```

## Sensor data quality (#52)

Bad readings used to land in the database and skew the average — a
0.2°C first-boot reading, a one-off spike, a node that stopped
reporting but kept feeding a stale value. Three layers now guard the
data, all in `pi/recommendation.py` and `pi/main.py`:

**Ingestion filter.** `ReadingFilter` drops a reading before it is
stored: the first reading after a (re)boot (the node's `boot_count`
lives in Real-Time Clock (RTC) memory, which clears on power-on, so a drop means a
reboot — but it increments on every wake, so it is a wake counter,
not a power-on counter), a temp outside -40..85°C or a humidity
outside 0..100%, and a jump of more than `max_jump_c` (default 10°C)
from the node's last accepted reading. A single spike is discarded;
two consecutive readings that agree are accepted as a real step
change (e.g. a node moved), so a genuine move is delayed one cycle,
never rejected. NaN/None readings pass through — they are the
dead-sensor signal, stored as NULL. A `boot_count` of 0 (the always-on
gateway) skips the boot check. The filter's state is in memory, so a
service restart discards one reading per node while it rebuilds its
baseline.

**Stale expiry.** Each node's average holds its last readings with
timestamps; readings older than `max_age_minutes` (default 15) drop
out. A node that stops reporting stops feeding the verdict, and a
zone with no fresh readings fails CLOSED instead of holding the last
verdict — so a stale zone can't hold OPEN indefinitely.

**Suspect detection.** `SuspectDetector` flags a sensor that reports
but reads wrong, and the dashboard shows a red "Suspect sensor" line
on its card. It never excludes the readings from the average. Three
checks: an indoor majority vote (with 3+ indoor nodes, one reading
more than `suspect_indoor_c` from the average of the others); an
outdoor pair check (the two outdoor nodes disagreeing by more than
`suspect_outdoor_c`, with the National Weather Service (NWS) hourly forecast as arbitrator — if
it clearly sides with one, only the other is flagged, else both);
and a stuck check (a temp that hasn't moved more than
`suspect_stuck_c` over `suspect_stuck_hours`). The indoor threshold
is 4.0°C — the rooms genuinely span ~3.6°C, so a tighter bar
false-positives (the live test flagged a healthy node). Flags are
written to `pi/suspect_state.json` (gitignored) and served by
`/api/status`; they clear on the node's next normal readings.

**Calibration.** A per-device temp offset in `config.yaml` is added
at ingestion, before the filter, so the DB, the average, and the
detector all see the corrected value. The offset is keyed by the
device's MAC (see Node identity (#63)) — a replacement device starts
uncalibrated and needs re-measuring. The gateway's DHT11 reads ~4.6°C
high from board heat; the live offset is -4.6 for the gateway MAC.
The journal still logs the raw payload. Tune it by editing config and
restarting `homeclimate` — no reflash, no code change.

## Config validation (#64)

A mis-indented `config.yaml` killed the homeclimate service twice (issues #18 and #21) with a bare `KeyError`. Startup now validates the config up front and fails fast with one clear error naming every missing or wrong-typed key, instead of crashing mid-run.

`pi/config.py` holds the schema and the loader. Keys fall into two tiers: **required** — the ones the code reads with bare `[]` access (`mqtt.host`, `mqtt.port`, `mqtt.topics`, `database.path`) — and **optional** — keys read with `.get()` defaults, where a present value of the wrong type is flagged but an absent key is fine. The validator collects every problem and reports them all at once, so one fix pass covers everything. It also checks that `mqtt.topics` is a non-empty list of strings, that `backup.destinations` (if present) is a list of strings, and that `calibration` (if present) maps device MACs to numbers. A missing file, an empty file, or unparseable YAML is a clear error too.

Both services use the shared loader: `main.py` and `dashboard.py` import `load_config` from `config.py`, and on a `ConfigError` they print the message (flushed, so it reaches the journal before the process exits) and exit 1. The other Pi scripts (`healthcheck.py`, `backup.py`) only read config with `.get()` defaults, so they keep their own tolerant loaders.

## Node identity (#63)

Nodes used to be identified by name (`indoor1`, `outdoor2`). That broke
when a node moved, was renamed, or was replaced: the history followed
the name, not the place or the hardware. Identity is now two things:

- **Devices** — a piece of hardware, keyed by its full MAC address
  (the last 4 characters are the display form). A device has a display
  name, the firmware version last seen, the sensor type where known,
  a current location (nullable — an unassigned device is real data,
  shown separately, not dropped), and an active/retired flag. The
  gateway is a device too (its DHT11 sensor is `indoor0`, location
  "backdoor") — one model, no dashboard special case.
- **Locations** — a place, with an id, a type (`indoor` / `outdoor`,
  open to more later), a spot slug (stable, lowercase, never changes),
  a display name (free to rename), and a zone role. The five locations
  are backdoor, desk, and pantry (indoor, Zone 1) and back_porch and
  backyard (outdoor, no zone role).

Readings are stamped with the device and the location at ingestion,
so the history follows the place even if the hardware is replaced.
The recommender and the suspect detector group by location type,
not by node name. Calibration follows the device — a replacement
starts uncalibrated and needs re-measuring.

**Assignment.** The Pi assigns a device to a location when it first
reports, from the node name it arrived with (`indoor1` → desk, and
so on). A device with an unknown MAC is created unassigned and shown
in the dashboard's "Unassigned devices" section; its readings are
logged but excluded from the recommendation and suspect comparisons.
There is no assign UI yet — the five known nodes self-assign on first
report.

**Remove.** The dashboard's Remove button retires the device
(`active = 0`, location cleared) and tells the gateway to forget it
(`homeclimate/gateway/cmd`, `{"forget": "<node-id>"}`). Its readings
stay logged. If it reports again it comes back active and unassigned.

**Gateway replacement.** The gateway holds no history, so replacing
it loses nothing but its NVS node list. Each node needs a button-press
re-pair to the new gateway MAC. The Pi-side assignment is untouched.

**LED display numbers.** MAC suffixes have no number to blink, so the
Pi assigns each device a small display number (1–8, stored in the
`devices` table, never reused — a retired device keeps its number if
it reports again; the gateway's own device gets none). The Pi
publishes the mapping as a retained message on
`homeclimate/gateway/display`; the gateway blinks that number when
the device goes stale. The dashboard shows the number on each card.
Sensor-dead (NaN) double-blink still takes priority over stale, and
the gateway's own sensor never blinks a number.

The old `node_id` column is still sent by the gateway during the
transition (and used for the LED forget lookup), but the Pi no longer
thinks in node ids. The `hidden_nodes` mechanism is gone — replaced
by the device active/retired flag.

## Beacon learning (#56)

Nodes learn the ESP-NOW channel and the gateway MAC from the gateway
beacon instead of relying on a compile-time channel or a manual
button-press re-pair. This removes the hard dependency on the AP's
2.4 GHz channel (the Cox XB6 router picks it automatically and it
cannot be set manually).

**Channel learning (firmware 1.1.9–1.1.11).** The node stores its
channel in NVS (`esp_channel`, 0 = unknown). On first boot it scans
channels 1–13, sending once per channel, and the first MAC acknowledgment (MAC-ACK) wins.
Wi-Fi channels overlap, so a MAC-ACK only proves a _working_ channel,
not the _true_ one — a gateway on channel 6 also ACKs on channel 5.
The beacon's `channel` field is the ground truth, so the node refines
the scanned channel from the beacon. An NVS flag `channel_confirmed`
(default false) makes the node wait up to 5 s for a beacon after every
successful delivery until the channel is confirmed; once confirmed it
skips the long wait. A node that goes silent for 3 cycles (15 min)
forces a re-scan.

**Gateway re-learn (firmware 1.1.12).** If the send-scan finds nothing
(the gateway was replaced, so the stored MAC is wrong), the node
listens for a beacon on the stored channel (up to 5 s), learns the new
gateway's MAC from the beacon's source address and the channel from the
beacon JSON, saves both, and sends the reading to the new gateway. A
gateway replacement recovers in ~15–20 min with no re-pair. A channel

- MAC change at the same time is not auto-handled — use a button-press
  re-pair for that.

**Pairing (firmware 1.1.13).** Pairing mode scans channels 1–13
(5 s per channel, worst ~65 s), parses the beacon's `channel` field,
and saves the MAC + channel + confirmed. The compile-time
`ESPNOW_CHANNEL` define is deleted — pairing was its last user and
the gateway never used it.

Firmware versions: 1.1.9 channel learning, 1.1.10 beacon refine,
1.1.11 `channel_confirmed`, 1.1.12 gateway re-learn, 1.1.13 pairing
scan + delete define. All four nodes on 1.1.13.

## Data retention (#62)

The readings table grows by ~1,440 rows a day and would grow forever.
Three tiers keep it bounded:

- **Raw 5-minute readings** — kept 5 years, then pruned. At full size
  that's ~2.6M rows (~400 MB).
- **Hourly averages** — one row per location per hour (temp avg/min/max,
  humidity avg, sample count), kept forever.
- **Daily summaries** — one row per location per day (temp high/low/avg,
  humidity avg, sample count), kept forever.

Aggregation is pure SQL (`INSERT OR REPLACE ... SELECT` per hour/day,
grouped by location), so a re-run overwrites the same row instead of
duplicating it — a Pi outage leaves no holes, because the next run
re-aggregates the window. An hour or day with only NULL readings
(a stuck sensor) writes no row; a gap stays a gap.

`pi/aggregate.py` runs the jobs: `--hourly` aggregates the
just-completed hour, `--daily` aggregates yesterday and prunes raw
readings older than 5 years, `--backfill` aggregates every complete
hour/day in the readings table (first run after deploy, and the repair
after an outage). Two systemd timers run it: hourly at :05 past the
hour (`homeclimate-aggregate.timer`) and daily at 00:10
(`homeclimate-aggregate-daily.timer`). Both are Persistent, so a
missed run fires on boot.

`/api/history` picks the table by the range asked for: raw readings
up to 72 hours (3 days), hourly up to 90 days, daily beyond that.
Raw is capped at 72 hours by the table choice — a longer request
never dumps raw rows. Hourly rows carry temp_min/max, daily rows
temp_high/low; all timestamps are UTC ISO with +00:00. The charts
still ask for 24 hours, so they read raw and are unchanged.

## Gateway Wi-Fi reconnect (#80)

The gateway used to hang if the AP was down at boot: `setup()` waited
forever for Wi-Fi, so it never reached `loop()` — no ESP-NOW, no MQTT,
no LEDs — until someone power-cycled it. Found during a router factory
reset (Dec 4, 2026); a second outage (Dec 5) showed the gateway also
needed to reconnect on its own when Wi-Fi returned mid-run.

**Non-blocking connect + loop retry (gateway firmware 1.0.1).**
`setup()` waits up to 30 s for Wi-Fi, then continues to `loop()`
regardless. `loop()` retries Wi-Fi every 10 s with the stored
credentials; MQTT only runs when Wi-Fi is up. ESP-NOW, the LEDs, and
the gateway's own sensor keep running during an outage — they do not
need the AP. Node readings received while MQTT is down are dropped
(store-and-forward is #82). The gateway also got a real firmware
version (`GW_FW_VERSION` in `payload.h`, reported by the gateway
sensor instead of the literal `"gateway"`); the dashboard detects the
gateway by node_id `indoor0` instead of `fw_version === "gateway"`.

**Reboot backstop (gateway firmware 1.0.2).** If Wi-Fi stays down for
10 continuous minutes, the gateway scans for the AP before deciding
whether to reboot. If the AP is visible but the gateway still cannot
connect, the Wi-Fi stack is stuck and it reboots (`ESP.restart()`) for
a clean slate. If the AP is not visible, the network itself is down —
rebooting is pointless, so it resets the clock and keeps retrying. The
scan disconnects first: `WiFi.scanNetworks()` returns empty while the
station is mid-connection-attempt, so the connection attempt is
stopped, the scan runs on a clean radio, and connecting resumes if the
gateway does not reboot.

**Beacon fix.** The ESP-NOW peer channel is set to 0 (follow the
radio's home channel) instead of baking in `WiFi.channel()` at setup.
With the non-blocking connect, setup can run before Wi-Fi connects, and
a baked-in channel made every beacon send fail once Wi-Fi came up on a
different channel. Channel 0 also survives an AP channel hop while the
gateway is running.

Verified live: boot with the AP off (30 s wait, no hang, reconnects
when the AP returns), AP drop mid-run (auto-reconnect, no power
cycle), 10 min down with the AP absent (scan, no reboot, kept
retrying), AP present but wrong password (scan found the AP,
rebooted, clean retry).

## Dashboard auth + view page (#58)

The dashboard used to be wide open: anyone with the tunnel URL could
view home data and hit the state-changing endpoints. Now there are
two surfaces. The **view page** (`/`) is public anywhere — LAN or
tunnel, no password — showing the recommendation and reasons, node
cards with temperature and Relative Humidity (RH), a C/F toggle, and
8-hour / 24-hour graphs of average indoor vs outdoor temperature/RH.
An Admin link renders only for LAN requests. Everything else is
**admin**: the full dashboard at `/admin`, the full status API, the
state-changing endpoints (Over-The-Air (OTA) update, remove, name,
acknowledge), and firmware download are reachable only from the LAN,
and admin actions also need the password session. From outside,
admin and firmware return 404 — they do not appear to exist.

**LAN vs tunnel detection.** A request counts as LAN when its source
address is in `dashboard.lan_subnet` (default `192.168.0.0/24`) and
it carries no Cloudflare headers. Tunnel requests arrive from
cloudflared on the Pi with Cloudflare headers, so they never pass;
neither signal can be faked from outside. Flask `ProxyFix` is
deliberately not used, so `request.remote_addr` stays the real
connection peer. Since the login page itself is LAN-only, internet
brute-force is cut off entirely; Cross-Site Request Forgery (CSRF)
from a malicious site visited on the LAN is blocked by the session
cookie's `SameSite=Lax`.

**Password and session.** One shared password. Its hash and the
Flask secret key come from the environment — on the Pi, an
`EnvironmentFile` (`/etc/homeclimate/dashboard.env`, mode 600)
referenced by a systemd override — never the repo. If the hash is
unset, admin login is disabled with a loud journal warning while
the view page keeps working. Sessions use a sliding 90-day
inactivity expiry (`dashboard.session_days`), `HttpOnly` +
`SameSite=Lax`, so normal use never re-prompts. Changing the
password is a new hash in the env file plus a dashboard restart;
rotating the secret key invalidates every existing session. (A sold
product cannot assume shell access, so first-run admin setup is
tracked in #26.)

**Hardening.** Five failed logins from one address lock login for
that address for 10 minutes (`dashboard.login_max_attempts` /
`dashboard.login_lockout_minutes`), checked before the password so
a guesser gets no signal; failures and lockouts print to the
journal. Every response carries `nosniff`, `X-Frame-Options: DENY`,
and `Referrer-Policy: no-referrer` headers. The trimmed public API
(`/api/view`, `/api/averages`) returns only what the view page
displays — no MAC addresses, firmware versions, or health state.
MQTT broker authentication is separate (#69).

Verified live: LAN login/logout, wrong password rejected, session
survives browser restart, tunnel `/` shows the view page with no
Admin link while `/admin`, `/login`, and firmware 404, firmware
loads on the LAN, lockout after five failures, security headers
present. 193 tests pass.

## Gateway buffer (#82)

When the gateway loses Wi-Fi, it keeps receiving node readings over
ESP-NOW but cannot forward them — MQTT needs Wi-Fi. Those readings
used to be dropped (a ~7.5-hour outage on Dec 5, 2026 lost every
reading in it). Now both publish paths — ESP-NOW receive and the
gateway's own sensor — go through `publishOrBuffer` in
`firmware/gateway/src/buffer.cpp`: publish live when MQTT is up,
otherwise hold the reading in a Random Access Memory (RAM) ring
buffer and drain oldest-first when MQTT returns.

**Timestamps without a gateway clock.** The gateway has no
wall-clock time during an outage (no Network Time Protocol (NTP)
without Wi-Fi), so it never computes a timestamp. Each buffered
entry keeps its receipt `millis()`; at drain the gateway sends
`age_s`, the seconds between receipt and drain, and the Pi computes
the true timestamp as arrival minus age with its own NTP-correct
clock. Accuracy is within a second or two even after a multi-hour
outage, and it works if the gateway booted mid-outage.

**Buffer.** 1,024 entries, ~17 hours at 5 nodes reporting every
5 minutes. Entries are compact (24 bytes: node index, values,
receipt time); the payload strings live once per node in a
MAC-keyed table — repeating them per entry overflowed the DRAM
segment at link time. Overflow drops the oldest entry and counts
the drops in the serial log. Drain is paced a few entries per
`loop()` pass so the beacon, LEDs, and sensor never stall, and a
live reading arriving mid-drain publishes immediately. Known
limitation: a gateway reboot or power loss wipes the buffer,
including the #80 backstop reboot. Status and pairing messages are
not buffered. Node-side buffering (covers the gateway-down case,
~5x the storage time) is recorded as a future direction in the
design doc.

**Pi backfill.** A reading older than 10 minutes is backfill:
stored at its computed timestamp, but it skips the reading filter,
recommender, suspect detector, and flip alerts, so an hours-old
temperature cannot move the current verdict. A dedup check
(same device within ±2 seconds) keeps an interrupted drain from
double-storing on retry, and `age_s` is sanity-clamped.

Verified live: Mosquitto stopped ~12 minutes, 13 readings buffered
across all 5 nodes, drained oldest-first on reconnect (ages 662 s
down to 15 s), buffer empty, and the database shows unbroken
5-minute cadence through the outage at true timestamps. 199 tests
pass. Gateway firmware 1.1.0.

## Data export (#61)

The admin dashboard has an Export data form that downloads readings
history as Comma-Separated Values (CSV): raw readings, hourly
aggregates, or daily aggregates (#62 retention tables), for one
location or all, over an inclusive date range defaulting to the
last 30 days. The endpoint, `GET /api/export`, sits behind the
admin gate — Local Area Network (LAN) plus password session, 404
from outside — and streams the file row by row, so a year of raw
readings (~525k rows) never loads into memory.

Columns: raw exports `ts,node_id,location,temp_c,humidity,batt_v,
fw_version`; hourly and daily export the location, average/min/max
(or high/low) temperature, average humidity, and sample count. The
location slug rides in every row so an all-locations export stays
self-describing in a spreadsheet, NULL values export as empty
fields, and timestamps stay UTC ISO as stored — no local-time
conversion, so rows are unambiguous across daylight-saving
boundaries. Raw export is capped at 366 days (the form pops up a
warning; the server returns 400 as backstop); hourly and daily are
small forever and uncapped.

Verified live: downloads at all three resolutions, location
filtering, popup on an over-cap raw range, 404 through the tunnel.
207 tests pass.

## Dashboard overhaul (#60)

Phased redesign, public view first. Phase 1 (Dec 2026) rebuilt the
public view page mobile-first on the v1 dark slate theme:
Cascading Style Sheets (CSS) and JavaScript live in
`pi/static/style.css` and `pi/static/view.js` (the stylesheet is
shared, admin pages adopt it in their phase), leaving
`pi/templates/view.html` as clean markup. Verdict banner with
reasons, Averages card spanning the full row, labeled
Indoor/Outdoor card columns (side by side on larger screens,
cards two-across per column above 900px, stale cards dimmed and
last), full-row 8h/24h charts with a Temperature/Humidity toggle,
a node-cards show/hide toggle, Fahrenheit by default, and an
Scalable Vector Graphics (SVG) favicon. Tapping a sensor card
opens its last-24-hours chart in a full-width modal; tapping a
graph on mobile opens that chart bigger in the same modal so
rotating to landscape grows it. No forced fullscreen.

The modal reads a new public endpoint, `GET /api/view/history`
(location slug, 1–72 hours, timestamps/temperature/humidity
only), and `/api/view` sensors now carry their slug. Everything
else about the public surface is unchanged from #58.

Verified live on phone and desktop through the tunnel and LAN.
210 tests pass.

Phase 2 (Dec 2026) rebuilt the admin page as a health/settings
console, not a second view page: no graph cards, no Update Now
button (a page refresh does the same), and the semantic
`header`/`main`/`footer` structure. Alerts and system-silent
banners stay on top, the recommendation is one line (click the
verdict for the reasons modal), then a system-health summary
(nodes reporting, suspect, stuck/silent, firmware updates,
gateway firmware). Nodes are compact rows grouped
Indoor/Outdoor with a status dot, switchable to cards; clicking
a row opens a settings modal with a 24h graph behind a button,
name change, firmware update on the Firmware line, and Remove.
Location, zone, temperature offset, display number, reading
interval, and Forget render disabled with a Phase 3 note.
New/unassigned devices are rows with an Assign button. Export
data is a header button opening a download modal; mobile nav
collapses behind a ☰ at the top-right. The login page adopted
the shared theme, with a Show/Hide password toggle. The favicon
is transparent, and `/favicon.ico` serves the same SVG.

Verified live on the LAN Dec 10, 2026; 213 tests pass. The
Firmware-line update button could not be checked live because
all nodes are up to date.

Phase 3 (Dec 2026) wired the settings backend. Temperature
offset moved from `config.yaml` calibration into the database,
seeded so the gateway's board-heat correction survived, and is
read for every reading. The node modal now edits name, Location
(Indoor, Outdoor, Other, or None), zone, temperature offset,
and display number, and can Forget a device while keeping its
logged readings. Name stays the place name; changing Location
keeps the name and history. Other and None sensors feed no
indoor/outdoor average or recommendation.

System settings have their own admin page. Seasonal
recommendation settings, suspect-sensor thresholds, notifications
enabled, and quiet hours live in a database settings table seeded from
`config.yaml`. Changes apply live when the next reading arrives;
a failed settings read keeps the last good values. The page has
the shared Celsius/Fahrenheit toggle, explanation bubbles on
setting names, popup validation, and a Reset button on each card
that inserts the project's original values without saving until
Save settings is pressed.

Verified locally and live Dec 11, 2026; 217 tests pass.
Firmware settings (reading interval, Wi-Fi credentials, LED
brightness/color, and gateway MAC) remain later work.

## Remote gateway updates (#57)

The gateway downloads `pi/firmware/gateway.bin` from the Pi when the
LAN-only admin dashboard asks it to. Gateway and node firmware have
separate binaries and manifests, updates are manual only, and the
gateway accepts firmware URLs only from the Pi. It reports waiting,
started, or failed status; success is proven when its next reading
reports the target version. A different gateway version may be
installed in either direction, so publishing a previous binary is a
recovery path. ElegantOTA and USB remain available if the gateway
cannot communicate.

A gateway update neither starts nor restarts while buffered readings
or pending node commands exist. It waits in RAM until readings drain
and commands are acknowledged or expire after 15 minutes. Node
updates requested while the gateway is downloading are stored
persistently on the Pi and sent when the gateway reports the target
version; a failed gateway update leaves them queued.

The admin page also gained richer node cards and problem-only System
Health modals with explanation bubbles. Firmware updates appears only
when an update is available. Its modal has individual buttons and,
when sensor nodes are actionable, Update All. Nodes receive commands
first; when the gateway is included, a Proceed/Cancel popup explains
that it will wait for readings and node commands before updating
itself. This is command-delivery sequencing, not a persistent
coordinator that proves every node finished installing.

Verified Dec 11, 2026: 220 tests pass, the gateway updated live from
1.1.0 to 1.2.0 after a router-related failed attempt kept the old
firmware, all nodes reported again, and the admin changes checked
locally and on the Pi. Waiting for buffered readings or pending
commands, queued-node release, and Update All Proceed were not
exercised in a real live update. Admin remains LAN-only under #58;
firmware updates are not exposed through the public tunnel.

## Seasonal recommendations and ecobee (#65)

The recommendation banks free heat before a cold night in
Winter and free cooling before a hot day in Summer, using the
NWS hourly forecast, dew-point rules, and dust and rain vetoes.
Spring/Fall reuses the Winter and Summer settings and remembers
its open direction. The next 24 hours are simulated to predict
the next helpful window. Settings holds the comfort limits; the
thermostats never override them.

Both ecobee thermostats are read locally over HomeKit every
five minutes, read-only, with pairing keys kept outside the
repo. Their remote sensors are full indoor nodes with history
and battery percent. The thermostats themselves are tracked as
Other nodes until their history proves whether their temperature
is independent of their remotes. Settings can suggest a
setpoint from the selected thermostat's current target, but
nothing changes until Save. Ecobee nodes receive no firmware
offers.

Verified Dec 15, 2026: 293 tests pass; live schema 16, five
fresh ecobee nodes, remotes at 100% battery, and a real-reading
Winter verdict from forecast. Summer, Spring/Fall, Cool
suggestions, and the vetoes are unit-tested, not live-proved.

Settings chooses recommendation source groups (sensor nodes,
Ecobee including thermostats and thermostat humidity, La Crosse);
Save recalculates. National Weather Service (NWS) hourly forecasts
are stored from deploy for forecast-versus-local comparisons.

See `docs/design/65-seasonal-recommendations.md`.

## La Crosse cloud sensors and comparisons (#68)

Five La Crosse View sensors (Jacob Desk, Back Porch Weather,
Kitchen Weather, Backyard Fence, Backyard Rain) are polled from
the unofficial La Crosse View cloud every five minutes, Home and
Dairy locations only. The poller is store-only: it cannot change
the recommendation, send alerts, or log flips. Credentials and
cloud device identifiers stay in private files on the Pi, never
in the repo, logs, exports, or dashboard responses.

La Crosse cards sit beside the ESP32/ecobee cards with history
and 1-day/7-day/30-day graphs. Sensors with no data and the rain
sensor are admin-only; stale sensors with data stay public.
Dashboard loading is hybrid: cards first, graphs preloaded in
the background — `/api/view` went from about 3.1 s to 0.333 s.

Current (ESP32 + ecobee remotes) remains the only official
recommendation. A reusable comparison engine judges With La
Crosse (Current plus fresh La Crosse temperature/humidity;
thermostats, wind, pressure, and rain excluded) beside it with
its own latch, storing a snapshot every five minutes. The
admin-only Comparisons page shows both verdicts, timelines,
agreement/disagreement time (observed snapshots only; gaps are
unknown), temperature differences, and disagreement periods
with reasons.

Verified Dec 18, 2026: 350 tests pass; schema 19; snapshots
recording; first snapshots showed Current CLOSED with no fresh
outdoor sensor while With La Crosse was OPEN with two. Rain
semantics and long-range agreement statistics await data.

Comparisons has Group and Individual modes with live Latest Snapshot, Differences, and Sensor averages. History is computed from raw readings for the current selection (carry-forward up to 15 minutes), ranges 4/8/24 hours and 7/30 days. Graphs use fixed aligned ticks, short horizontal labels, major/minor grid, square legend markers.

See `docs/design/68-lacrosse-cloud.md`.

## Plant freeze warnings (#94)

One outdoor sensor is assigned to the potted plants in Settings
(default Back Porch, node `outdoor1`; assignment can move).
From the warning hour (default 4 PM) until 10 PM, the logging
service records tonight's NWS overnight forecast and predicts
the plant low with a yard correction: −8°F until three recorded
nights exist, then the median actual-minus-forecast low from
the last 14 nights, unclamped. A warning sends before dark at
the warn temperature (default 40°F) or urgently at 36°F; later
checks send only on escalation or a forecast at least 1°F
colder. Nothing sends overnight. After 8 AM the actual low and
hours below warn, urgent, and freezing are recorded. The admin
page shows the assigned sensor, correction, and latest night;
the public page is unchanged.

Plant sensor is tracked under cover; warnings judge a set non-plant warning sensor or the outdoor average. Auto correction uses the Recommended Starting Correction until three nights are recorded, then the learned median.

See `docs/design/94-plant-freeze-warnings.md`.

## MQTT topics

- `homeclimate/sensor/<node-id>` — node readings (JSON from gateway; each reading carries the sender's `mac`)
- `homeclimate/recommendation` — current OPEN/CLOSED verdict + reasons array
- `homeclimate/cmd/<node-id>` — downlink commands (e.g. `{"ota": true}`)
- `homeclimate/status/<node-id>` — device status (e.g. `ota_ready`, gateway `ota_waiting` / `ota_started` / `ota_failed`)
- `homeclimate/alerts` — current active dust alerts (retained JSON)
- `homeclimate/gateway/cmd` — commands for the gateway itself (`forget`, Pi-triggered firmware update)
- `homeclimate/pairing` — node pairing announcements (issue #21)
- `homeclimate/ecobee/ready` — internal Pi wake-up after an ecobee poll (issue #65)

## Node payload (ESP-NOW binary struct)

nodeId, location, sensorModel, fw_version, tempC, humidity, battV, bootCount.

## Product direction

Built for home use, architected for product: NVS-based config, captive-portal
provisioning, button-press pairing, and (OTA) are first-class
requirements. See issues labeled `product`.

## Layout (planned)

- `firmware/node/` — ESP-NOW sensor node (PlatformIO)
- `firmware/gateway/` — ESP-NOW to MQTT bridge (PlatformIO)
- `pi/` — Python services, dashboard, config
- `docs/` — architecture notes, walk-test results
