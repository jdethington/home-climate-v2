# Dashboard auth (#58) — design

**Status: LOCKED Dec 8, 2026 (Jacob); implemented Dec 8, 2026.**
Modules 1–3 delivered as snippets at Jacob's "ready" and verified
live on the Pi (193 tests pass); Module 4 is this docs update plus
the pull request.

## Problem

The Flask dashboard (`pi/dashboard.py`, `0.0.0.0:5000`) has no
authentication. It is reachable on the Local Area Network (LAN) and through the Cloudflare
quick tunnel, so anyone with the tunnel URL can view home data and hit
the state-changing endpoints (Over-The-Air (OTA) update, remove device, name device,
acknowledge). There is no `test_dashboard.py` yet.

Routes today: `GET /`, `/api/status`, `/api/history`;
`POST /api/update/<node_id>`, `/api/remove/<mac>`, `/api/acknowledge`,
`/api/name`; `GET /firmware/<path:filename>` (nodes download firmware
here directly — they cannot log in).

## Access model (Jacob's design)

- **View page (`/`) + public API** — accessible anywhere (LAN and
  tunnel), no password. Shows recommendations (verdict + reasons),
  C/F toggle, node cards (temp + Relative Humidity (RH)), an 8-hour graph, and a 24-hour
  graph of average indoor vs outdoor temp/RH. An **Admin button is
  rendered only for LAN requests**; from outside there is no admin or
  login button and nothing hinting admin exists.
- **Admin page (`/admin`) + POST endpoints** — **LAN-only and
  password-protected** (defense in depth). The current full dashboard
  moves here. Node changes (OTA update, remove, name, acknowledge)
  live here.
- **Firmware download (`/firmware/<file>`)** — LAN-only, so the view
  page is the only thing reachable from outside. Nodes download over
  the LAN, so OTA is unaffected (test OTA carefully after deploy).
- From outside, admin and firmware return **404** (does not confirm
  admin exists).

### How LAN vs tunnel is detected

A LAN device connects directly (source IP `192.168.0.x`). A tunnel
request is forwarded by cloudflared on the Pi (source IP `127.0.0.1`)
and carries Cloudflare headers (`CF-Connecting-IP`, `Cf-Ray`). Admin
is allowed only when the source IP is in the configured LAN subnet
**and** no Cloudflare headers are present. An outside attacker cannot
fake a LAN source IP, and cannot strip headers Cloudflare adds; the
header check also covers cloudflared ever moving off the Pi onto
another LAN machine. Do not add Flask `ProxyFix` — `request.remote_addr`
must stay the real Transmission Control Protocol (TCP) peer for this check to mean anything.

Because the login page itself is LAN-only, internet brute-force
against admin is cut off entirely; Cross-Site Request Forgery (CSRF)
is blocked by the SameSite=Lax session cookie.

## Decisions

- **D1 — Mechanism.** Single shared password + Flask session cookie,
  with a login page (`/login`, LAN-only like admin). One password for
  the household. (Per-user accounts and HTTP Basic Auth rejected:
  overkill / poor fit with the fetch-based UI. View-only vs admin
  roles are out of scope for v1 — the view page is public instead.)
- **D2 — Access model.** As above: view public anywhere; admin
  LAN-only + password; POST LAN-only + password; firmware LAN-only;
  outside admin/firmware → 404; Admin button on the view page for LAN
  requests only.
- **D3 — Secret storage + unconfigured behavior.** Password stored as
  a hash (werkzeug `generate_password_hash` / `check_password_hash`),
  Flask secret key for signing session cookies — both as env vars
  (`DASHBOARD_PASSWORD_HASH`, `DASHBOARD_SECRET_KEY`) via systemd
  override, same pattern as `NTFY_TOPIC`, never in the repo. Jacob
  generates the hash with a one-liner and sets the override.
  **Unconfigured (Jacob, Dec 8):** if the env vars are not set, the
  dashboard runs, the view page works, and admin is **disabled**
  (locked — no login possible) with a loud warning in the journal.
  Deploy code first, set secrets after, restart to enable admin.
  Flask needs a secret key to use sessions at all, so unconfigured it
  falls back to a temporary random key (sessions do not survive
  restart until the real key is set).
- **D4 — Session lifetime + cookie flags.** **Sliding inactivity
  expiry, 90 days** (Jacob, Dec 8): the session stays valid while
  admin is used at least once every 90 days; each admin use refreshes
  the deadline. Normal use never prompts for login again; a forgotten
  or stolen session dies after 90 days unused. (Literal never-expire
  rejected: indefinite bearer-token validity, and browsers cap cookie
  lifetime ~400 days anyway.) Configurable via `dashboard.session_days`
  (default 90). Cookie: `HttpOnly`, `SameSite=Lax`, `Secure` off so
  LAN HTTP login works (the tunnel is already HTTPS).
- **D5 — Brute-force protection.** Login rate limiting is optional /
  lower priority now that the login page is LAN-only (internet cannot
  reach it). Kept in the hardening module as a nice-to-have against
  LAN brute-force; a strong password does the real work.
- **D6 — CSRF.** `SameSite=Lax` (D4) blocks the session cookie on
  cross-site POSTs, covering the realistic CSRF attack for v1 (a
  malicious site visited from the LAN trying to POST to the Pi).
  Per-session CSRF token is later hardening if wanted.
- **D7 — Logged-out / outside responses.** View page needs no auth.
  Logged-out POST (from LAN) → **401 JSON** (the frontend fetch
  expects JSON; a redirect to an HTML login page would break it).
  Admin/firmware from outside → **404**. `/admin` from LAN while
  logged out → redirect to `/login`.
- **D8 — Public API + graphs.** Trimmed public endpoint (`/api/view`)
  returning only what the view page displays (verdict + reasons, node
  temp/RH, graph data); full `/api/status` stays behind admin auth
  (it also carries MACs, firmware versions, unassigned devices, health
  state). Averages endpoint buckets raw readings and averages across
  indoor locations (backdoor/desk/pantry) and outdoor locations
  (back_porch/backyard) for indoor-avg vs outdoor-avg temp/RH series
  over 8 h and 24 h. (Overlaps #60 dashboard overhaul; folded into
  #58 because Jacob asked for these graphs on the view page.)
- **Config.** `dashboard.lan_subnet` (default `192.168.0.0/24`) and
  `dashboard.session_days` (default 90) in config.yaml, added to
  `pi/config.py` OPTIONAL validation. Secrets stay in env vars (D3).

## Module plan

1. **Auth core + admin gate.** Password-hash check, secret key
   (env var + ephemeral fallback + warning), `/login` + `/logout`
   routes and login template, session with sliding expiry, LAN-only
   check (source IP in subnet + no Cloudflare headers) gating
   `/admin`, POST endpoints, and `/firmware`; current dashboard
   served at `/admin`; 401 for logged-out POST, 404 for outside
   admin/firmware; config validation for `dashboard.lan_subnet` /
   `dashboard.session_days`; `pi/tests/test_dashboard.py`; logout
   link on admin. Unconfigured → admin disabled + loud warning.
2. **View-only page.** Public `/` template (verdict + reasons, C/F
   toggle, node cards temp/RH, Admin button for LAN requests only),
   trimmed `/api/view`, averages endpoint + 8 h / 24 h
   indoor-vs-outdoor temp/RH graphs.
3. **Hardening.** Cookie-flag and session-lifetime wiring verified,
   optional login rate limiting.
4. **Docs + PR.** README "Dashboard auth (#58)" section, PR text
   (Closes #58). After live tests pass (Jacob's rule).

Deploy per module: commit + push, pull on the Pi, restart
`homeclimate-dashboard`. Set the systemd override env vars before
expecting admin login to work (D3); until then admin is disabled and
the view page still works.

## Verification (live, after deploy)

- View page loads from LAN and via tunnel with no login; Admin button
  present on LAN, absent via tunnel.
- `/admin` via tunnel → 404. `/admin` via LAN → login → admin works.
  Wrong password rejected.
- POST via tunnel → 404. POST via LAN logged out → 401. POST via LAN
  logged in → works (e.g. acknowledge, or a harmless rename check).
- Firmware download via LAN works and a node OTA still completes;
  firmware via tunnel → 404.
- Session survives browser restart; no re-login during normal use.
- Unconfigured (env vars unset): view works, admin locked, warning in
  journal. After setting override + restart: admin login works.
- Full Pi test suite passes, including new `test_dashboard.py`.

## Known limits / out of scope

- **#69 Message Queuing Telemetry Transport (MQTT) broker auth** is the Phase 10 companion (Mosquitto is
  currently anonymous). Separate surface — gateway firmware would
  need MQTT credentials — so #58 is dashboard-only; #69 follows.
- Single shared password: no per-user accounts, no view/admin roles
  (view is public instead). Revoking a session means changing the
  password or rotating the secret key (logs out every device).
- LAN detection assumes cloudflared forwards from the Pi (localhost)
  or that Cloudflare headers are present; the combined IP + header
  check covers cloudflared moving to another LAN machine. A different
  tunnel/proxy setup would need this re-checked.
- `Secure` cookie flag off (LAN HTTP login); session cookie travels
  in plaintext on the LAN. Tunnel traffic is HTTPS.
