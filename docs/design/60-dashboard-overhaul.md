# Dashboard overhaul (#60) — design

**Status: phased. Phase 1 (public view) implemented Dec 10, 2026.
Admin redesign and settings page to be designed with Jacob.**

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

## Phase 1 verification

- 210 tests pass, including static asset serving via tunnel,
  view history content/validation, and the trimmed `/api/view`
  key set with slug.
- Live Dec 10, 2026: phone and desktop, tunnel and Local Area
  Network (LAN) — layout breakpoints, toggles, modal, landscape
  rotation, favicon, Admin pill gating unchanged.

## Later phases (to design with Jacob)

- Admin pages redesign on the shared stylesheet: status cards,
  alerts/health, new-device pairing, unassigned devices, export
  form, login page.
- Settings page: Pi thresholds/quiet hours, LED brightness and
  color, node/gateway Wi-Fi credentials, assign-device UI (the
  #63 gap), calibration offsets. Gateway Media Access Control
  (MAC) change is high-risk; recovery is button pairing.
