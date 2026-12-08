# Issue #56 — Nodes learn from the gateway beacon (channel + gateway MAC)

Status: LOCKED (Jacob, Dec 4, 2026 — D1 revised per his call, D2–D6 + module plan approved as written)

## The issue (from GitHub, 2026-11-17, Phase 11)

Two related pieces, both using the beacon (which already carries the
channel and the gateway Media Access Control (MAC)):

1. Channel learning — nodes learn the ESP-NOW channel from the gateway
   instead of a compile-time define. Nodes on the wrong channel silently
   stop reporting (seen when the Access Point (AP) moved to channel 6).
2. Gateway re-learn — if a node's gateway goes silent, it re-learns the
   gateway MAC from the beacon, so replacing a broken gateway doesn't
   need a button-press re-pair on every node.

## Current state (main, after #62 merged)

- `ESPNOW_CHANNEL 6` is a compile-time define in
  `firmware/shared/payload.h`. Comment: "must match the gateway's
  Wi-Fi channel (the AP's channel)".
- Node `transport.cpp::sendPayload` / `sendStatus` set
  `esp_wifi_set_channel(ESPNOW_CHANNEL, ...)` and
  `peer.channel = ESPNOW_CHANNEL`.
- Node Non-Volatile Storage (NVS) ("climate" namespace): wifi_ssid, wifi_pass, gw_mac,
  node_id, node_name. No channel stored.
- Gateway `espnow.cpp::beaconLoop` broadcasts every 5 s:
  `{"type":"beacon","gw_mac":"<mac>","channel":<WiFi.channel()>}`
  on its own channel (the AP's channel, since the gateway is a station (STA)).
- Node `pairing.cpp::runPairingMode` listens for the beacon on
  ESPNOW_CHANNEL (compile-time) and takes the gateway MAC from
  `info->src_addr` — it ignores the beacon's `channel` field. It runs
  on a TAP press or when gw_mac is empty. Timeout 60 s.
- Node `transport.cpp::onDownlink` explicitly ignores beacons (so they
  don't cut the Over-The-Air (OTA) listen window short).
- Node cycle: deep sleep 5 min; each wake runs setup() → loadConfig()
  → sense → sendPayload (3 attempts, 500 ms MAC acknowledgment (MAC-ACK) wait each) → sleep.
  A failed cycle = all 3 attempts got no MAC-ACK.
- Failure counters that survive deep sleep already exist as precedent:
  `bootCount` and `stuckCount` are `RTC_DATA_ATTR`.

## Decisions

### D1 — Channel stored in NVS, 0 = unknown; learn on first boot (REVISED — Jacob, Dec 4)

New key `esp_channel` (uint8). Read with
`prefs.getUChar("esp_channel", 0)` — 0 means "no channel learned yet",
NOT a default of 6. A node with no stored channel learns the channel
right away on its first cycle, via the beacon scan (D6-style), instead
of assuming 6. That covers both cases: a fresh node (no gw_mac either
— it pairs anyway, and pairing with D6 learns the channel) and an
existing node upgraded to 1.1.9 (has gw_mac in NVS, no esp_channel
yet — it runs the channel-learn before its first send, so every
upgraded node exercises the learn path on its first cycle). The
compile-time `ESPNOW_CHANNEL` define is deleted from
`firmware/shared/payload.h` in Module 3, when pairing — its last
user — stops using it (Module 1 removes it from the node send path
only; pairing still listens on it until the D6 scan lands). Verified
Dec 4, 2026 that the gateway never references it (it follows the AP
channel via WiFi.channel()). `saveConfig` writes esp_channel
alongside the other keys.

### D2 — Failure counter in RTC memory, threshold 3

`RTC_DATA_ATTR uint8_t failedCycles` — increments on a failed cycle
(all 3 send attempts no MAC-ACK), resets to 0 on a successful delivery.
When it reaches 3 (15 minutes of silence), the node runs the re-learn
flow before sleeping. 3 is the balance: a transient glitch or a short
gateway reboot (1–2 failed cycles) never triggers it, so no battery is
spent scanning for a problem that fixes itself.

### D3 — Re-learn step 1: channel send-scan + beacon refine (MAC unchanged case)

(REVISED Dec 4, 2026 — live test found the flaw: a MAC-ACK on an
adjacent channel does not prove the gateway is on that channel, because
Wi-Fi channels overlap. Only 1, 6, 11 are non-overlapping; a gateway on
6 also answers on 5, so a lowest-first scan learns 5, not 6.)
Try channels 1–13 (skipping the stored channel, already tried): set
the channel, add the peer with the stored MAC, send the payload once,
wait 500 ms for the MAC-ACK. A MAC-ACK means this channel can REACH
the gateway — it is a working channel, not necessarily the true one.
Then refine from the beacon: the beacon's `channel` field is the
gateway's true channel (WiFi.channel()). After a scan delivers, wait
up to 5 s (one beacon interval) for a beacon and adopt its channel;
if no beacon arrives, keep the scanned (working) channel. The same
refine runs after any successful delivery: if a beacon heard during
the send/downlink window says a different channel than the one used,
adopt it — this self-corrects a node that learned an adjacent channel.
Worst case ~6.5 s scan + 5 s beacon wait. Handles "AP moved channel,
same gateway".
(REVISED again Dec 4, 2026 — firmware 1.1.11: the opportunistic
refine was not reliable. The node's awake window is ~2.5 s against a
5 s beacon interval, and the 300 s sleep is an exact multiple of 5 s,
so an unlucky wake phase misses the beacon every cycle — indoor1
stayed on 5 for 3 cycles on 1.1.10. So the stored channel now carries
an NVS bool `channel_confirmed` (key "ch_confirmed", default false);
until it is confirmed, the node waits up to 5 s for a beacon after
every successful delivery and adopts its channel. Once confirmed it
skips the long wait. A node that learned its channel from the old
buggy scan is unconfirmed by definition, so it corrects on its first
boot after 1.1.11.)

### D4 — Re-learn step 2: beacon listen (MAC changed case)

Only if step 1 finds nothing on any channel. Listen on the stored
channel for up to 5 s (one beacon interval) for a beacon. If heard,
take the gateway MAC from `info->src_addr` and the channel from the
beacon JSON's `channel` field, save both to NVS, then send the reading.
Handles "gateway board replaced, same AP/channel". If no beacon is
heard, the gateway is down — keep the old config and sleep.

### D5 — Auto re-learn does NOT handle channel + MAC changed together

That only happens if the AP channel and the gateway board change at
the same time. The fix is a manual button-press re-pair (see D6).
Bounding step 2 to the stored channel keeps the auto re-learn cheap:
~6.5 s (send-scan) + ~5 s (beacon listen) ≈ 12 s, only after 3 failed
cycles. After a failed re-learn attempt the counter resets to 0, so
while the gateway is down the node retries every 3 cycles (15 min) —
~12 s of radio per 15 min during a rare outage, acceptable for the
battery node (outdoor1).

### D6 — Pairing (button-press) scans channels and learns the channel

`runPairingMode` currently listens only on ESPNOW_CHANNEL, so a
channel move breaks even the manual re-pair. Change it to scan:
listen up to 5 s per channel, 1–13, until a beacon is heard (worst
~65 s, matching the existing 60 s pairing timeout; the watchdog is
already fed in the loop). On a beacon, save the MAC (from
`info->src_addr`, as now) AND the channel (parse the beacon JSON's
`channel` field, new) to NVS. This makes the manual path work after a
channel move and covers the both-changed case from D5.

## Module plan

- Module 1 — Channel learning (D1, D2, D3): NVS `esp_channel`
  (0 = unknown), learn-on-first-boot, Real-Time Clock (RTC) failure counter, send-scan
  - beacon refine (D3 revised Dec 4: the scan alone learns an adjacent
    channel because Wi-Fi channels overlap — the beacon's channel field
    is the truth). The send path stops using ESPNOW_CHANNEL; pairing
    still uses it until Module 3. FW_VERSION 1.1.9, then 1.1.10 for the
    beacon-refine fix, then 1.1.11 for the `channel_confirmed` NVS flag
    (the 1.1.10 opportunistic refine missed the beacon for 3 cycles —
    wake phase is locked because 300 s is a multiple of 5 s — so an
    unconfirmed stored channel now waits up to 5 s for a beacon after
    every successful delivery until confirmed).
- Module 2 — Gateway re-learn (D4): beacon listen after a failed
  send-scan, learn MAC + channel, save, re-send. `onDownlink` captures
  the beacon's source MAC (`beaconMac` + `beaconHeard`) alongside the
  channel; `listenForBeacon(storedChannel)` waits up to 5 s on the
  stored channel; `SendResult` gains `gw_mac` (String, empty if
  unchanged); `sendPayload` takes `storedChannel` and, after a failed
  scan, sends the reading to the newly learned gateway (3 attempts).
  FW_VERSION 1.1.12. CLOSED Dec 4, 2026: all four nodes on 1.1.11
  (Module 1 done — indoor1 verified channel 6 confirmed, other three
  reporting on 1.1.11).
- Module 3 — Pairing channel scan (D6): pairing scans channels 1–13,
  parses the beacon `channel` field, saves it. Delete the
  `ESPNOW_CHANNEL` define (pairing was its last user). Delivered Dec 4,
  2026 as firmware 1.1.13: `runPairingMode` scans 1–13 (5 s per channel,
  worst ~65 s), saves the beacon's MAC + channel field, and marks the
  channel confirmed (it came from a beacon, so no 5 s wait on the next
  send). `pairing.cpp` is the only file that used the define; the
  gateway never did.
- Module 4 — Docs + Pull Request (PR): README "Beacon learning (#56)" section,
  branch review, PR text.

## Verification

Firmware has a native Unity env, but the ESP-NOW/Wi-Fi code can't run
natively — verification is compile (`pio run -e node`) + live test.

Live test (Jacob, one node — suggest outdoor1, the battery node, since
that's the one the battery cost matters for):

1. Flash 1.1.9 to one node via USB. Confirm it still reports (channel
   6, MAC unchanged) and the serial log shows `esp_channel` 6.
2. Gateway power-cycle test (proves the trigger + scan run): unplug
   the gateway for 15+ min (3 failed cycles), plug it back in. The
   node's serial log should show the re-learn flow running and the
   reading delivered once the gateway is back. (The channel/MAC
   didn't change, so this proves the mechanism, not the learn.)
3. Gateway re-learn test: temporarily flash the gateway firmware onto
   the old gateway board (now the outdoor1 node — flash it back to
   node firmware after), power it up as a second gateway. Nodes
   should re-learn to the new gateway MAC within ~15 min (3 failed
   cycles on the old MAC, then the beacon listen hears the new one).
   Optional — only if you want to prove the MAC path live.
4. True AP channel move: CANNOT be live-tested — no router admin
   access. The channel-learn path (D3) is verified by code review +
   compile + the mechanism test in (2). Say so in the PR; do not claim
   a live channel-move test.

## Known consequences

- A re-learn attempt costs ~12 s of radio time (send-scan + beacon
  listen), only after 3 consecutive failed cycles. During a long
  gateway outage the node retries every 15 min. Acceptable; see D5.
- The node still needs a button-press re-pair if BOTH the channel and
  the gateway MAC change at once (D5). Pairing then works because of
  D6.
- No gateway change, no Pi change. The beacon already carries both
  fields.
