# Seasonal recommendations and ecobee integration (#65) — design

**Status: LOCKED Dec 14, 2026 (Jacob); implemented Dec 14–15, 2026.**
Modules delivered as snippets at Jacob's "ready"; he types the code.
Docs and Pull Request (PR) after live tests pass.

## Problem

The old recommendation was cooling-only and reactive: open when
outdoor air was already cooler, using fixed margins. In winter that
never helps. Jacob's intent, in his words: "bank free heat before a
cold night," with the summer mirror of banking free cooling before a
hot day. The project must not rely on the thermostat: a thermostat
setpoint can reflect saving electricity, so Home Climate keeps its
own comfort limits in Settings and only borrows the thermostat's
mode and, on request, its current setpoint as a suggestion.

## Decisions

**D1. Season selection.** Settings holds Season (Auto, Winter,
Spring/Fall, Summer), "Use thermostat mode for season," the
overriding thermostat (Home by default, or Hall), and adjustable
forecast thresholds. A manual season fixes the season. In Auto with
thermostat mode on, the overriding thermostat wins when it is in
Heat, Cool, or Auto; if it is Off and the other thermostat is fresh,
the other wins. Heat means Winter, Cool means Summer, and known Off
or Auto means Spring/Fall. A thermostat unreachable for over
15 minutes yields to the other; both unavailable falls back to the
forecast. In Auto with thermostat mode off, the next 24 hours of
forecast decide: Winter if the high is below the Winter setting
(default 75°F), Summer if the high is at or above the Summer high
setting (default 90°F) or the low is above the Summer low setting
(default 70°F), otherwise Spring/Fall. Season changes apply
immediately and restart the verdict from CLOSED. The dashboard shows
the season and its source or reason.

**D2. Winter banking.** Winter is warm-only. Settings holds Winter
Heating Setpoint (default 68°F) and Winter Comfort High (default
75°F). The overnight window is 10 PM–8 AM. Open when the overnight
low is below the heating setpoint, outdoor air is warmer than
indoor by at least Open Difference (default 1°F), and indoor air
is at least 1°F below comfort high. Stay open while outdoor air
is warmer at all; close at comfort high, when outdoor air is no
longer warmer, or when the forecast no longer qualifies.

**D3. Summer banking.** Summer is cool-only, the mirror image.
Settings holds Summer Cooling Setpoint (default 75°F) and Summer
Comfort Low (default 72°F). Open when the next-24-hour high is
above the cooling setpoint, outdoor air is cooler than indoor by
at least Open Difference, and indoor air is at least 1°F above
comfort low. Stay open while outdoor air is cooler at all.

**D4. Spring/Fall reuses the Winter and Summer settings.** Warming
uses the Winter rules, cooling uses the Summer rules. If only one
forecast condition is true, only that direction can open; if
neither, stay CLOSED; if both, current outdoor temperature picks
the direction. Once open, the direction is remembered and never
flips directly to the other direction without closing first.

**D5. Moisture and vetoes.** Cooling Dew Point Difference is
adjustable from −10°F to +10°F (default 0°F): positive allows
outdoor dew point that much higher than indoor. Warming Dew Point
High defaults to 60°F. Missing humidity or dew point fails
CLOSED. Any active National Weather Service (NWS) dust alert
forces CLOSED in every season. Rain Chance Limit defaults to
50%; the highest precipitation chance in the current or next
forecast hour at or above the limit forces CLOSED. Missing fresh
indoor or outdoor readings stay CLOSED. There are no gust, smell,
away, or per-opening vetoes in #65.

**D6. Forecast and prediction.** At least 48 hours of NWS hourly
forecast are required and refreshed hourly; failures retry after
15 minutes and the last good forecast is kept up to 6 hours, then
the verdict fails CLOSED with no prediction. The next 24 hours
are simulated hour by hour with the same decision function,
holding current indoor temperature and dew point constant. It is
an estimate, not a thermal model. Public and admin views show
the season, reason, direction when OPEN, and the next helpful
window or none; admin also shows overnight low, next-24-hour
high, rain chance, and forecast update time. Predicted windows
send no phone alerts.

**D7. Ecobee over local HomeKit, read-only.** Ecobee is not
accepting new cloud developer registrations, and Google and
Alexa offer no supported local route, so the Pi acts as the
HomeKit controller for both thermostats (Home, an ecobee3 lite,
Zone 1; Hall, an ecobee4, Zone 2). Pairing keys live outside the
repo in a private file and are never logged or committed. The
only thermostat request is a read of its accessories; Home
Climate never changes thermostat mode or setpoints. The Pi polls
every five minutes whether or not thermostat season mode is on.
A missing library, pairing file, or network leaves ESP32-only
operation running.

**D8. Ecobee nodes.** The three remote sensors (Kitchen and
Aprtment in Zone 1, My Room in Zone 2 — "Aprtment" is ecobee's
spelling) are full Indoor dashboard nodes with history and count
equally in the indoor temperature average. Their battery percent
is stored separately from ESP32 battery voltage. The two
thermostats start as Other nodes with temperature and humidity
history, excluded from recommendations, while their history is
compared against their remotes: if a thermostat's temperature
proves independent of its remotes, changing its location type to
Indoor promotes it without losing history; if ecobee averages
it, it stays Other. Ecobee humidity never enters the dew-point
calculation; that comes from humidity-bearing ESP32 nodes, and
no fresh ESP32 humidity fails CLOSED. Ecobee nodes get no
firmware offers and are excluded from Update All. Removing an
ecobee node is durable; it is not recreated by the next poll.

**D9. Setpoint suggestions need confirmation.** Settings shows
fresh Home and Hall status from an admin-only route that
refreshes without overwriting unsaved form values. A suggestion
follows the thermostat selected in the form: fresh Heat enables
the heating suggestion only, fresh Cool enables cooling only,
and Off, Auto, or unavailable status disables both. The button
warns that the current setpoint may be a schedule setback such
as Work. Clicking only fills the field; nothing changes until
Save, and normal validation still runs. Heating and cooling
thresholds are never shown as suggestions — the current target
temperature is the setpoint.

**D10. Settings layout.** Season, Banking, and Moisture and rain
cards replace the old Recommendation card; Suspect Sensors and
Notifications remain below. Cards are collapsible and start
collapsed, Reset inserts defaults without saving, validation
errors appear in an in-page popup, and absolute temperatures and
temperature differences convert separately between Fahrenheit
and Celsius. The old open, hold, and dew-point margins are
removed from config, settings, and code.

## Verification

Unit tests: 293 passed on the pushed branch (commit 13398b3),
including season selection, banking, Spring/Fall direction,
vetoes, prediction, forecast caching, ecobee parsing, battery,
database nodes, and dashboard trimming. The public view exposes
no thermostat status, battery percent, device addresses, sensor
types, or firmware versions.

Live on the Pi, Dec 15, 2026: schema 16; both services active;
all five ecobee nodes fresh at five-minute cadence with the
three remotes at 100% battery; both thermostats fresh in Heat;
Winter chosen from forecast because thermostat season mode was
off; public view trimmed; no journal errors. After the
post-restart outdoor cycle, the real-reading verdict was CLOSED
because outdoor air was no longer warmer. Unchanged Settings
Save succeeded, and the public and admin pages and modals looked
correct. No Update All was shown, so ecobee exclusion there was
not live-exercised.

Unit-tested, not live-proved: Summer banking, Spring/Fall
direction choice, Cool-mode suggestions, dust and rain vetoes,
stale or unavailable thermostat fallback, forecast retry and
stale expiry, missing-dew-point fail-closed, and Update All
ecobee exclusion. Thermostat temperature independence is also
unproved; Home and Hall stay Other until history analysis says
otherwise.
