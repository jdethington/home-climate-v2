# Remote gateway updates (#57) — design

**Status: LOCKED Dec 11, 2026 (Jacob); implemented Dec 11, 2026.**
Modules delivered as snippets at Jacob's "ready"; he types the code.
Docs + Pull Request (PR) after live tests pass.

## Problem

The Pi could update sensor nodes, but the gateway needed a manual
ElegantOTA browser upload or USB flash. The gateway should download
its own firmware from the Pi when the admin dashboard asks it to,
without losing buffered readings or node commands in the reboot.

The admin dashboard remains Local Area Network (LAN)-only under #58.
Jacob decided Dec 11, 2026 to close #57 with that boundary: the Pi
and gateway perform the update, but firmware updates are not exposed
through the public tunnel.

## Decisions

**D1. Separate gateway firmware, manual updates only.** Nodes use
`pi/firmware/node.bin` and `version.json`; the gateway uses
`gateway.bin` and `gateway-version.json`. The node route rejects
`indoor0`, and the gateway route requires its manifest to name
`gateway.bin`, so the binaries cannot be crossed by the dashboard.
There are no automatic updates. Nodes only move forward. The gateway
button appears for any different published version, including a
downgrade to a known-good binary, but not when versions match.

**D2. Existing command and status topics.** The admin-only
`POST /api/gateway/update` route publishes the firmware URL and
version to `homeclimate/gateway/cmd`. Message Queuing Telemetry
Transport (MQTT) is anonymous until #69, so gateway firmware accepts
only URLs under the Pi's firmware directory. It publishes
`ota_waiting`, `ota_started`, or `ota_failed` to
`homeclimate/status/indoor0`. Success is proven by the target version
in the gateway's next reading, not by the download alone.

**D3. Never reboot over readings or node commands.** A gateway update
neither starts nor restarts after download while buffered readings or
pending node commands exist. The request stays in Random Access
Memory (RAM), reports `ota_waiting`, and starts automatically when
readings have drained and commands have been acknowledged or expired.
Node commands expire after 15 minutes, so a dead node cannot block
the gateway forever. `HTTPUpdate` does not reboot by itself; readings
or commands that arrive during the download must clear first. A
reboot or power loss forgets a pending request, and the user presses
Update again.

**D4. Pi queue for gateway-first order.** While gateway status is
`ota_started`, the Pi accepts node update requests into the persistent
`pending_node_updates` table, one per node, and replies "Gateway
update in progress. Node will update on completion." When `indoor0`
reports the exact target gateway version, the Pi publishes the queued
node commands and clears each one only after MQTT accepts it. A failed
gateway update leaves the requests queued for a successful retry.

**D5. Update All is command sequencing, not a full coordinator.**
The firmware modal includes only devices currently actionable.
Nodes-only shows **Update all nodes**; nodes plus gateway shows
**Update all** and a Proceed/Cancel popup explaining that nodes receive
commands first and the gateway waits under D3. Gateway-only uses its
individual button. Requests are sent sequentially, and a failed node
request stops before the gateway request. A node acknowledges before
downloading, so this proves command delivery, not that every node has
finished installing. A persistent Pi coordinator that waits for every
reported version was not selected.

**D6. Admin health and cards.** Node cards show identity, temperature,
humidity, dew point, battery, firmware and target, LED number, zone,
temperature offset, last seen, and suspect or stuck warnings. System
Health removes the Gateway firmware card. Names have settings-style
hover bubbles. Nodes reporting, Suspect sensors, and Stuck sensors open
problem-only modals only when problems exist. Firmware updates is
hidden when nothing is available; otherwise its modal lists only
available devices with individual buttons and Update All when sensor
nodes are actionable. Clicking a listed node opens its settings.

**D7. Failure and recovery.** The Pi serves firmware with a Message
Digest Algorithm 5 (MD5) header. A failed or corrupted `HTTPUpdate`
download keeps the old firmware and does not retry in a loop.
ElegantOTA and USB remain recovery paths. There is no automatic
rollback if new firmware boots but behaves badly; publishing a
previous gateway version is the dashboard recovery path when the
gateway still communicates.

## Modules

1. **Pi backend.** Separate manifest, status version, protected
   gateway route, `indoor0` guard, tests.
2. **Gateway firmware.** Pi-only URL check, pending update, status,
   download without automatic reboot, real version on landing page.
3. **Dashboard button.** Gateway target, waiting/started/failed state,
   exact-version completion polling.
4. **Pending-command safeguard.** Gateway waits for node commands as
   well as buffered readings.
5. **Persistent Pi queue.** Migration 12, queued reply and dashboard
   state, release on target gateway version.
6. **Richer admin node cards.**
7. **System Health cards and modals.**
8. **Update All.** Actionable devices only, explanatory popup,
   sequential nodes-first requests.
9. **Docs + PR** after live tests pass.

## Verification

- 220 Pi tests pass. Gateway firmware builds successfully.
- Real gateway update Dec 11, 2026: version 1.1.0 to 1.2.0 from the
  dashboard, with no USB flash. A first attempt failed during a router
  problem and kept the old firmware; the second succeeded, Settings
  showed firmware 1.2.0, and all nodes reported again.
- Local previews verified the queued-node message, richer cards,
  problem-only health modals, conditional firmware card, individual
  buttons, and both, nodes-only, and gateway-only Update All cases.
  Update buttons and Proceed were not clicked against preview
  manifests because the local dashboard points MQTT at the real Pi.
- Live Pi checks Dec 11, 2026 confirmed the richer cards and System
  Health changes.
- Not exercised in a real live update: waiting for buffered readings
  or pending node commands, queued-node release after `ota_started`,
  and Update All Proceed. Those paths are covered by tests, code
  inspection, builds, and previews as applicable, not claimed as
  live-proven.

## Out of scope

- Admin or firmware updates through the public tunnel.
- A persistent update coordinator with automatic order choice.
- Automatic rollback for firmware that boots but behaves badly.
- Firmware-downlink settings (#90).
- MQTT broker authentication (#69).
