# Gateway buffer (#82) — design

**Status: LOCKED Dec 9, 2026 (Jacob); implemented Dec 9, 2026.**
Modules delivered as snippets at Jacob's "ready"; he types the code.
Docs + Pull Request (PR) after live tests pass.

## Problem

When the gateway loses Wi-Fi, node readings are dropped. Nodes keep
sending via ESP-NOW and the gateway receives them, but forwarding to
the Pi needs Message Queuing Telemetry Transport (MQTT), which needs
Wi-Fi. Both publish paths — the ESP-NOW receive callback in
`espnow.cpp` and the gateway's own sensor in `gwsensor.cpp` — log
"reading dropped" and throw the reading away. Observed Dec 5, 2026:
a ~7.5-hour outage lost every reading in it. Issue #80 made the
gateway reconnect on its own; this issue eliminates the data loss
during the outage itself.

Requirement (Jacob, Dec 7, 2026): each buffered reading must be
timestamped at receipt, and the Pi must store it at that timestamp,
not at arrival time.

## Decisions

**D1. Age-based timestamps, no gateway clock.** The gateway has no
wall-clock time during an outage (no Network Time Protocol (NTP)
without Wi-Fi), so it never computes a timestamp. Each buffered
entry stores `millis()` at receipt. At drain time the gateway sends
`age_s` — seconds between receipt and drain — in the JSON payload,
and the Pi computes `ts = arrival - age_s` with its own NTP-correct
clock. Accuracy is within a second or two even after a 7-hour
outage (crystal drift is tiny), and it works if the gateway booted
during the outage and never synced. No NTP code on the gateway.

**D2. Random Access Memory (RAM) ring buffer, 1,024 entries.**
Entries are compact (24 bytes: node index, temperature, humidity,
battery, boot count, receipt `millis()`); the payload strings live
once per node in a Media Access Control (MAC)-keyed table, refreshed
on every reading. The original design repeated the strings in every
entry (~72 bytes each) and overflowed the DRAM segment at link
time. At 5 nodes reporting every 5 minutes (60 readings per hour)
1,024 entries is ~17 hours of outage, more than double the Dec 5
event. Overflow drops the oldest entry and counts the drops in the
serial log. Known limitation: a gateway reboot or power loss wipes
the buffer — including the #80 backstop reboot (Access Point (AP)
visible but unconnectable for 10 minutes), where the buffer fills,
reboots, and repeats until a human fixes the connection. Flash
storage would survive that but needs partition and power-loss-safe
file handling, and epoch timestamps that break across reboots
without NTP. Deferred; see Future direction.

**D3. Sensor readings only.** Node readings and the gateway's own
indoor0 reading buffer. Status and pairing messages do not: a status
is stale by drain time, and a pairing announcement is redundant
because the Pi learns the device from its readings' MAC address.

**D4. Paced drain, live readings never wait.** When MQTT reconnects,
buffered readings publish oldest-first, a few per loop iteration, so
the gateway loop (beacon, LEDs, sensor) never stalls. A live reading
arriving mid-drain publishes immediately; database ordering is by
timestamp, so interleaving is harmless. An entry leaves the buffer
only after its publish succeeds; if MQTT drops mid-drain, the rest
wait for the next reconnect.

**D5. Pi treats aged readings as backfill.** `insert_reading` gains
an optional timestamp. A reading whose `age_s` exceeds a small
threshold is stored at its computed time but skips the reading
filter, recommender, suspect detector, and flip alerts — an hours-old
temperature must not move the current verdict or poison the filter's
jump detection. Dedup guard: if a reading for the same device
already exists at that timestamp, the insert is skipped (covers a
drain interrupted after the broker received a reading the gateway
thought failed). `age_s` is sanity-clamped so a bogus value cannot
write readings into last week.

**D6. Gateway firmware version bump.** `GW_FW_VERSION` 1.0.2 →
1.1.0. Node firmware unchanged; the wire payload struct is
unchanged (`age_s` exists only in the gateway-to-Pi JSON).

## Modules

1. **Pi backfill support.** Accept `age_s`, store at computed
   timestamp, backfill bypass, dedup, clamp, tests. Backward
   compatible with the current gateway; deploy first.
2. **Gateway buffer.** Ring buffer, buffer-on-publish-failure in
   both publish paths, paced drain on MQTT reconnect, serial
   logging (buffered count, drain progress, drops), version bump.
3. **Docs + PR** after live tests pass.

## Verification

- 199 Pi tests pass, including new backfill timestamping, bypass,
  dedup, and clamping tests. Module 1 verified live with fake
  `age_s` publishes stored exactly one hour before publish.
- Live outage test Dec 9, 2026: Mosquitto stopped ~11 minutes
  (same code path as Wi-Fi loss — `mqttPublish` returns false
  either way), 13 readings buffered across all 5 nodes, drained
  oldest-first on reconnect (ages 662 s down to 15 s), buffer
  empty, database cadence unbroken through the outage at true
  timestamps, no verdict flip from backfill.

## Future direction: node-side buffering

Raised by Jacob, Dec 9, 2026. If each node retained its own
readings, the same entry count covers ~5x the time (a node buffers
only itself: 12 readings per hour instead of the gateway's 60), and
it would cover the gateway-down case this design cannot. Costs:
nodes deep-sleep between readings, so the buffer must live in
Real-Time Clock (RTC) memory (~8 KB, a few hundred compact entries,
lost on power loss) or flash (full capacity, wear management);
draining needs a stay-awake streaming protocol with
acknowledgements, which spends battery; and node-side age tracking
counts sleep intervals, whose oscillator drift makes old timestamps
off by potentially hours, versus seconds for the gateway's
crystal-timed age. The strong architecture is both layers — gateway
buffer for Wi-Fi outages, node buffer for gateway outages. Not in
scope for #82; no separate issue for now (Jacob, Dec 9, 2026).

## Out of scope

- Flash-persistent gateway buffer (see D2).
- Node-side buffering (see Future direction).
- Buffering status/pairing messages (D3).
- MQTT broker authentication (#69).
