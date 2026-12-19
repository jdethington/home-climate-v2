# Plant freeze warnings (#94)

## Problem

Potted plants (jalapeño, rosemary, basil, and flowers) sit about
10 feet from the back wall under a large Chinese elm. They need
covering before a freezing night, but a warning during the night
is too late and unwanted. The yard may also run warmer or colder
than the National Weather Service (NWS) forecast because of the
wall, tree, pots, and possible cold-air pooling.

## Design

- One outdoor location is assigned to the plants in Settings.
  Assignment is by location slug, so it can move later. The
  default is Back Porch (`back_porch`, node `outdoor1`).
- Settings hold warnings on/off, plant sensor, warn temperature
  (default 40°F), urgent temperature (default 36°F), warning
  hour (default 16), and update hour (default 19).
- A poller in the logging service checks every five minutes.
  From the warning hour until 10 PM it records tonight's NWS
  forecast snapshot for the 6 PM to 8 AM night window.
- Predicted plant low is the NWS overnight low plus a yard
  correction. The correction starts at −8°F. Once three
  comparable nights are recorded it is the median
  actual-minus-forecast low from the last 14 recorded nights,
  with no clamp: a sheltered or cold-pooling yard can differ by
  more than 5°F. Settings shows the correction actually used
  and the auto value; Manual mode uses a Settings correction
  instead of the learned one.
- The first warning sends when the predicted low reaches the
  warn or urgent temperature. Later checks send only on
  escalation or when the predicted low drops at least 1°F.
  Nothing sends at or after 10 PM, and existing quiet hours
  still apply.
- After 8 AM the actual low, its time, and hours below warn,
  urgent, and freezing are recorded from the assigned sensor.
- Forecast recording continues when warnings are disabled, so
  the yard correction keeps learning.
- The admin page shows a Plants section: assigned sensor,
  warning state, thresholds, yard correction and sample count,
  and the latest night. The public page is unchanged.

## Storage

Schema 20 adds `plant_nights`, keyed by night date and sensor
slug. Each row stores the forecast fetch time, forecast low,
hourly forecast, predicted low, yard correction, warning level
and send time, actual low and time, hours below thresholds, and
outcome recording time. A forecast refresh never erases a
recorded outcome or a warning already sent.

## Verification

Unit tests cover the starting correction, learned median,
afternoon warning and deduplication, no overnight warning,
disabled warnings still recording, outcome recording after
8 AM, settings validation, and the admin plants endpoint.
Live verification needs an afternoon check, a warning night,
and the following morning outcome.
