"""
Dashboard (issue #13): live status + history graphs, served by Flask.

Reads the SQLite database for status and history; the current
recommendation + reasons come from latest_recommendation, written every
cycle by the logging service (CLOSED with no reasons before the first
reading). No ordering worry — the dashboard's own Database() call runs the migration,
so the table exists whichever service starts first.
History graphs come from the readings table. 
Version-checked Over-The-Air (OTA) updates (issue #19): the dashboard compares each node's fw_version against the
published manifest and shows an "Update to <version>" button when one is
available; one click publishes {"ota": true, "url": ...} to
homeclimate/cmd/<node-id> via paho's publish.single — no persistent MQTT
client here; the node downloads the firmware from the URL itself and
answers ota_ready on homeclimate/status/<node-id> while it updates.
"""

import csv
import hashlib
import io
import ipaddress
import os
import secrets
import sqlite3
import time
import json
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, Response, render_template, jsonify, redirect, request, send_from_directory, abort, session, url_for
from werkzeug.security import check_password_hash
from database import (Database, EXPORT_COLUMNS, HISTORY_BUCKET_SECONDS, SETTING_DEFAULTS)
from paho.mqtt import publish as mqtt_publish

from healthcheck import load_state, acknowledge_episode, save_state, load_nan_state, format_nan_duration, parse_ts
from config import ConfigError, load_config
from comparisons import COMPARISONS
from lacrosse import SENSORS as LACROSSE_SENSORS
from plants import effective_correction_c
from recommendation import ZoneSample, average_zone_samples


app = Flask(__name__)
try:
    config = load_config()
except ConfigError as e:
    print(f"Config error: {e}", flush=True)
    raise SystemExit(1)


@app.context_processor
def _static_url():
    """Version static assets by file modification time.

    Editing a CSS or JavaScript file changes its URL, so local
    previews and Pi deploys never serve a stale cached copy and
    nobody has to remember a manual version bump.
    """
    def static_url(filename):
        path = os.path.join(app.static_folder, filename)
        try:
            version = int(os.path.getmtime(path))
        except OSError:
            version = 0
        return url_for("static", filename=filename, v=version)
    return {"static_url": static_url}

def load_manifest(filename="version.json"):
    """Read a published firmware manifest from pi/firmware.

    Nodes use version.json; the gateway has its own
    gateway-version.json so the two binaries can never be mixed up
    (issue #57). Returns the manifest dict (version, file, md5), or
    None if that firmware has not been published yet.
    """
    path = os.path.join(FIRMWARE_DIR, filename)
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

DB_PATH = config["database"]["path"]

MQTT_HOST = config["mqtt"]["host"]
MQTT_PORT = config["mqtt"]["port"]

FIRMWARE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            config.get("firmware", {}).get("dir", "firmware"))

# --- Admin auth (issue #58) ---
# The view page (Module 2) is public; everything else -- the admin
# page, the full status API, state-changing endpoints, firmware
# download -- is reachable only from the Local Area Network (LAN)
# and, for admin actions, only with the password session. Requests
# arriving through the Cloudflare tunnel carry Cloudflare headers
# and come from cloudflared on this machine, so they never pass the
# LAN check and get a plain 404: from outside, admin does not
# appear to exist.
#
# Secrets come from the environment (systemd override on the Pi),
# never the repo. If the password hash is unset, admin login is
# disabled (locked) with a loud warning, so code can deploy before
# secrets are configured. If the secret key is unset, an ephemeral
# one is generated: sessions work but die on restart.
DASHBOARD_PASSWORD_HASH = os.environ.get("DASHBOARD_PASSWORD_HASH")
_secret_key = os.environ.get("DASHBOARD_SECRET_KEY")
if _secret_key:
    app.secret_key = _secret_key
else:
    app.secret_key = secrets.token_hex(32)
    print("WARNING: DASHBOARD_SECRET_KEY not set -- using an ephemeral "
          "session key; logins will not survive a dashboard restart.",
          flush=True)
if not DASHBOARD_PASSWORD_HASH:
    print("WARNING: DASHBOARD_PASSWORD_HASH not set -- admin login is "
          "DISABLED until it is configured.", flush=True)

_dashboard_cfg = config.get("dashboard", {})
# Sliding inactivity expiry: require_admin re-issues the cookie on
# every admin request, so normal use never re-prompts, but a
# session unused for session_days dies.
app.permanent_session_lifetime = timedelta(
    days=_dashboard_cfg.get("session_days", 90))
app.config["SESSION_COOKIE_HTTPONLY"] = True
# SameSite=Lax is the Cross-Site Request Forgery (CSRF) defense: a
# malicious site visited on the LAN cannot make the browser attach
# this cookie to a forged POST, so the Pi sees a logged-out request.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# No Secure flag: admin is served over plain HTTP on the LAN only;
# the tunnel (HTTPS) never reaches admin routes.
LAN_NETWORK = ipaddress.ip_network(
    _dashboard_cfg.get("lan_subnet", "192.168.0.0/24"))

# Login rate limiting (issue #58, Module 3): login is LAN-only,
# but a compromised device on the LAN could still guess the
# password. After LOGIN_MAX_ATTEMPTS failures from one address,
# login locks for that address for the lockout period. State is
# in memory only: a dashboard restart clears it, which is fine
# for this threat. Failures and lockouts print to the journal.
LOGIN_MAX_ATTEMPTS = _dashboard_cfg.get("login_max_attempts", 5)
LOGIN_LOCKOUT_SECONDS = _dashboard_cfg.get("login_lockout_minutes", 10) * 60
_failed_logins = {}       # remote_addr -> [monotonic failure times]
_login_locked_until = {}  # remote_addr -> monotonic unlock time


def _login_lockout_remaining(addr):
    """Seconds left on this address's login lockout, or 0."""
    return max(0, _login_locked_until.get(addr, 0) - time.monotonic())


def _record_failed_login(addr):
    now = time.monotonic()
    failures = [t for t in _failed_logins.get(addr, [])
                if now - t < LOGIN_LOCKOUT_SECONDS]
    failures.append(now)
    _failed_logins[addr] = failures
    print(f"Failed admin login from {addr} "
          f"({len(failures)}/{LOGIN_MAX_ATTEMPTS})", flush=True)
    if len(failures) >= LOGIN_MAX_ATTEMPTS:
        _login_locked_until[addr] = now + LOGIN_LOCKOUT_SECONDS
        _failed_logins[addr] = []
        print(f"Admin login locked for {addr} for "
              f"{LOGIN_LOCKOUT_SECONDS // 60} minutes", flush=True)


def is_lan_request():
    """True if this request came from the LAN, not the tunnel.

    Tunnel requests arrive from cloudflared on this machine and
    carry Cloudflare headers (CF-Connecting-IP / Cf-Ray); neither
    the headers nor a LAN source address can be faked from
    outside. Loopback without Cloudflare headers (curl on the Pi
    itself) counts as LAN, as do IPv6 link-local / private sources
    so mDNS access keeps working.
    """
    if request.headers.get("CF-Connecting-IP") or request.headers.get("Cf-Ray"):
        return False
    try:
        addr = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        return addr in LAN_NETWORK
    return addr.is_link_local or addr.is_private


def _admin_session_ok():
    return bool(session.get("admin"))


def require_admin(api=False):
    """Gate a route: LAN-only, then password session.

    Outside the LAN: 404. On the LAN without a session: API routes
    get 401 JSON, page routes redirect to the login page.
    """
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not is_lan_request():
                abort(404)
            if not _admin_session_ok():
                if api:
                    return jsonify({"ok": False,
                                    "error": "login required"}), 401
                return redirect(url_for("login"))
            session.permanent = True
            session.modified = True  # sliding expiry: re-issue cookie
            return view(*args, **kwargs)
        return wrapped
    return decorator


def lan_only(view):
    """Gate a route to the LAN only (404 from outside)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not is_lan_request():
            abort(404)
        return view(*args, **kwargs)
    return wrapped


@app.after_request
def _security_headers(response):
    # nosniff: browsers must not guess content types.
    # DENY framing: admin cannot be clickjacked inside a frame.
    # no-referrer: the tunnel hostname must not leak to the
    # Chart.js Content Delivery Network (CDN), or anywhere, in a
    # Referer header.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.route("/")
def index():
    # Public view page (issue #58, Module 2): the only page
    # reachable from outside the LAN. The Admin button renders
    # only for LAN requests; from the tunnel there is no sign
    # admin exists.
    return render_template("view.html", is_lan=is_lan_request())


@app.route("/admin")
@require_admin()
def admin():
    db = Database(DB_PATH)
    try:
        locations = db.get_locations()
    finally:
        db.close()
    today = datetime.now(timezone.utc).date()
    return render_template(
        "index.html", locations=locations, is_lan=is_lan_request(),
        export_from=(today - timedelta(days=30)).isoformat(),
        export_to=today.isoformat())

# Editable setting ranges (issue #60 Phase 3). Temperatures are
# Celsius differences, as stored.
SETTING_RANGES = {
    "seasonal.forecast_winter_high_c": (-20, 60),
    "seasonal.forecast_summer_high_c": (-20, 60),
    "seasonal.forecast_summer_low_c": (-20, 60),
    "seasonal.open_difference_c": (0, 25 / 9),
    "seasonal.winter_heating_setpoint_c": (0, 40),
    "seasonal.winter_comfort_high_c": (0, 40),
    "seasonal.summer_cooling_setpoint_c": (0, 40),
    "seasonal.summer_comfort_low_c": (0, 40),
    "seasonal.cooling_dewpoint_difference_c": (-50 / 9, 50 / 9),
    "seasonal.warming_dewpoint_high_c": (-20, 35),
    "seasonal.rain_chance_limit": (0, 100),
    "data_quality.suspect_indoor_c": (0.1, 30),
    "data_quality.suspect_outdoor_c": (0.1, 30),
    "data_quality.suspect_nws_c": (0.1, 30),
    "data_quality.suspect_stuck_hours": (1, 168),
    "data_quality.suspect_stuck_c": (0, 5),
    "ntfy.quiet_start": (0, 23),
    "ntfy.quiet_end": (0, 23),
    "plants.warn_temp_c": (-20, 25),
    "plants.urgent_temp_c": (-20, 25),
    "plants.warning_hour": (0, 23),
    "plants.update_hour": (0, 23),
    "plants.manual_correction_c": (-20, 20),
    "plants.starting_correction_c": (-20, 20),
}
SETTING_INTEGERS = {
    "data_quality.suspect_stuck_hours",
    "ntfy.quiet_start",
    "ntfy.quiet_end",
    "plants.warning_hour",
    "plants.update_hour",
}
SETTING_CHOICES = {
    "seasonal.season": ("auto", "winter", "spring_fall", "summer"),
    "seasonal.overriding_thermostat": ("Home", "Hall"),
    "plants.correction_mode": ("auto", "manual"),
    "plants.warning_basis": ("sensor", "average"),
}


# --- Comparisons page (issue #68, Module 5) ---
# Admin-only and read-only. Current remains the only official
# recommendation; this page only explains stored candidate
# snapshots beside it. Five-minute snapshots are summarized from
# the full range, while chart points are downsampled so a 30-day
# request stays bounded on the Pi.
COMPARISON_RANGES = {4: 5, 8: 5, 24: 5, 168: 30, 720: 180}  # hours: chart bucket minutes
COMPARISON_DISAGREEMENT_LIMIT = 50


def _comparison_definitions(db):
    """Stored definitions plus code definitions not stored yet.

    A definition is stored with its first snapshot. Listing the
    code registry too keeps the page useful immediately after a
    future comparison is deployed, before its first bucket.
    Stored labels win because they are the labels beside history.
    """
    definitions = {}
    for definition in COMPARISONS:
        definitions[definition.id] = {
            "id": definition.id,
            "title": definition.title,
            "description": definition.description,
            "baseline_label": definition.baseline_label,
            "candidate_label": definition.candidate_label,
            "candidate_kind": definition.candidate_kind,
            "created_at": None,
        }
    for row in db.get_comparison_definitions():
        definitions[row["id"]] = row
    return list(definitions.values())


def _parse_snapshot_ts(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _snapshot_side(snapshot, side):
    """One side of a snapshot in page-ready nested form."""
    if snapshot is None:
        return None
    result = {
        "state": snapshot.get(f"{side}_state"),
        "direction": snapshot.get(f"{side}_direction"),
        "reasons": snapshot.get(f"{side}_reasons") or [],
    }
    for zone in ("indoor", "outdoor"):
        result[zone] = {
            "temp_c": snapshot.get(f"{side}_{zone}_temp_c"),
            "humidity": snapshot.get(f"{side}_{zone}_humidity"),
            "dewpoint_c": snapshot.get(f"{side}_{zone}_dewpoint_c"),
            "sensor_count": snapshot.get(
                f"{side}_{zone}_sensor_count") or 0,
        }
    return result


def _latest_comparison_snapshot(snapshot):
    if snapshot is None:
        return None
    return {
        "ts": snapshot.get("ts"),
        "bucket_ts": snapshot.get("bucket_ts"),
        "season": snapshot.get("season"),
        "baseline": _snapshot_side(snapshot, "baseline"),
        "candidate": _snapshot_side(snapshot, "candidate"),
    }


def _average(values):
    values = [value for value in values if value is not None]
    return sum(values) / len(values) if values else None


def _comparison_summary(snapshots, expected_buckets):
    """Agreement from observed buckets only; gaps stay unknown."""
    observed = len(snapshots)
    agreement = sum(
        1 for row in snapshots
        if row["baseline_state"] == row["candidate_state"])
    disagreement = observed - agreement
    unknown = max(0, expected_buckets - observed)

    def percent(part):
        return (100.0 * part / observed) if observed else None

    def temp_diff(zone):
        return _average([
            row[f"candidate_{zone}_temp_c"] - row[f"baseline_{zone}_temp_c"]
            for row in snapshots
            if row.get(f"candidate_{zone}_temp_c") is not None
            and row.get(f"baseline_{zone}_temp_c") is not None
        ])

    baseline_open = sum(
        1 for row in snapshots if row["baseline_state"] == "OPEN")
    candidate_open = sum(
        1 for row in snapshots if row["candidate_state"] == "OPEN")
    return {
        "expected_buckets": expected_buckets,
        "observed_buckets": observed,
        "unknown_buckets": unknown,
        "coverage_percent": (
            100.0 * observed / expected_buckets if expected_buckets else None),
        "agreement_buckets": agreement,
        "agreement_minutes": agreement * 5,
        "agreement_percent": percent(agreement),
        "disagreement_buckets": disagreement,
        "disagreement_minutes": disagreement * 5,
        "disagreement_percent": percent(disagreement),
        "unknown_minutes": unknown * 5,
        "baseline_open_buckets": baseline_open,
        "baseline_open_minutes": baseline_open * 5,
        "baseline_open_percent": percent(baseline_open),
        "candidate_open_buckets": candidate_open,
        "candidate_open_minutes": candidate_open * 5,
        "candidate_open_percent": percent(candidate_open),
        "average_indoor_temp_diff_c": temp_diff("indoor"),
        "average_outdoor_temp_diff_c": temp_diff("outdoor"),
    }


def _comparison_points(snapshots, start, hours):
    """Downsampled chart points; missing chart buckets are nulls.

    1 day keeps every five-minute snapshot. 7 days averages
    30-minute buckets and 30 days averages three-hour buckets.
    OPEN and agreement values are fractions of observed snapshots
    in the bucket, never fractions that pretend gaps were known.
    """
    bucket_minutes = COMPARISON_RANGES[hours]
    bucket_count = hours * 60 // bucket_minutes
    grouped = [[] for _ in range(bucket_count)]
    for row in snapshots:
        bucket = _parse_snapshot_ts(row.get("bucket_ts"))
        if bucket is None:
            continue
        index = int((bucket - start).total_seconds() // (bucket_minutes * 60))
        if 0 <= index < bucket_count:
            grouped[index].append(row)

    points = []
    for index, rows in enumerate(grouped):
        ts = start + timedelta(minutes=index * bucket_minutes)
        point = {
            "ts": ts.isoformat(timespec="seconds"),
            "observed_buckets": len(rows),
            "expected_buckets": bucket_minutes // 5,
        }
        for side in ("baseline", "candidate"):
            for zone in ("indoor", "outdoor"):
                for field in ("temp_c", "dewpoint_c"):
                    point[f"{side}_{zone}_{field}"] = _average([
                        row.get(f"{side}_{zone}_{field}") for row in rows])
            point[f"{side}_open_fraction"] = (
                sum(1 for row in rows if row[f"{side}_state"] == "OPEN")
                / len(rows) if rows else None)
        for zone in ("indoor", "outdoor"):
            point[f"{zone}_temp_diff_c"] = _average([
                row[f"candidate_{zone}_temp_c"]
                - row[f"baseline_{zone}_temp_c"]
                for row in rows
                if row.get(f"candidate_{zone}_temp_c") is not None
                and row.get(f"baseline_{zone}_temp_c") is not None
            ])
        point["agreement_fraction"] = (
            sum(1 for row in rows
                if row["baseline_state"] == row["candidate_state"])
            / len(rows) if rows else None)
        points.append(point)
    return points


def _comparison_disagreements(snapshots):
    """Contiguous disagreement periods, recent first and capped.

    Adjacent five-minute buckets with the same two states form
    one period. A missing bucket breaks the period because what
    happened in the gap is unknown. Reasons are the unique
    reasons seen during the period, capped for display.
    """
    periods = []
    current = None
    previous_bucket = None
    for row in snapshots:
        bucket = _parse_snapshot_ts(row.get("bucket_ts"))
        disagree = row["baseline_state"] != row["candidate_state"]
        same_period = (
            current is not None and disagree and bucket is not None
            and previous_bucket is not None
            and bucket - previous_bucket == timedelta(minutes=5)
            and current["baseline_state"] == row["baseline_state"]
            and current["candidate_state"] == row["candidate_state"])
        if not same_period:
            if current is not None:
                periods.append(current)
                current = None
            if disagree and bucket is not None:
                current = {
                    "start_ts": row["bucket_ts"],
                    "end_ts": row["bucket_ts"],
                    "buckets": 0,
                    "baseline_state": row["baseline_state"],
                    "candidate_state": row["candidate_state"],
                    "baseline_direction": row.get("baseline_direction"),
                    "candidate_direction": row.get("candidate_direction"),
                    "baseline_reasons": [],
                    "candidate_reasons": [],
                }
        if current is not None and disagree:
            current["end_ts"] = row["bucket_ts"]
            current["buckets"] += 1
            current["baseline_direction"] = row.get("baseline_direction")
            current["candidate_direction"] = row.get("candidate_direction")
            for side in ("baseline", "candidate"):
                for reason in row.get(f"{side}_reasons") or []:
                    reasons = current[f"{side}_reasons"]
                    if reason not in reasons and len(reasons) < 4:
                        reasons.append(reason)
        previous_bucket = bucket
    if current is not None:
        periods.append(current)
    for period in periods:
        period["minutes"] = period["buckets"] * 5
    recent = list(reversed(periods[-COMPARISON_DISAGREEMENT_LIMIT:]))
    return {
        "total": len(periods),
        "returned": len(recent),
        "truncated": len(periods) > len(recent),
        "periods": recent,
    }


@app.route("/admin-view")
def admin_view():
    db = Database(DB_PATH)
    try:
        locations = db.get_locations()
    finally:
        db.close()
    today = datetime.now(timezone.utc).date()
    return render_template(
        "index.html", locations=locations, read_only=True, is_lan=is_lan_request(),
        export_from=(today - timedelta(days=30)).isoformat(),
        export_to=today.isoformat())


@app.route("/api/plants")
@require_admin(api=True)
def plants_api():
    """Admin plant status (#94): assignment, tonight, recent nights."""
    db = Database(DB_PATH)
    try:
        settings = db.get_settings()
        slug = settings["plants.sensor_slug"]
        choices = db.get_plant_sensor_choices()
        sensor = next(
            (item for item in choices if item["slug"] == slug), None)
        nights = db.get_plant_nights(slug, limit=30)
    finally:
        db.close()
    correction_c, sample_count, auto_c = effective_correction_c(
        settings, nights)
    return jsonify({
        "ok": True,
        "enabled": settings["plants.enabled"],
        "sensor": sensor,
        "warn_temp_c": settings["plants.warn_temp_c"],
        "urgent_temp_c": settings["plants.urgent_temp_c"],
        "warning_hour": settings["plants.warning_hour"],
        "update_hour": settings["plants.update_hour"],
        "yard_correction_c": correction_c,
        "auto_correction_c": auto_c,
        "correction_mode": settings["plants.correction_mode"],
        "yard_sample_count": sample_count,
        "latest": nights[0] if nights else None,
        "recent": nights[:7],
    })


@app.route("/comparisons")
def comparisons_page():
    return render_template("comparisons.html", is_lan=is_lan_request())


@app.route("/api/comparisons")
def comparisons_api():
    """One comparison's latest snapshot and bounded history."""
    try:
        hours = int(request.args.get("hours", "24"))
    except ValueError:
        hours = 0
    if hours not in COMPARISON_RANGES:
        return jsonify({
            "ok": False,
            "error": "hours must be 24, 168, or 720",
        }), 400

    db = Database(DB_PATH)
    try:
        definitions = _comparison_definitions(db)
        requested = request.args.get("comparison")
        definition = next(
            (row for row in definitions if row["id"] == requested), None)
        if requested and definition is None:
            return jsonify({
                "ok": False,
                "error": "unknown comparison",
            }), 404
        if definition is None:
            definition = definitions[0] if definitions else None
        if definition is None:
            return jsonify({
                "ok": True,
                "definitions": [],
                "definition": None,
                "hours": hours,
                "latest": None,
                "summary": _comparison_summary([], hours * 12),
                "points": [],
                "disagreements": {"total": 0, "returned": 0, "truncated": False, "periods": []
                },
            })
        now = datetime.now(timezone.utc)
        end_bucket = now.replace(
            minute=(now.minute // 5) * 5, second=0, microsecond=0)
        expected = hours * 12
        start_bucket = end_bucket - timedelta(minutes=(expected - 1) * 5)
        rows = db.get_comparison_snapshots(
            definition["id"], since=start_bucket, until=now,
            limit=expected + 12)
        snapshots = []
        points, summary = _raw_comparison_history(
            db, hours, start_bucket, end_bucket)
        latest = db.get_latest_comparison_snapshot(definition["id"])
    finally:
        db.close()

    return jsonify({
        "ok": True,
        "definitions": definitions,
        "definition": definition,
        "hours": hours,
        "window_start": start_bucket.isoformat(timespec="seconds"),
        "window_end": end_bucket.isoformat(timespec="seconds"),
        "chart_bucket_minutes": COMPARISON_RANGES[hours],
        "latest": _latest_comparison_snapshot(latest),
        "summary": summary,
        "points": points,
        "disagreements": {"total": 0, "returned": 0, "truncated": False, "periods": []},
        "groups": _comparison_groups(),
        "live": _live_comparison_sides(),
        "mode": _comparison_mode(),
        "sensors": _comparison_sensors(),
    })

def _raw_comparison_history(db, hours, start, end):
    """Differences/graph points from raw readings for current selection."""
    settings = db.get_settings()
    sensors = db.get_location_sensors()
    sensors += db.get_lacrosse_sensors(LACROSSE_SENSORS)
    meta = {}
    for sensor in sensors:
        node = sensor.get("node_id") or ""
        if not node or node in meta:
            continue
        source = ("ecobee" if node.startswith("ecobee-")
                  else "lacrosse" if node.startswith("lacrosse-")
                  else "nodes")
        zone = sensor.get("type")
        if zone == "other" and node.endswith("-thermostat"):
            zone = "indoor"
        if zone in ("indoor", "outdoor"):
            meta[node] = (source, zone)
    sides = {}
    for side in ("a", "b"):
        if settings.get("comparison.mode") == "individual":
            chosen = [x for x in settings.get(
                f"comparison.{side}_sensors", "").split(",") if x]
            sides[side] = [n for n in chosen if n in meta]
        else:
            sides[side] = [n for n, (source, zone) in meta.items()
                           if settings[f"comparison.{side}_{source}"]]
    bucket_minutes = COMPARISON_RANGES[hours]
    bucket_count = hours * 60 // bucket_minutes
    grouped = {}
    nodes = sorted(set(sides["a"]) | set(sides["b"]))
    if nodes:
        marks = ",".join("?" for _ in nodes)
        rows = db.conn.execute(
            f"""SELECT node_id, ts, temp_c, humidity FROM readings
                WHERE node_id IN ({marks}) AND ts >= ? AND ts <= ?
                  AND temp_c IS NOT NULL""",
            (*nodes, start.isoformat(timespec="seconds"),
             (end + timedelta(minutes=5)).isoformat(timespec="seconds")),
        ).fetchall()
        for node, ts, temp_c, humidity in rows:
            try:
                when = datetime.fromisoformat(ts)
            except ValueError:
                continue
            index = int((when - start).total_seconds() // (bucket_minutes * 60))
            if not 0 <= index < bucket_count:
                continue
            for side in ("a", "b"):
                if node not in sides[side]:
                    continue
                zone = meta[node][1]
                grouped.setdefault((index, side, zone, node), []).append(
                    (temp_c, humidity))
    last = {}
    points = []
    observed = 0
    for index in range(bucket_count):
        ts = start + timedelta(minutes=index * bucket_minutes)
        point = {"ts": ts.isoformat(timespec="seconds"),
                 "observed_buckets": 0,
                 "expected_buckets": bucket_minutes // 5}
        any_data = False
        for side, label in (("a", "baseline"), ("b", "candidate")):
            for zone in ("indoor", "outdoor"):
                samples = []
                for node in sides[side]:
                    if meta[node][1] != zone:
                        continue
                    readings = grouped.get((index, side, zone, node))
                    if readings:
                        last[node] = (index, readings[-1])
                    elif node in last and (index - last[node][0]) * bucket_minutes <= 15:
                        readings = [last[node][1]]
                    if not readings:
                        continue
                    humid = [r for r in readings if r[1] is not None]
                    samples.append(ZoneSample(
                        node,
                        sum(r[0] for r in readings) / len(readings),
                        sum(r[1] for r in humid) / len(humid) if humid else None,
                        sum(r[0] for r in humid) / len(humid) if humid else None,
                        meta[node][0]))
                average = average_zone_samples(samples)
                point[f"{label}_{zone}_temp_c"] = (
                    average.temp_c if average else None)
                point[f"{label}_{zone}_dewpoint_c"] = (
                    average.dewpoint_c if average else None)
                if average:
                    any_data = True
            point[f"{label}_open_fraction"] = None
        for zone in ("indoor", "outdoor"):
            a = point[f"baseline_{zone}_temp_c"]
            b = point[f"candidate_{zone}_temp_c"]
            point[f"{zone}_temp_diff_c"] = (
                b - a if a is not None and b is not None else None)
        point["agreement_fraction"] = None
        if any_data:
            point["observed_buckets"] = bucket_minutes // 5
            observed += bucket_minutes // 5
        points.append(point)
    expected = hours * 12
    summary = {
        "observed_buckets": observed,
        "expected_buckets": expected,
        "coverage_percent": 100 * observed / expected if expected else None,
        "unknown_minutes": max(0, expected - observed) * 5,
        "unknown_buckets": max(0, expected - observed),
        "agreement_buckets": 0, "disagreement_buckets": 0,
        "agreement_percent": None, "agreement_minutes": 0,
        "disagreement_percent": None, "disagreement_minutes": 0,
        "baseline_open_percent": None, "baseline_open_minutes": 0,
        "candidate_open_percent": None, "candidate_open_minutes": 0,
        "average_indoor_temp_diff_c": _average(
            [p["indoor_temp_diff_c"] for p in points]),
        "average_outdoor_temp_diff_c": _average(
            [p["outdoor_temp_diff_c"] for p in points]),
    }
    return points, summary

def _live_comparison_sides():
    """Current Side A/B averages from freshest readings."""
    db = Database(DB_PATH)
    try:
        settings = db.get_settings()
        sensors = db.get_location_sensors()
        sensors += db.get_lacrosse_sensors(LACROSSE_SENSORS)
    finally:
        db.close()
    now = datetime.now(timezone.utc)
    sides = {}
    seen = set()
    unique_sensors = []
    for sensor in sensors:
        node = sensor.get("node_id") or ""
        if node in seen:
            continue
        seen.add(node)
        unique_sensors.append(sensor)
    for side in ("a", "b"):
        zones = {"indoor": [], "outdoor": []}
        for sensor in unique_sensors:
            if sensor.get("temp_c") is None:
                continue
            try:
                age = (now - datetime.fromisoformat(
                    sensor["ts"])).total_seconds()
            except (KeyError, TypeError, ValueError):
                continue
            if age > 900:
                continue
            node = sensor.get("node_id") or ""
            source = ("ecobee" if node.startswith("ecobee-")
                      else "lacrosse" if node.startswith("lacrosse-")
                      else "nodes")
            if settings.get("comparison.mode") == "individual":
                chosen = [x for x in settings.get(
                    f"comparison.{side}_sensors", "").split(",") if x]
                if node not in chosen:
                    continue
            elif not settings[f"comparison.{side}_{source}"]:
                continue
            zone = sensor.get("type")
            if zone == "other" and node.endswith("-thermostat"):
                zone = "indoor"
            if zone not in zones:
                continue
            humidity = sensor.get("humidity")
            zones[zone].append(ZoneSample(
                node, sensor["temp_c"], humidity,
                sensor["temp_c"] if humidity is not None else None,
                source))
        sides[side] = {}
        for zone, samples in zones.items():
            average = average_zone_samples(samples)
            sides[side][zone] = None if average is None else {
                "temp_c": average.temp_c,
                "humidity": average.humidity,
                "dewpoint_c": average.dewpoint_c,
                "sensor_count": average.sensor_count,
            }
    return sides

def _comparison_mode():
    db = Database(DB_PATH)
    try:
        return db.get_settings().get("comparison.mode", "group")
    finally:
        db.close()


def _comparison_sensors():
    db = Database(DB_PATH)
    try:
        settings = db.get_settings()
        sensors = db.get_location_sensors()
        sensors += db.get_lacrosse_sensors(LACROSSE_SENSORS)
    finally:
        db.close()
    chosen = {
        side: [x for x in settings.get(
            f"comparison.{side}_sensors", "").split(",") if x]
        for side in ("a", "b")
    }
    result = []
    seen = set()
    for sensor in sensors:
        node = sensor.get("node_id") or ""
        if node in seen:
            continue
        seen.add(node)
        zone = sensor.get("type")
        if zone == "other" and node.endswith("-thermostat"):
            zone = "indoor"
        if zone not in ("indoor", "outdoor") or not node:
            continue
        result.append({
            "node_id": node,
            "name": sensor.get("display_name") or node,
            "type": zone,
            "selected_a": node in chosen["a"],
            "selected_b": node in chosen["b"],
        })
    return result

def _comparison_groups():
    db = Database(DB_PATH)
    try:
        settings = db.get_settings()
    finally:
        db.close()
    return {
        f"{side}_{group}": settings[f"comparison.{side}_{group}"]
        for side in ("a", "b")
        for group in ("nodes", "ecobee", "lacrosse")
    }


@app.route("/api/comparisons/individual", methods=["POST"])
@require_admin(api=True)
def comparisons_individual_api():
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    if mode not in ("group", "individual"):
        return jsonify({"ok": False, "error": "invalid mode"}), 400
    values = {"comparison.mode": mode}
    for side in ("a", "b"):
        chosen = data.get(f"{side}_sensors") or []
        if mode == "individual" and data.get("validate") and not chosen:
            return jsonify({"ok": False,
                            "error": f"Side {side.upper()} needs a sensor"}), 400
        values[f"comparison.{side}_sensors"] = ",".join(chosen)
    db = Database(DB_PATH)
    try:
        db.set_settings(values)
    finally:
        db.close()
    return jsonify({"ok": True, "mode": mode})


@app.route("/api/comparisons/groups", methods=["POST"])
@require_admin(api=True)
def comparisons_groups_api():
    data = request.get_json(silent=True) or {}
    values = {}
    for side in ("a", "b"):
        chosen = [data.get(f"{side}_{group}") is True
                  for group in ("nodes", "ecobee", "lacrosse")]
        if not any(chosen):
            return jsonify({
                "ok": False,
                "error": "Choose at least one group per side"}), 400
        for group, value in zip(
                ("nodes", "ecobee", "lacrosse"), chosen):
            values[f"comparison.{side}_{group}"] = value
    values["comparison.mode"] = "group"
    db = Database(DB_PATH)
    try:
        db.set_settings(values)
    finally:
        db.close()
    return jsonify({"ok": True, "groups": _comparison_groups()})


@app.route("/settings")
@require_admin()
def settings_page():
    return render_template("settings.html", is_lan=is_lan_request())


@app.route("/api/settings", methods=["GET", "POST"])
@require_admin(api=True)
def system_settings():
    """Read or save editable system settings (issue #60 Phase 3)."""
    db = Database(DB_PATH)
    try:
        db.seed_settings(config)
        if request.method == "GET":
            settings = db.get_settings()
            nights = db.get_plant_nights(
                settings["plants.sensor_slug"], limit=30)
            correction_c, sample_count, auto_c = effective_correction_c(
                settings, nights)
            return jsonify({
                "ok": True, "settings": settings,
                "defaults": SETTING_DEFAULTS,
                "plant_sensors": db.get_plant_sensor_choices(),
                "plant_correction": {
                    "effective_c": correction_c,
                    "auto_c": auto_c,
                    "sample_count": sample_count,
                    "mode": settings["plants.correction_mode"],
                },
            })
        data = request.get_json(silent=True) or {}
        if set(data) != set(SETTING_DEFAULTS):
            return jsonify({"ok": False,
                            "error": "all settings are required"}), 400
        if not isinstance(data["ntfy.enabled"], bool):
            return jsonify({"ok": False,
                            "error": "notifications enabled must be true or false"}), 400
        if not isinstance(data["seasonal.use_thermostat_mode"], bool):
            return jsonify({"ok": False,
                            "error": "use thermostat mode must be true or false"}), 400

        if not isinstance(data["plants.enabled"], bool):
            return jsonify({"ok": False,
                            "error": "plants enabled must be true or false"}), 400
        plant_slugs = {choice["slug"]
                       for choice in db.get_plant_sensor_choices()}
        if not any(data[key] for key in (
                "recommendation.use_nodes",
                "recommendation.use_ecobee",
                "recommendation.use_lacrosse")):
            for side in ("a", "b"):
                if not any(data[f"comparison.{side}_{group}"]
                        for group in ("nodes", "ecobee", "lacrosse")):
                    return jsonify({"error": "Choose at least one group per comparison side"}), 400
        if (data["plants.sensor_slug"] not in plant_slugs or data["plants.warning_sensor_slug"] not in plant_slugs):
            return jsonify({"ok": False,
                            "error": "plant sensor must be an outdoor sensor"}), 400
        
        for key, choices in SETTING_CHOICES.items():
            if data[key] not in choices:
                return jsonify({"ok": False,
                                "error": f"{key} must be one of {', '.join(choices)}"}), 400
        for key, (low, high) in SETTING_RANGES.items():
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return jsonify({"ok": False,
                                "error": f"{key} must be a number"}), 400
            if key in SETTING_INTEGERS and not float(value).is_integer():
                return jsonify({"ok": False,
                                "error": f"{key} must be a whole number"}), 400
            if not low <= value <= high:
                return jsonify({"ok": False,
                                "error": f"{key} must be between {low} and {high}"}), 400
            if key in SETTING_INTEGERS:
                data[key] = int(value)
        seasonal_rules = (
            (data["seasonal.forecast_winter_high_c"]
            < data["seasonal.forecast_summer_high_c"],
            "Forecast Winter High Below must be below Forecast Summer High"),
            (data["seasonal.forecast_summer_low_c"]
            < data["seasonal.forecast_summer_high_c"],
            "Forecast Summer Low Above must be below Forecast Summer High"),
            (data["seasonal.winter_heating_setpoint_c"]
            < data["seasonal.winter_comfort_high_c"],
            "Winter Heating Setpoint must be below Winter Comfort High"),
            (data["seasonal.summer_cooling_setpoint_c"]
            > data["seasonal.summer_comfort_low_c"],
            "Summer Cooling Setpoint must be above Summer Comfort Low"),
        )
        for valid, error in seasonal_rules:
            if not valid:
                return jsonify({"ok": False, "error": error}), 400
        plant_rules = (
            (data["plants.warn_temp_c"] > data["plants.urgent_temp_c"],
            "Plant Warn Temperature must be above Plant Urgent Temperature"),
            (data["plants.warning_hour"] < data["plants.update_hour"],
            "Plant Warning Hour must be before Plant Update Hour"),
)
        for valid, error in plant_rules:
            if not valid:
                return jsonify({"ok": False, "error": error}), 400
        db.set_settings(data)
        return jsonify({"ok": True, "settings": db.get_settings()})
    finally:
        db.close()


@app.route("/api/thermostats")
@require_admin(api=True)
def thermostat_status():
    """Fresh Home/Hall status for Settings (issue #65).

    Admin-only and deliberately narrower than the database row:
    mode, running state, current temperature, current setpoint,
    humidity, and update time. HomeKit's target is the current
    setpoint -- proved against the ecobee app on 2026-12-15, when
    Home Work was 63 F and Hall Work was 62 F. The heating and
    cooling thresholds did not match Hall's current setpoint, so
    they are not returned and cannot become a suggestion by
    accident. Missing, malformed, or over-15-minute-old status is
    unavailable, matching season selection.
    """
    db = Database(DB_PATH)
    try:
        rows = db.get_thermostat_statuses()
    finally:
        db.close()
    now = datetime.now(timezone.utc)
    thermostats = {}
    for alias in ("Home", "Hall"):
        row = rows.get(alias) or {}
        try:
            updated = datetime.fromisoformat(row["updated_at"])
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            updated = None
        if updated is None or now - updated > timedelta(minutes=15):
            thermostats[alias] = {
                "alias": alias, "available": False,
                "updated_at": row.get("updated_at"),
            }
            continue
        thermostats[alias] = {
            "alias": alias,
            "available": True,
            "mode": row.get("mode"),
            "running": row.get("running"),
            "current_temp_c": row.get("current_temp_c"),
            "target_temp_c": row.get("target_temp_c"),
            "humidity": row.get("humidity"),
            "updated_at": row.get("updated_at"),
        }
    return jsonify({"ok": True, "thermostats": thermostats})


@app.route("/login", methods=["GET", "POST"])
@lan_only
def login():
    if _admin_session_ok():
        return redirect(url_for("admin"))
    error = None
    status = 200
    if request.method == "POST":
        remaining = _login_lockout_remaining(request.remote_addr)
        if remaining:
            error = (f"Too many failed attempts. Try again in "
                    f"{int(remaining // 60) + 1} minute(s).")
            status = 429
        elif not DASHBOARD_PASSWORD_HASH:
            error = "Admin login is disabled (password not configured)."
        elif check_password_hash(DASHBOARD_PASSWORD_HASH,
                                request.form.get("password", "")):
            _failed_logins.pop(request.remote_addr, None)
            session.clear()
            session["admin"] = True
            session.permanent = True
            return redirect(url_for("admin"))
        else:
            _record_failed_login(request.remote_addr)
            error = "Wrong password."
    return render_template("login.html", error=error,
                        disabled=not DASHBOARD_PASSWORD_HASH), status


@app.route("/logout")
@lan_only
def logout():
    session.clear()
    return redirect(url_for("login"))


def _lacrosse_card(db, slug):
    """One active assigned La Crosse card by slug, or None."""
    definition = next(
        (item for item in LACROSSE_SENSORS
         if slug == f"lacrosse-{item.key}"), None)
    if definition is None:
        return None
    cards = db.get_lacrosse_sensors((definition,))
    return cards[0] if cards else None


def _public_lacrosse_card(db, slug):
    """A La Crosse card allowed on the public page, or None.

    Backyard Rain and Other/none stay admin-only. A sensor that
    has never received data is also admin-only (Jacob,
    2026-12-18); stale or bad sensors with a timestamp remain
    public.
    """
    card = _lacrosse_card(db, slug)
    if (card is None or card["sensor_key"] == "backyard-rain"
            or card["type"] not in ("indoor", "outdoor")
            or card["ts"] is None):
        return None
    return card


def _current_card(db, slug):
    """The visible Current card for a slug, or None.

    get_location_sensor() only returns a location with a latest
    reading from an active assigned device (or a legacy reading),
    so a never-reporting Current sensor has no public card,
    history, or availability.
    """
    sensor = db.get_location_sensor(slug)
    if sensor is None or (sensor["node_id"] or "").startswith(
            "lacrosse-"):
        return None
    return sensor


def _history_metrics_response(db, slug, admin):
    """One sensor's graph availability, source-separated.

    Status/view refreshes no longer calculate this for every
    sensor (#68, Module 3D). The browser preloads it after the
    cards render and asks again only for the opened sensor if
    the preload has not reached it yet.
    """
    if slug.startswith("lacrosse-"):
        card = (_lacrosse_card(db, slug) if admin
                else _public_lacrosse_card(db, slug))
        if card is None:
            return jsonify({"ok": False,
                            "error": f"unknown location: {slug}"}), 400
        by_range = db.get_history_metrics_by_range(
            card["location_id"], card["fields"],
            node_prefix="lacrosse-")
        source = "lacrosse"
    else:
        card = _current_card(db, slug)
        if card is None:
            return jsonify({"ok": False,
                            "error": f"unknown location: {slug}"}), 400
        fields = (
            ("temp_c", "humidity", "batt_v", "battery_percent")
            if admin else ("temp_c", "humidity"))
        by_range = db.get_history_metrics_by_range(
            card["location_id"], fields)
        source = "current"
    return jsonify({
        "ok": True,
        "slug": slug,
        "source": source,
        "history_metrics": by_range["24"],
        "history_metrics_by_range": by_range,
    })


@app.route("/api/view")
def api_view():
    """Trimmed public status for the view page (issue #58).
        trimmed seasonal details
        Only what the view page displays: verdict, reasons, and each
        location's latest temperature and Relative Humidity (RH). No
        Media Access Control (MAC) addresses, firmware versions,
        device management, or health state -- those stay behind admin
        in /api/status.
        """
    db = Database(DB_PATH)
    try:
        verdict, reasons = db.get_latest_recommendation()
        details = db.get_latest_recommendation_details()
        seasonal = {
            key: details.get(key)
            for key in (
                "season", "season_label", "season_reason", "direction",
                "predicted_windows",
            )
        }
        sensors = [
            {
                "slug": s["slug"],
                "display_name": s["display_name"],
                "type": s["type"],
                "temp_c": s["temp_c"],
                "humidity": s["humidity"],
                "ts": s["ts"],
                # No graph availability in status refreshes
                # (#68, Module 3D); /api/view/history/metrics
                # serves it one sensor at a time after cards.
            }
            for s in db.get_location_sensors()
            # La Crosse is not a Current sensor (#68). The view
            # page averages this list, so cloud cards stay separate.
            if not (s["node_id"] or "").startswith("lacrosse-")
        ]
        # Separate, source-labelled cloud cards (#68): never an
        # input to the averages above. Other/none stays admin-only,
        # like the ecobee thermostats, and so does a sensor that
        # has never received data. Explicit allowlist, so no
        # synthetic ID, model, zone, or offset can leak by accident.
        public_keys = (
            "source", "slug", "display_name", "type", "fields", "ts",
            "temp_c", "temp_c_ts", "humidity", "humidity_ts",
            "pressure_mbar", "pressure_mbar_ts",
            "wind_speed_kmh", "wind_speed_kmh_ts",
            "wind_heading_deg", "wind_heading_deg_ts",
            "rain_value", "rain_unit", "rain_value_ts",
        )
        lacrosse_sensors = [
            {key: s[key] for key in public_keys}
            for s in db.get_lacrosse_sensors(LACROSSE_SENSORS)
            if s["type"] in ("indoor", "outdoor")
            and s["ts"] is not None
        ]
        return jsonify({"recommendation": verdict, "reasons": reasons,
                        "seasonal": seasonal, "sensors": sensors,
                        "lacrosse_sensors": lacrosse_sensors})
    finally:
        db.close()

def _history_hours():
    """Validated individual-sensor graph range, or None.

    Only the three Module 3C ranges are accepted; the averages
    endpoint keeps its separate 8/24-hour behavior.
    """
    try:
        hours = int(request.args.get("hours", 24))
    except ValueError:
        return None
    return hours if hours in HISTORY_BUCKET_SECONDS else None

@app.route("/api/view/history")
def api_view_history():
    """
    24h history for one location, for the view page card modal
    (issue #60). Public like /api/view. Current locations return
    timestamps, temperature, and humidity only. The four public
    La Crosse cards (#68, Module 3B) also return their weather
    fields through an explicit allowlist; Backyard Rain, any
    Other/none cloud card, and any sensor that has never
    received data stay admin-only. Location is a slug from
    /api/view.
    """
    slug = request.args.get("location", "")
    try:
        hours = _history_hours()
        if hours is None:
            return jsonify({"ok": False,
                            "error": "hours must be 24, 168, or 720"}), 400
    except ValueError:
        return jsonify({"ok": False,
                        "error": "hours must be an integer"}), 400
    db = Database(DB_PATH)
    try:
        if slug.startswith("lacrosse-"):
            card = _public_lacrosse_card(db, slug)
            if card is None:
                return jsonify({"ok": False,
                                "error": f"unknown location: {slug}"}), 400
            
            keys = ("ts",) + tuple(card["fields"])

            if "wind_speed_kmh" in card["fields"]:
                keys += ("wind_speed_avg_kmh", "wind_gust_kmh")

            if "rain_value" in card["fields"]:
                keys += ("rain_unit",)

            rows = db.get_lacrosse_history(card["location_id"], hours)
            return jsonify([{key: r[key] for key in keys} for r in rows])

        card = _current_card(db, slug)
        if card is None:
            return jsonify({"ok": False,
                            "error": f"unknown location: {slug}"}), 400

        rows = db.get_history(card["location_id"], hours)
        return jsonify([
            {"ts": r["ts"], "temp_c": r["temp_c"],
             "humidity": r["humidity"]}
            for r in rows
        ])
    finally:
        db.close()


@app.route("/api/view/history/metrics")
def api_view_history_metrics():
    """Graph availability for one public sensor (#68, Module 3D).

    Kept out of /api/view so cards render first. The browser
    preloads this after visible rendering, then preloads the
    default-range history; opening a card jumps that queue.
    """
    slug = request.args.get("location", "")
    db = Database(DB_PATH)
    try:
        return _history_metrics_response(db, slug, admin=False)
    finally:
        db.close()


@app.route("/api/averages")
def api_averages():
    """Average indoor vs outdoor series for the view graphs."""
    try:
        hours = int(request.args.get("hours", 24))
    except ValueError:
        return jsonify({"ok": False,
                        "error": "hours must be an integer"}), 400
    hours = max(1, min(hours, 48))
    db = Database(DB_PATH)
    try:
        return jsonify(db.get_average_series(hours))
    finally:
        db.close()


@app.route("/api/status")
def api_status():
    db = Database(DB_PATH)
    try:
        # Current sensors only here (#68): this list feeds admin
        # health and firmware. Cloud cards are separate below.
        # Active-unassigned La Crosse has no normal UI path and
        # stays hidden rather than looking assignable.
        sensors = [s for s in db.get_location_sensors()
                if not (s["node_id"] or "").startswith("lacrosse-")]
        unassigned = [d for d in db.get_unassigned_devices()
                    if not (d["mac"] or "").startswith("lacrosse:")]
        lacrosse_sensors = db.get_lacrosse_sensors(LACROSSE_SENSORS)
        verdict, reasons = db.get_latest_recommendation()
        seasonal = db.get_latest_recommendation_details()
        alerts = db.get_nws_alerts()
        node_status = db.get_node_status()
        pending_node_updates = db.get_pending_node_updates()
        manifest = load_manifest()
        latest_fw = manifest["version"] if manifest else None
        gateway_manifest = load_manifest("gateway-version.json")
        latest_gateway_fw = (gateway_manifest["version"] if gateway_manifest else None)
        new_devices = db.get_unnamed_devices()
        health_cfg = config.get("health", {})
        health_state = load_state(health_cfg.get("state_file", "health_state.json"))
        try:
            with open("suspect_state.json") as f:
                suspects = json.load(f).get("suspects", {})
        except (OSError, ValueError):
            suspects = {}
        # Stuck sensors (issue #75, Part 2): nodes in nan_state.json are
        # currently stuck; the value is the human-friendly duration.
        nan_state = load_nan_state(health_cfg.get("nan_state_file", "nan_state.json"))
        now = datetime.now(timezone.utc)
        stuck_sensors = {}
        for node_id, episode in nan_state.items():
            stuck_since = episode.get("stuck_since")
            if not stuck_since:
                continue
            minutes = (now - parse_ts(stuck_since)).total_seconds() / 60
            stuck_sensors[node_id] = format_nan_duration(minutes)    
        return jsonify(
            {"recommendation": verdict, "reasons": reasons, "seasonal": seasonal, 
             "sensors": sensors, "unassigned_devices": unassigned, "alerts": alerts, 
             "node_status": node_status, "pending_node_updates": pending_node_updates, 
             "latest_fw_version": latest_fw, "latest_gateway_fw_version": latest_gateway_fw, 
             "new_devices": new_devices, "health": health_state, "suspects": suspects, 
             "stuck_sensors": stuck_sensors, "lacrosse_sensors": lacrosse_sensors}
        )
    finally:
        db.close()


@app.route("/api/history/metrics")
def history_metrics():
    """Graph availability for one admin sensor (#68, Module 3D).

    Location is the stable card slug for both Current and
    La Crosse sensors, so future card sorting cannot invalidate
    the browser cache. Battery metrics are admin-only here.
    """
    slug = request.args.get("location", "")
    db = Database(DB_PATH)
    try:
        return _history_metrics_response(db, slug, admin=True)
    finally:
        db.close()


@app.route("/api/history")
def history():
    node_id = request.args.get("node_id")
    hours = _history_hours()
    if hours is None:
        return jsonify({"ok": False,
                        "error": "hours must be 24, 168, or 720"}), 400
    db = Database(DB_PATH)
    try:
        if (node_id or "").startswith("lacrosse-"):
            # La Crosse weather fields live only in raw readings
            # (#68), so cloud history is bucketed from raw rows
            # and source-separated. All five sensors are allowed
            # here, including admin-only Backyard Rain. A sensor
            # with no readings in the range returns an empty
            # list, not an error.
            location = db.get_location_by_slug(node_id)
            if location is None:
                return jsonify([])
            return jsonify(db.get_lacrosse_history(location["id"], hours))
        # History is per location, not per node: map the node to
        # its location from its latest reading. A node that never
        # reported has no history.
        location_id = db.get_location_id_for_node(node_id)
        if location_id is None:
            return jsonify([])
        return jsonify(db.get_history(location_id, hours))
    finally:
        db.close()


EXPORT_RAW_MAX_DAYS = 366

@app.route("/api/export")
@require_admin(api=True)
def export():
    """CSV download of readings history (issue #61).

    Admin-only (LAN + session, 404 outside). Parameters:
    resolution=raw|hourly|daily, location=<slug>|all,
    from/to=YYYY-MM-DD inclusive. Defaults: raw, all locations,
    last 30 days. Streamed so a year of raw readings never loads
    into memory."""
    resolution = request.args.get("resolution", "raw")
    if resolution not in EXPORT_COLUMNS:
        return jsonify({"error": "resolution must be raw, hourly, "
                                 "or daily"}), 400
    location = request.args.get("location", "all")
    today = datetime.now(timezone.utc).date()
    try:
        to_date = (datetime.strptime(request.args["to"], "%Y-%m-%d").date()
                   if "to" in request.args else today)
        from_date = (datetime.strptime(request.args["from"],
                                       "%Y-%m-%d").date()
                     if "from" in request.args
                     else to_date - timedelta(days=30))
    except ValueError:
        return jsonify({"error": "from/to must be YYYY-MM-DD "
                                 "dates"}), 400
    if from_date > to_date:
        return jsonify({"error": "from must not be after to"}), 400
    if (resolution == "raw"
            and (to_date - from_date).days + 1 > EXPORT_RAW_MAX_DAYS):
        return jsonify(
            {"error": f"raw export is capped at {EXPORT_RAW_MAX_DAYS} "
                      "days; use hourly or daily for longer "
                      "ranges"}), 400
    db = Database(DB_PATH)
    try:
        if location != "all" and db.get_location_by_slug(location) is None:
            return jsonify({"error": f"unknown location: {location}"}), 400
    finally:
        db.close()
    from_s = from_date.isoformat()
    to_s = to_date.isoformat()
    slug = None if location == "all" else location

    def generate():
        db = Database(DB_PATH)
        try:
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(EXPORT_COLUMNS[resolution])
            yield buf.getvalue()
            for row in db.export_rows(resolution, slug, from_s, to_s):
                buf.seek(0)
                buf.truncate(0)
                writer.writerow(["" if v is None else v for v in row])
                yield buf.getvalue()
        finally:
            db.close()

    filename = f"homeclimate-{resolution}-{location}-{from_s}-{to_s}.csv"
    return Response(
        generate(), mimetype="text/csv",
        headers={"Content-Disposition":
                 f'attachment; filename="{filename}"'})


@app.route("/api/update/<node_id>", methods=["POST"])
@require_admin(api=True)
def update_node(node_id):
    """Trigger a version-checked OTA update: publish {"ota": true, "url": ...}
    to the node's command topic. The gateway queues it and forwards it on
    the node's next reading (within 5 min); the node downloads the firmware
    from the URL itself. 503 if no firmware has been published yet."""
    if node_id == "indoor0":
        return jsonify({"ok": False,
                        "error": "gateway uses /api/gateway/update"}), 400
    if node_id.startswith(("ecobee-", "lacrosse-")):
        return jsonify({"ok": False,
                        "error": "synthetic nodes have no ESP32 firmware"}), 400
    manifest = load_manifest()
    if manifest is None:
        return jsonify({"ok": False, "error": "no firmware published"}), 503
    base_url = config.get("firmware", {}).get("base_url", "").rstrip("/")
    url = f"{base_url}/{manifest['file']}"
    # The gateway cannot receive node commands while downloading its
    # own firmware. Hold the request on the Pi; main.py sends it when
    # indoor0 reports the target gateway version (issue #57).
    db = Database(DB_PATH)
    try:
        gateway_status = next(
            (x for x in db.get_node_status()
            if x["node_id"] == "indoor0"), None)
        if gateway_status and gateway_status["status"] == "ota_started":
            gateway_manifest = load_manifest("gateway-version.json")
            if gateway_manifest is None:
                return jsonify({"ok": False,
                                "error": "no gateway firmware published"}), 503
            db.queue_node_update(
                node_id, url, manifest["version"],
                gateway_manifest["version"])
            return jsonify({
                "ok": True, "queued": True, "node_id": node_id,
                "version": manifest["version"],
                "message": "Gateway update in progress. "
                        "Node will update on completion.",
            })
    finally:
        db.close()
    payload = json.dumps({"ota": True, "url": url})
    try:
        mqtt_publish.single(
            f"homeclimate/cmd/{node_id}", payload,
            hostname=MQTT_HOST, port=MQTT_PORT,
        )
        return jsonify({"ok": True, "node_id": node_id, "version": manifest["version"]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502


@app.route("/api/gateway/update", methods=["POST"])
@require_admin(api=True)
def update_gateway():
    """Trigger a gateway OTA update (issue #57).

    The gateway firmware has its own manifest and binary, separate
    from the nodes. Publish the request to the gateway command topic;
    the gateway starts it immediately when its reading buffer is
    empty, or keeps it pending until the buffer drains.
    """
    manifest = load_manifest("gateway-version.json")
    if manifest is None:
        return jsonify({"ok": False,
                        "error": "no gateway firmware published"}), 503
    if manifest.get("file") != "gateway.bin":
        return jsonify({"ok": False,
                        "error": "gateway manifest must name gateway.bin"}), 503
    base_url = config.get("firmware", {}).get("base_url", "").rstrip("/")
    payload = json.dumps({"ota": True, "url": f"{base_url}/gateway.bin",
                          "version": manifest["version"]})
    try:
        mqtt_publish.single(
            "homeclimate/gateway/cmd", payload,
            hostname=MQTT_HOST, port=MQTT_PORT,
        )
        return jsonify({"ok": True, "version": manifest["version"]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    

@app.route("/api/remove/<mac>", methods=["POST"])
@require_admin(api=True)
def remove_device(mac):
    """Remove a device (issue #63, D9): tell the gateway to forget
    it, then retire + unassign it in the DB (its readings stay
    logged). If the device reports again, it comes back active
    and unassigned."""
    db = Database(DB_PATH)
    try:
        device = db.get_device(mac)
        if device is None:
            return jsonify({"ok": False, "error": "unknown device"}), 404
        # The gateway tracks ESP32 nodes by node_id. Ecobee and
        # La Crosse nodes never went through it, so removing one is
        # database-only and cannot fail on a bogus gateway command.
        row = None
        if not (device.get("sensor_type") or "").startswith(
                ("ecobee", "lacrosse")):
            row = db.conn.execute(
                "SELECT node_id FROM readings WHERE device_id = ? ORDER BY ts DESC LIMIT 1",
                (mac,),
            ).fetchone()
        if row is not None:
            payload = json.dumps({"forget": row[0]})
            try:
                mqtt_publish.single(
                    "homeclimate/gateway/cmd", payload,
                    hostname=MQTT_HOST, port=MQTT_PORT,
                )
            except Exception as e:
                return jsonify({"ok": False, "error": str(e)}), 502
        db.retire_device(mac)
        return jsonify({"ok": True, "mac": mac})
    finally:
        db.close()

        
@app.route("/api/acknowledge", methods=["POST"])
@require_admin(api=True)
def acknowledge():
    """Acknowledge the current silent episode (issue #54): re-alerts
    switch from hourly to every 24h until it recovers."""
    health_cfg = config.get("health", {})
    state_path = health_cfg.get("state_file", "health_state.json")
    state = load_state(state_path)
    if acknowledge_episode(state, datetime.now(timezone.utc),
                           health_cfg.get("realert_after_ack_hours", 24)):
        save_state(state_path, state)
        return jsonify({"ok": True, "next_alert_at": state["next_alert_at"]})
    return jsonify({"ok": False, "error": "no silent episode to acknowledge"}), 409


@app.route("/api/name", methods=["POST"])
@require_admin(api=True)
def name_device():
    """Name a newly paired device (issue #21): publish a rename command
    to the device's provisional node_id and drop it from the unnamed list.
    Body: {"mac": ..., "node_id": ..., "node_name": ...}. The node applies
    the rename on its next reading (module 4) and reboots with its new name."""
    data = request.get_json(silent=True) or {}
    mac = (data.get("mac") or "").strip()
    node_id = (data.get("node_id") or "").strip()
    node_name = (data.get("node_name") or "").strip()
    # Validate like the portal: indoor/outdoor prefix + digits-only number.
    ok_id = (
        (node_id.startswith("indoor") and node_id[6:].isdigit())
        or (node_id.startswith("outdoor") and node_id[7:].isdigit())
    )
    if not mac or not ok_id or not node_name:
        return jsonify({"ok": False, "error": "mac, a valid node_id (indoor/outdoor + number), and node_name are required"}), 400
    db = Database(DB_PATH)
    try:
        devices = {d["mac"]: d for d in db.get_unnamed_devices()}
        if mac not in devices:
            return jsonify({"ok": False, "error": "unknown device"}), 404
        provisional_id = devices[mac]["node_id"]
        if not provisional_id:
            return jsonify({"ok": False, "error": "device has no provisional id to address"}), 409
        payload = json.dumps({"rename": {"node_id": node_id, "node_name": node_name}})
        try:
            mqtt_publish.single(
                f"homeclimate/cmd/{provisional_id}", payload,
                hostname=MQTT_HOST, port=MQTT_PORT,
            )
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 502
        db.mark_device_named(mac)
        return jsonify({"ok": True, "node_id": node_id})
    finally:
        db.close()


@app.route("/api/location/name", methods=["POST"])
@require_admin(api=True)
def rename_location():
    """Rename a location's display name from the node settings
    modal (issue #60, Phase 2). Body: {"slug": ..., "display_name": ...}."""
    data = request.get_json(silent=True) or {}
    slug = (data.get("slug") or "").strip()
    display_name = (data.get("display_name") or "").strip()
    if not slug or not display_name:
        return jsonify({"ok": False,
                        "error": "slug and display_name are required"}), 400
    db = Database(DB_PATH)
    try:
        if not db.rename_location(slug, display_name):
            return jsonify({"ok": False,
                            "error": f"unknown location: {slug}"}), 404
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/device/settings", methods=["POST"])
@require_admin(api=True)
def device_settings():
    """Save node settings from the modal (issue #60 Phase 3).
    Body: {mac, slug, zone_role, temp_offset_c, display_number}.
    Location/zone/offset/display number; name has its own route."""
    data = request.get_json(silent=True) or {}
    mac = (data.get("mac") or "").strip()
    slug = (data.get("slug") or "").strip()
    if not mac or not slug:
        return jsonify({"ok": False, "error": "mac and slug are required"}), 400
    location_type = data.get("location_type")
    if location_type not in ("indoor", "outdoor", "other", "none"):
        return jsonify({"ok": False, "error": "bad location"}), 400
    zone = data.get("zone_role") or None
    if zone not in (None, "zone1", "zone2"):
        return jsonify({"ok": False, "error": "bad zone"}), 400
    try:
        offset = float(data.get("temp_offset_c", 0.0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad temp offset"}), 400
    if not -20.0 <= offset <= 20.0:
        return jsonify({"ok": False, "error": "temp offset out of range"}), 400
    number = data.get("display_number")
    if number is not None:
        try:
            number = int(number)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad display number"}), 400
        if not 1 <= number <= 8:
            return jsonify({"ok": False,
                            "error": "display number must be 1-8"}), 400
    db = Database(DB_PATH)
    try:
        loc = db.get_location_by_slug(slug)
        if loc is None:
            return jsonify({"ok": False,
                            "error": f"unknown location: {slug}"}), 404
        device = db.get_device(mac)
        if device is None:
            return jsonify({"ok": False, "error": "unknown device"}), 404
        # Synthetic ecobee/La Crosse nodes have no gateway LED.
        # Force this here too, not only by hiding the modal field.
        if (device.get("sensor_type") or "").startswith(
                ("ecobee", "lacrosse")):
            number = None
        ok, err = db.set_display_number(mac, number)
        if not ok:
            return jsonify({"ok": False, "error": err}), 409
        db.set_location_type(slug, location_type)
        db.set_zone(slug, zone)
        db.set_temp_offset(mac, offset)
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/api/forget/<mac>", methods=["POST"])
@require_admin(api=True)
def forget_device(mac):
    """Forget a device identity (issue #60 Phase 3)."""
    db = Database(DB_PATH)
    try:
        if not db.forget_device(mac):
            return jsonify({"ok": False, "error": "unknown device"}), 404
        return jsonify({"ok": True})
    finally:
        db.close()


@app.route("/favicon.ico")
def favicon():
    """Browsers ask for /favicon.ico by default; serve the SVG
    house so the request does not 404 (issue #60)."""
    return app.send_static_file("favicon.svg")


@app.route("/firmware/<path:filename>")
@lan_only
def firmware_file(filename):
    """Serve a firmware file (binary or manifest) from the firmware dir.

    For .bin files, also sends an X-MD5 header — the node's HTTPUpdate
    library verifies the download against it before flashing.
    """
    path = os.path.join(FIRMWARE_DIR, filename)
    if not os.path.isfile(path):
        abort(404)
    response = send_from_directory(FIRMWARE_DIR, filename)
    if filename.endswith(".bin"):
        with open(path, "rb") as f:
            response.headers["X-MD5"] = hashlib.md5(f.read()).hexdigest()
    return response


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=config.get("dashboard", {}).get("port", 5000))
