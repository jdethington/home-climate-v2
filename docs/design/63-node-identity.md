# #63 Node-identity redesign — design plan

## Do this morning: lock the design, write no code

You do not need the Pi, the gateway, or the home network for this step. The next step for #63 is to turn the sketch from November 17 into decisions you can implement module by module when you are home.

Work in whichever block you get:

- **10 minutes:** Read the model below and check off decisions D1–D4 in the decision log at the end. Those four block everything else.
- **30 minutes:** Do D1–D7. That is enough to start Module 1 (schema and migration) at home.
- **60 minutes:** Do all ten decisions and fill in the migration map for the five current nodes. Then implementation is just execution.

Bring back one thing: the filled-in decision log. If a decision feels hard, write the question next to it instead of stalling — that question becomes the first thing to work through at home.

This is the critical path. #62 data retention, #60 dashboard overhaul, #65 forecast prediction, and #30 per-zone recommendations all build on locations, so a clean design here saves rework in four later issues.

## The current naming breaks when hardware moves

Today a node's name is its job: `indoor1`, `outdoor1`, and so on. That bakes location into hardware identity, and three ordinary events break it:

- **You move a node.** A node moved from the desk to a bedroom is still `indoor1`, or you rename it and split its history in two.
- **A node dies and you replace it.** The new hardware inherits the old name, so the history pretends it was always the same sensor — or you give it a new name and the location's history stops.
- **You add a kind of place the prefix does not cover.** The system only has indoor and outdoor. A garage, attic, or porch has to pretend to be one of them.

The same problem applies to the gateway. If the gateway breaks, you need to know in advance what is lost and what is not — the design below answers that.

## Devices are hardware, locations are places, readings belong to a place

The redesign separates three things that are currently one string:

- **Device** — a piece of hardware, identified by its full Media Access Control (MAC) address. The last 4 characters of the MAC are the short display form, for example on the dashboard or in a log line. A device can be moved, renamed, or retired without changing what it is.
- **Location** — a place you care about, such as desk, back porch, kitchen, or a bedroom. A location has a type (indoor, outdoor, and more later), a specific spot, and optionally a zone role for recommendations. Locations keep existing when the hardware at them changes.
- **Reading** — stamped at ingestion on the Pi with both the device that sent it and the location that device was assigned to at that moment. History therefore follows the location, and you can still tell which hardware produced a given reading.

The assignment — which device is at which location — lives on the Pi, not on the node. Moving a node is a Pi-side assignment change, not a reflash. Replacing a node is: retire the old device, assign the new device to the same location, and the location's history continues.

For the gateway, the answer to your November 17 question is reassuring: the gateway holds no history. All history is in the Pi's database. Replacing a gateway loses only its tracked-node list in Non-Volatile Storage (NVS), which rebuilds as nodes report — but each node would need a button-press re-pair to the new gateway MAC. That re-pair step belongs in the runbook, not in the database design.

## Decisions to lock

Each decision below gives a recommended default. Accept it, change it, or park it with a question — but do not leave it blank. The defaults are chosen to keep the migration small and to avoid rework in #62 and #60.

### D1. Device key: full MAC, display is last 4

**Recommended:** Store the full MAC as the device key in the database. Use the last 4 only as a display label.

Last-4 alone is short and readable, which is why you suggested it, but two devices could share a last 4 and a collision would be silent and confusing. Full MAC costs nothing in the database and keeps last-4 for everywhere a human reads it.

### D2. What a location is

**Recommended:** A location has an id, a type, a specific spot, a display name, and a zone role.

- Type: `indoor` or `outdoor` to start, with the field open to more types later — do not hard-code a two-value check you will have to undo.
- Specific spot: a stable slug such as `back_porch`, `desk`, or `kitchen`.
- Display name: what the dashboard shows, free to rename without touching the slug.
- Zone role: how the recommender groups it. Today grouping is inferred from the `indoor`/`outdoor` prefix; after #63 it must come from the location, because the prefix will be gone.

Decide this morning: list the locations you actually have now, not every location you might want one day. New locations are cheap to add later.

### D3. What a device is

**Recommended:** A device has its MAC, a display name, the firmware version last seen, the sensor type where known, a current `location_id` (nullable), and an active/retired flag.

A nullable location matters: a device that reports before you assign it is real data, not an error. It should appear as unassigned rather than being dropped or forced into a guessed location.

Also decide where the gateway's own sensor fits. `indoor0` is the gateway's DHT11, not a separate ESP-NOW node. Treat the gateway as a device too, with its own MAC, assigned to its location — that keeps one model for everything and avoids a special case in the dashboard.

### D4. How readings are stamped

**Recommended:** Add both `device_id` and `location_id` to each new reading, stamped on the Pi at ingestion from the current assignment. Keep the timestamp and the measured values as they are.

Stamping the location at ingestion is the core of the design. If you stored only the device and looked the location up later, then moving a device would rewrite the past — old readings would suddenly appear to come from the new location. Stamping freezes the truth at the time of the reading.

Decide: do new readings keep the old `node_id` column during a transition period, or does the migration cut over in one step? A short transition is safer for the dashboard and recommender, but it must have an end date or it becomes permanent.

### D5. Migration of the five current nodes and their history

**Recommended:** Create the locations first, create a device for each current node, assign each device to its location, then backfill old readings with the location that node has today.

That backfill is an assumption — it says each node was always where it is now. For the current five nodes that is close enough, and it is far better than leaving old history unassigned. Name the assumption in the issue when you implement it.

Fill this map in this morning. Two rows are known from the current system; confirm the other three from memory rather than guessing at home:

| Current node | Location (spot) | Type    | Notes to confirm                                               |
| ------------ | --------------- | ------- | -------------------------------------------------------------- |
| indoor0      | backdoor        | indoor  | Gateway sensor; board heat is why it has a −3.0 °C calibration |
| indoor1      | desk            | indoor  | DHT11                                                          |
| indoor2      | pantry          | indoor  |                                                                |
| outdoor1     | back_porch      | outdoor | DHT22                                                          |
| outdoor2     | backyard        | outdoor |                                                                |

Test nodes `indoor9` and `node-B204` do not get locations. They were already removed or hidden, and #52's cleanup is their path — do not migrate test hardware into the new model.

### D6. Gateway payload: the Pi needs the sender's MAC

**Recommended:** The gateway includes the sending node's MAC in the Message Queuing Telemetry Transport (MQTT) JSON it publishes to the Pi, so the Pi can key the reading by hardware.

Without this, the Pi only has the old `node_id` string and the whole redesign has nothing solid to key on. Decide the field name now and whether the gateway also keeps sending the old `node_id` during the transition in D4. Keeping both for one release makes the Pi-side change testable before the old path is removed. Field name: use `mac`, the same key the pairing announcement already sends (`"mac":"04:B2:47:82:E4:EC"`), so the Pi parses it one way in both paths.

This is a gateway firmware change, so it is designed this morning and flashed at home — not this morning.

### D7. Unassigned and unknown devices

**Recommended:** A reading from an unknown MAC creates an unassigned device, its readings are logged, and the dashboard shows it as unknown or unassigned until you name and place it.

That matches how pairing already feels: a node shows up as unknown until named. Do not exclude unassigned readings from storage, but do exclude unassigned devices from recommendation averages — the recommender should only average locations it knows. Decide whether unassigned devices also stay out of suspect-sensor comparisons; the recommended answer is yes, for the same reason.

### D8. Calibration and suspect detection move from node to device or location

**Recommended:** Calibration follows the location, suspect grouping follows the location type.

This one is easy to miss. Today `config.yaml` has a `calibration:` section keyed by node id, with `indoor0: −3.0` because the gateway board heats its own sensor. That offset is a property of the spot, not the board: a replacement gateway in the same place, same hardware, will self-heat the same way. Key it by location and the replacement inherits the correction, so the location's history stays clean. Key it by device and a replacement starts at zero — it would silently read ~3 °C high until you notice and re-measure. If a genuinely different sensor ever lands at a spot, adjust that location's offset then.

Suspect detection (#52) currently groups by the indoor/outdoor prefix for its cross-node comparison. After #63, grouping must come from location type instead. The detection logic itself survives; only the grouping key changes. The indoor threshold of 4.0 °C and the rule not to auto-exclude suspect readings from the recommendation do not change.

### D9. Hidden and removed nodes

**Recommended:** Replace the `hidden_nodes` idea with the device's active/retired flag plus its assignment, and keep the dashboard Remove action working in the new terms.

Today Remove hides a node, writes to `hidden_nodes`, and publishes a forget message to the gateway so its LED tracking forgets it too. In the new model, Remove should mean: retire or unassign this device, and tell the gateway to forget it. Decide whether a removed device that reports again comes back as unassigned (consistent with D7) — the recommended answer is yes, which matches the current behaviour where a removed node that reports again re-adds itself.

### D10. LED number-blink

**Recommended:** Have the Pi assign a small display number to each tracked device, and keep blinking that number.

MAC suffixes have no number to blink, so the current once-a-minute number-blink cannot survive unchanged. The alternatives are:

- **Pi-assigned display numbers** — closest to today, stable while a device is tracked, and the number means nothing outside the LED. Recommended.
- **Blink a count** — for example, blink how many nodes in a zone are stale. Simpler, but it tells you less: you learn something is stale, not which node.

Whichever you pick, preserve the priorities already verified live: sensor-dead (Not a Number (NaN)) fast double-blink takes priority over stale, stale is dimmed, and the gateway's own sensor (`indoor0` today) never blinks a number. This decision is designed this morning; the gateway change itself is #55 territory if it grows, so keep #63's LED work to the minimum that keeps tracking correct.

## Proposed schema

A sketch to react to, not code to copy. Names can change; the relationships are the decision.

| Table     | Key fields                                                               | Purpose                           |
| --------- | ------------------------------------------------------------------------ | --------------------------------- |
| locations | id, slug, display name, type, zone role                                  | Places; history lives here        |
| devices   | MAC (key), display name, location_id, firmware, sensor type, active flag | Hardware; movable and replaceable |
| readings  | timestamp, device_id, location_id, temperature, humidity                 | Stamped at ingestion (D4)         |

Notes on the sketch:

- Existing readings, health, and suspect state that reference a node id all need a migration path or an explicit cut-over. List every place `node_id` appears before Module 1 — config calibration, `hidden_nodes`, suspect state, dashboard cards, and the recommender are the known ones.
- No history is stored on the gateway or the nodes, so no schema change is needed there. Only the payload in D6 changes.
- Build #62's hourly and daily tables on `location_id` from the start. That is the payoff for doing #63 first.

## Implementation modules for when you are home

In the same module-by-module pattern as #52 and #64 — one module at a time, tests with each, live check at the end:

1. **Schema and migration** — `locations` and `devices` tables, readings gain `device_id` and `location_id`, migration creates the five locations and devices from the map in D5 and backfills old readings. Tests for the migration on a copy of the database first, never on the live database first.
2. **Ingestion** — `main.py` resolves MAC to device, device to location, stamps the reading, and creates an unassigned device for an unknown MAC (D7). Calibration lookup moves to its D8 key.
3. **Gateway payload** — gateway firmware adds the sender MAC to the MQTT JSON (D6); nodes themselves do not change. Flash and verify one node end to end before trusting the rest.
4. **Recommender and suspect grouping** — zone and indoor/outdoor grouping read location type and zone role instead of the name prefix; suspect comparisons group by location type.
5. **Dashboard** — cards per location, with the device at that location shown on the card; unassigned devices shown separately; Remove works in the new terms (D9). A full visual overhaul is still #60 — this module only keeps the dashboard correct on the new model.
6. **LED tracking** — gateway tracking keyed by the new identity, with the D10 display-number scheme; verify stale, sensor-dead, and forget behaviour live.
7. **Docs and Pull Request (PR)** — README section explaining devices, locations, assignment, and gateway replacement; branch review; PR closing #63.

## What waits for home

None of this is morning work, and none of it blocks the design:

- Running the migration, or any database change, on the Pi
- Flashing the gateway with the D6 payload change and re-checking nodes on channel 6
- Any live dashboard, LED, or recommender verification
- Re-pairing nodes — only needed if the gateway itself is replaced, not for #63

If you finish the decisions early and still have time, the other remote-friendly option noted today is #72, the backup-failure alert: small, self-contained Pi-side Python with pytest tests you can write on a laptop and deploy at home. It does not depend on #63.

## Decision log — fill this in this morning

Check a row when you have accepted the recommended default or written your change next to it.

- [x] D1 — Device key is the full MAC; last 4 is display only (Jacob, Dec 2)
- [x] D2 — Location fields and the list of locations you have now (Jacob, Dec 2; five locations: backdoor, desk, pantry — Zone 1 indoor; back_porch, backyard — outdoor)
- [x] D3 — Device fields, nullable location, gateway treated as a device (Jacob, Dec 2)
- [x] D4 — Readings stamped with device and location at ingestion; short transition keeping old node_id, then cut over (Jacob, Dec 2)
- [x] D5 — Migration map completed for all five current nodes (indoor2 = pantry, outdoor2 = backyard — Jacob, Dec 2)
- [x] D6 — Gateway payload field for sender MAC (`mac`); old node_id kept during transition (Jacob, Dec 2)
- [x] D7 — Unknown MAC becomes an unassigned device; excluded from recommendations and suspect comparisons (Jacob, Dec 2)
- [x] D8 — Calibration follows the DEVICE (Jacob, Dec 2 — changed from the recommended location; a replacement device starts uncalibrated and needs re-measuring)
- [x] D9 — Remove means retire or unassign plus gateway forget; a returning device comes back unassigned (Jacob, Dec 2)
- [x] D10 — LED blink: Pi-assigned display numbers (Jacob, Dec 2); sensor-dead double-blink priority over stale, gateway's own sensor never blinks a number

**Design LOCKED Dec 2, 2026 (Jacob).** All ten decisions confirmed. Implementation proceeds module by module.

Open questions to bring home:

-
-
