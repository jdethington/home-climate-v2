# La Crosse cloud sensors and recommendation comparisons (#68) — design

**Status: LOCKED Dec 16, 2026 (Jacob); implemented Dec 16–18, 2026.**
Modules delivered as snippets at Jacob's "ready"; he types the code.
Docs and Pull Request (PR) after live tests pass. Comparison
coverage is still accumulating; the design does not depend on the
outcome, only the later decision about official sensor sources does.

## Problem

The house already had La Crosse weather sensors reporting through
La Crosse View displays, but Home Climate could not see them. The
ecobee thermostats (#65) connect locally over HomeKit; La Crosse
offers no public API, software development kit, or equivalent local
connection, so the same trick does not work. Two routes exist: poll
the unofficial La Crosse View cloud from the Pi, or receive the
sensors' radio transmissions locally with an RTL-SDR dongle and
`rtl_433`. Jacob chose the cloud route first (Dec 16, 2026): it
uses the displays already installed, needs no new hardware, and
proves whether the extra sensors help before any money is spent.
The radio route remains the fully local fallback if the cloud
route proves unreliable.

A second problem follows from the first: extra sensors should not
silently change the official recommendation. Before La Crosse
readings can drive OPEN/CLOSED, alerts, or flips, there must be
evidence that including them makes the verdict better. So #68
also builds a reusable comparison system that judges a candidate
sensor set beside the official one and stores the evidence.

## Decisions

**D1. Cloud polling, Home and Dairy only.** The Pi polls the
La Crosse View cloud every five minutes, requesting the last
15 minutes, through the community `lacrosse-view` library
(pinned `lacrosse-view==1.1.2`, Pi-only requirements file; the
library is imported only inside the reader, so the rest of the
system runs without it). Jacob's account has three cloud
locations — Home, Dairy, and Taylor — and both Home and Dairy
are physically at his house. Only Home and Dairy are requested;
Taylor is never requested. Credentials live only in private
environment variables on the Pi, outside the repo, and are never
logged, printed, exported, or shown on the dashboard. The same
holds for the cloud device identifiers, which are stored in a
private table that no getter, API, export, or log selects from.
A missing library, missing credentials, a login or network
failure, or a timeout leaves Home Climate running exactly as
before; one cloud location failing loses only itself. This route
depends on the internet, the displays, and an unofficial
interface that La Crosse can change without notice — that risk is
accepted for now, with the radio route as fallback.

**D2. Five known sensors, fixed placements.** The parser knows
exactly five sensors and ignores anything else in the account;
renaming a sensor in the La Crosse app requires updating the
known-sensor list in code. Placements Jacob assigned:

- **Jacob Desk** (Dairy Office display) — Indoor, Zone 1,
  temperature and humidity. It has reported no readings so far.
- **Back Porch Weather** (Dairy Barn sensor) — Outdoor,
  temperature and humidity.
- **Kitchen Weather** (Home Inside display) — Indoor, Zone 1,
  temperature, humidity, and pressure.
- **Backyard Fence** (Home Outside Weather, Breeze Pro) —
  Outdoor, temperature, humidity, wind speed, and wind heading.
- **Backyard Rain** (Home Rain) — Other, because it has no
  temperature; admin-only.

Each sensor is its own dashboard location with its own history,
stored in the same devices/locations/readings tables as ESP32
and ecobee nodes (schema 17). Overlapping poll windows insert
each timestamp once; a later poll fills only empty fields and
never overwrites or moves an old row. Dashboard edits stand:
location type, name, offset, active/retired, and Forget behave
as they do for other nodes, and moving a sensor in the dashboard
moves its comparison input too. La Crosse sensors get no
firmware, battery, LED display-number, or update controls.

**D3. Units and fields.** Proved units from live data: degrees
Celsius, relative humidity, millibars, kilometers per hour, and
degrees. Known fields require their proved unit and a plausible
range; a bad unit, value, or timestamp drops only that value.
Derived fields (FeelsLike, WindChill, HeatIndex) are ignored.
Rain keeps its raw value and reported unit; no conversion is
guessed until the rain sensor reports and the semantics are
proved. The rain sensor has been offline for a long time, so
rain display is ready but unproved with live rain.

**D4. Store-only poller.** The five-minute poller thread receives
no Message Queuing Telemetry Transport (MQTT) client, queue, or
wake-up topic: by structure it can only store readings. It
cannot recalculate the recommendation, send alerts, or log
flips. The first poll runs immediately, then every five minutes
minus poll duration, with no overlapping polls. Missing
credentials disable it with one journal line; failures log only
the exception type. This mirrors the ecobee poller's isolation
but goes further — ecobee wakes the recommender, La Crosse does
not.

**D5. Cards and public visibility.** La Crosse cards display
beside the other sensors by indoor/outdoor/other place, never
merged into the Current sensor lists. Every field carries its
own timestamp; card staleness follows the primary value
(temperature, or rain for Backyard Rain). Kitchen Weather shows
pressure; Backyard Fence shows wind speed and heading/compass
when their timestamps match. The detail modal shows a card-local
dew point only when temperature and humidity were measured
together; it never feeds the recommendation.

Public rules, settled Dec 18, 2026: a sensor that has never
received data is admin-only (Jacob Desk today); Backyard Rain
and Other/none sensors are admin-only; stale or bad sensors that
have data stay public. The public API is an explicit allowlist —
no device identifiers, model, zone, offset, or credentials.
Admin shows all five sensors.

**D6. History, ranges, and graph rules.** Every individual
sensor — Current ESP32/ecobee and La Crosse, public and admin —
has 1-day, 7-day, and 30-day graphs (144 ten-minute, 168
one-hour, and 120 six-hour buckets). Empty buckets return as
all-null rows so lines break across gaps and the chart keeps the
range's time scale. Temperature, humidity, and pressure average
actual samples in each bucket. Wind plots the bucket mean as a
line with the bucket maximum as unconnected gust dots, close to
the La Crosse app graph; direction is a circular mean (350° and
10° average to 0°, not 180°) on a 0–360 axis with compass
ticks. Humidity graphs are fixed 0–100; battery percent is
fixed 0–100 and battery voltage is fixed to the usable
single-cell range, 3.0–4.2 V, widening to 0–5.5 V only if a
reading above 4.5 V proves the future USB-voltage divider is
wired. Unwired, noisy battery readings below cutoff clip below
the axis instead of stretching it. Rain and battery are
admin-only. The metric selector offers only metrics with data
in the selected range; the initial range is the shortest range
with graph data; the admin graph button always reads
Show Graph / Hide Graph and hides only when a sensor has no
graph data in 30 days. Static asset URLs carry the file's
modification time, so editing a script or stylesheet changes
its URL and no manual cache-version bump is ever needed. The
indoor/outdoor averages graph keeps its 8/24-hour ranges for
now; averages ranges are a follow-on.

**D7. Hybrid loading.** Module 3C loaded correctly but slowly
on the Pi: `/api/view` took about 3.1 seconds, almost all of it
graph-availability calculation for every sensor on every
refresh. Jacob's proposal — load the cards first, then add the
graphs later — is the design. Recommendation, system health,
and cards render first; the averages graphs follow with a
Loading graph… state; graph availability and history load per
sensor from dedicated endpoints, preloaded in the background
one sensor at a time in displayed order after the visible page
renders. Opening a modal jumps its sensor to the front of the
queue and also preloads that sensor's other ranges in the
background, so 7-day and 30-day clicks usually hit cache;
identical in-flight requests are shared, and cached data is
reused for five minutes. Cache identity is the stable sensor
identity, never card position, so future card sorting cannot
invalidate graphs. Range changes keep the metric row visible,
dimmed while loading, instead of collapsing it. A failed graph
shows Could not load graph. rather than loading forever, and a
status refresh never disturbs an open graph. Schema 18 adds
the indexes the per-sensor lookups need. Verified live Dec 18,
2026: `/api/view` 3.1 s → 0.333 s, public La Crosse limited to
Back Porch Weather, Backyard Fence, and Kitchen Weather, and
Jacob Desk and Backyard Rain blocked publicly.

**D8. Comparisons: candidate beside official, never instead.**
A comparison judges the same house, settings, season, forecast,
rain limit, and National Weather Service (NWS) dust veto as the
official recommendation, but with a candidate set of sensor
inputs. The first comparison is **Current vs With La Crosse**:
Current is exactly today's official inputs (ESP32 nodes and
ecobee remotes, thermostats excluded); With La Crosse adds the
fresh La Crosse temperature/humidity sensors. Thermostats,
wind, pressure, and rain affect neither verdict. Each candidate
keeps its own OPEN/CLOSED latch and direction, resets on season
change, fails CLOSED on missing indoor or outdoor data, and
starts CLOSED after a restart — matching the official latch.
Only Current drives alerts, flips, settings, and the official
verdict; candidate failure is isolated so it can never block or
delay the official path. La Crosse candidate inputs use the
same freshness rules as Current nodes: the last three
temperature readings within 15 minutes, humidity and dew point
from humidity-bearing sensors only, so temperature-only sensors
never dilute dew point. No-data, rain, Other/none, retired, and
unassigned sensors never enter the candidate.

**D9. Snapshots and the Comparisons page.** Every five minutes
the main service stores one snapshot per comparison (schema
19): actual judgment time and five-minute bucket, season, both
states, directions, and reasons, and both sides' indoor/outdoor
temperature, humidity, dew point, and sensor counts. Reasons
and averages are stored as judged, not recomputed, so
disagreements can be explained after settings change. Snapshots
are checked during existing sensor/ecobee publishes in the
thread that owns the official latch; extra publishes in one
bucket do nothing, and a bucket with no publish is a gap, not a
fabricated snapshot. Retention is five years, matching raw
readings; definitions are kept. Definitions live in code with
stable identifiers — changed rules get a new identifier instead
of rewriting history's meaning — and there is no builder
interface.

The admin-only Comparisons page (Local Area Network (LAN) plus
password, 404 from outside, like the rest of admin) lists the
comparisons and shows, for the selected one: latest snapshot
side by side, 1-day/7-day/30-day history, OPEN/CLOSED
timelines, agreement and disagreement time, temperature-average
differences, and disagreement periods with when and why.
Agreement uses observed snapshots only; missing buckets are
unknown and break disagreement periods rather than being
counted as either side. Summary math uses the full snapshot
range while chart points are downsampled server-side (288,
336, and 240 points), so a 30-day request stays bounded on the
Pi. Disagreement periods are most-recent-first, capped at 50
with the total shown.

## Verification

Unit tests: 350 passed on the pushed branch, including parser
unit/range rejection, storage dedupe and private-identity
exclusion, poller isolation, cards and public trimming, history
buckets and wind/direction math, hybrid-loading endpoints and
public no-data filtering, comparison latch separation and
fail-closed behavior, snapshot bucket dedupe and pruning, and
Comparisons page admin-only access, summary/gap math, and
long-range downsampling bounds.

Live on the Pi, Dec 16–18, 2026: cloud reader proved Home and
Dairy locations and fresh values for Back Porch Weather,
Kitchen Weather, and Backyard Fence; poller storing at
five-minute cadence with overlap dedupe; cards and history live
with all five admin sensors and four public cards before the
no-data rule, three after; ranges live with Continuous
Integration (CI) green; hybrid loading verified as in D7;
schema 19 with snapshots recording every five minutes. The
first snapshots already showed the point of the exercise:
Current CLOSED with five indoor and zero outdoor sensors, With
La Crosse OPEN with six indoor and two outdoor — La Crosse
supplied the outdoor input Current was missing. The
Comparisons page checked good on the Pi Dec 18, 2026.

Unit-tested or not yet live-proved: rain semantics (sensor
offline), Jacob Desk with data (none yet), long-range
comparison charts with real coverage, and agreement statistics
over days rather than hours. Coverage accumulates on its own;
checking the Comparisons page again after a day and a week of
snapshots is the remaining verification, and it gates the
follow-on decision below, not this design.

## Future directions (not #68 scope)

- **Official sensor-source setting.** Discussed Dec 18, 2026:
  a Settings choice between Current only and Current + La
  Crosse driving the official recommendation, defaulting to
  Current only, with fallback to whatever fresh sensors remain
  and a latch reset on switch. Comparisons would keep recording
  Current vs With La Crosse either way. Waits for comparison
  coverage; not approved scope for #68.
- **Card sorting and per-admin preferences.** Sort within each
  Indoor/Outdoor/Other group by name, zone, type, and manual
  order, with an Arrange cards mode. Public gets basic sort
  modes only, remembered in the browser; admin may need an
  account per admin user tracking that admin's display
  preferences, superseding the shared-password model (#58).
  Revisit sorting ideas before building.
- **Averages graph ranges** (1/7/30 day), following the
  individual-sensor ranges.
- **USB-voltage wiring** for battery nodes, so USB-powered
  nodes report about 5 V and the dashboard can tell USB from
  battery; the graph axis already handles it.
- **Radio fallback.** RTL-SDR plus `rtl_433` if the unofficial
  cloud route breaks or its terms change.
- Further comparison experiments the reusable engine makes
  cheap: thermostats as inputs, a wind veto, different
  dew-point rules, changed comfort settings. Each gets its own
  comparison identifier when built.
