# Plant warning sensor, recommendation groups, Comparisons

## Decisions

- Plant sensor tracked under cover; warnings judge set non-plant warning sensor or outdoor average.
- Auto correction: Recommended Starting Correction until 3 nights, then median actual-minus-forecast.
- Settings chooses recommendation source groups: sensor nodes, Ecobee (including thermostats, humidity included), La Crosse. Save recalculates.
- National Weather Service (NWS) hourly forecasts stored from deploy; no backfill.
- Comparisons Group/Individual: live Latest Snapshot, Differences, Sensor averages. History computed from raw readings for current selection, carry-forward up to 15 minutes. Ranges 4/8/24 hours, 7/30 days.
- Snapshot buckets retained for NWS forecast-versus-outdoor, not Comparisons.
- Graphs: fixed aligned axis ticks, short horizontal labels, major/minor grid, square legend markers.

## Verification

- 357 tests passed.
- Live on Pi: plant Settings, source groups, NWS collection, Group/Individual Comparisons, raw history, graph changes.
