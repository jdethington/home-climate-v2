# Dashboard overhaul (#60) — design

**Status: phased. Phase 1 (public view) and Phase 2 (admin
console + login) implemented Dec 10, 2026. Settings backend
(Phase 3) to be designed with Jacob.**

Modules delivered as snippets at Jacob's "ready"; he types the
code. Docs + Pull Request (PR) after live tests pass, referencing
#60 until the last phase closes it.

## Problem

The dashboard "looks terrible": unstyled white pages, inline
Cascading Style Sheets (CSS) and JavaScript in the HTML, no
mobile layout. The v1 page (home-climate-esp32) already had a
good look — dark slate theme, pill unit toggle, card grid — so
the redesign starts from v1 and goes mobile-first.

## Decisions

**D1. Phases.** Public view first, then admin pages, then the
settings page. Each phase merges on its own; the issue closes
with the last one.

**D2. Separate static assets.** CSS and JavaScript move out of
the HTML into `pi/static/` (Jacob: "it makes the html look
cleaner"). `style.css` is the shared theme every page adopts;
each page gets its own script (`view.js`, later `admin.js`).
Templates link them with a `?v=N` cache-buster bumped on change.
Static files are public through the tunnel; they contain no data.

**D3. Layout (public view).** Mobile-first single column;
Averages card and each chart span the full row at every width;
labeled Indoor/Outdoor columns, side by side above 640px, cards
two-across per column above 900px; stale cards (no reading in
15 minutes) dimmed and sorted last in their column. Verdict
banner with reasons inside. Fahrenheit is the default unit on
all pages (stored preference still wins).

**D4. Chart interactions.** Temperature/Humidity toggle drives
both averages charts (two lines each, no dual-axis four-line
chart). Tapping a sensor card opens its last-24-hours chart in a
full-width modal; tapping a graph card on mobile opens that
chart bigger in the same modal so rotating to landscape grows
it. No forced fullscreen or orientation lock — tried, looks bad,
and fights normal web design (Jacob, Dec 10, 2026).

**D5. Public history endpoint.** The modal needs per-sensor
history, but `/api/history` is admin-gated. New
`GET /api/view/history?location=<slug>&hours=24` (1–72 hours)
returns timestamps, temperature, humidity only, and `/api/view`
sensors carry their slug. Same trimmed-public-surface rule as
#58: no Media Access Control (MAC) addresses, firmware, or
health state.

**D6. Admin is a console, not a view page (Jacob, Dec 10, 2026).**
Health and settings only: no graph cards, no averages, no
Update Now (a page refresh does the same). Semantic
`header`/`main`/`footer` on all pages; `view.html` adopts it
next time it is touched. Recommendation is one line above
System health, reasons in a click-opened modal. Health summary
stat cards, compact node rows (status dot, meta line, temp,
last seen) with a persisted Rows/Cards toggle, new/unassigned
devices as rows with an Assign modal, Export data as a header
button opening the download modal, mobile nav behind a ☰ at
the top-right of the header.

**D7. Node settings modal.** Row click or ⚙ opens it. Everything
renders now, wired as backend lands: name (new admin-only
`POST /api/location/name`), firmware update on the Firmware
line, Remove, 24h graph behind a button (modal capped at 90vh
and scrolls), and info rows work in Phase 2. Location, zone,
temperature offset, display number, reading interval, and
Forget are disabled with a Phase 3 note. Gateway update button
arrives with #57.

**D8. Login + favicon.** Login adopts the shared stylesheet and
semantic structure, with a Show/Hide password toggle
(`login.js`). Favicon is transparent; `/favicon.ico` serves the
same SVG so the browser's default request does not 404.

## Phase 1 verification

- 210 tests pass, including static asset serving via tunnel,
  view history content/validation, and the trimmed `/api/view`
  key set with slug.
- Live Dec 10, 2026: phone and desktop, tunnel and Local Area
  Network (LAN) — layout breakpoints, toggles, modal, landscape
  rotation, favicon, Admin pill gating unchanged.

## Phase 2 verification

- 213 tests pass, including admin asset/semantic markup,
  location rename (including tunnel 404), and the themed login
  page.
- Live Dec 10, 2026 on the LAN: health stats, rows/cards
  toggle, hamburger mobile-only, settings modal fits and
  scrolls, graph on tap, export modal, reasons modal, login
  theme and Show/Hide password. Firmware-line update button
  untested live — all nodes up to date; first real test is the
  next firmware publish.

## Later phases (to design with Jacob)

- Phase 3 settings backend: temperature offset (calibration
  moves from `config.yaml` into the database), location/zone
  change, display number, reading interval, Forget, Pi
  thresholds/quiet hours, LED brightness and color,
  node/gateway Wi-Fi credentials, assign-device UI (the #63
  gap). Gateway MAC change is high-risk; recovery is button
  pairing.
