# Data export (#61) — design

**Status: LOCKED Dec 9, 2026 (Jacob); implemented Dec 9, 2026.**
Modules delivered as snippets
at Jacob's "ready"; he types the code. Docs + Pull Request (PR)
after live tests pass.

## Problem

There is no way to download history. The data exists — raw readings
(5-year retention), hourly and daily aggregates (forever) from #62 —
but getting it out means shell access to the Pi and hand-written
queries. Export should be a download from the admin dashboard.

## Decisions

**D1. Admin-only endpoint.** `GET /api/export` behind the #58 admin
gate: Local Area Network (LAN) plus password session, 404 from
outside. Export is bulk home data; it must never be on the public
view surface. Parameters: `resolution=raw|hourly|daily`,
`location=<slug>|all`, `from=YYYY-MM-DD`, `to=YYYY-MM-DD`. The
response is a Comma-Separated Values (CSV) attachment named
`homeclimate-<resolution>-<location>-<from>-<to>.csv`, streamed row
by row so a large raw export never loads into memory.

**D2. Columns.** Raw: `ts,node_id,location,temp_c,humidity,batt_v,
fw_version`. Hourly: `hour,location,temp_avg,temp_min,temp_max,
humidity_avg,sample_count`. Daily: `date,location,temp_avg,
temp_high,temp_low,humidity_avg,sample_count`. The location slug
rides in every row so an all-locations export stays self-describing
in a spreadsheet. NULL values export as empty fields.

**D3. Timestamps stay UTC.** Stored timestamps are UTC ISO strings
and export as-is. Converting to local time would make rows ambiguous
across daylight-saving boundaries; spreadsheets parse ISO fine.

**D4. Range rules.** From/to dates are inclusive. Defaults when
omitted: the last 30 days. Invalid dates, from after to, unknown
resolution or location return 400. Raw export is capped at 366 days:
raw retention is 5 years at ~1,440 rows/day across 5 nodes, so an
uncapped raw export is a multi-million-row download; a year
(~525k rows) is already generous. Hourly and daily are small
forever and uncapped.

**D5. Admin form, no public UI.** The admin dashboard gains a small
export form: resolution dropdown, location dropdown (All plus the
five locations, server-rendered), from/to date pickers defaulting
to the last 30 days, Download button. Nothing on the public view
page.

## Modules

1. **Database export query.** Generator over the three tables with
   location join, range and location filtering, tests.
2. **Endpoint + form.** `/api/export` with validation and streaming
   CSV response, admin dashboard form, tests (auth gate, validation,
   CSV content, filename).
3. **Docs + PR** after live tests pass.

## Verification plan

- Full test suite green after each module.
- Live: download each resolution from the admin dashboard, open in
  a spreadsheet, spot-check rows against the database; confirm the
  tunnel gets 404 on `/api/export`; confirm an over-cap raw range
  returns 400.

## Verification

- 207 tests pass, including export query bounds/filtering and
  endpoint content, validation, and gating tests.
- Live Dec 9, 2026: downloads at all three resolutions from the
  admin form, location filtering, over-cap raw range pops up a
  warning in the form (server 400 as backstop), tunnel gets 404
  on `/api/export`.

## Out of scope

- JSON or other formats; scheduled/automatic exports.
- Export from the public view page.
- Events, alerts, or device tables — readings only.
