"""Logging service (issue #12): MQTT -> SQLite + recommendation.

Subscribes to homeclimate/sensor/#, stores every reading, recomputes
the recommendation each cycle, publishes homeclimate/recommendation with a reasons array,
and logs OPEN/CLOSED flips to the events table. Also subscribes to
homeclimate/status/# (issue #18) and stores each node's latest status
(ota_ready + IP) in node_status for the dashboard — status messages are
not readings and never touch the readings table. Runs as a systemd
service (pi/homeclimate.service).
"""

import json
import queue
import time
from datetime import datetime, timedelta, timezone
import paho.mqtt.client as mqtt

from comparisons import ComparisonEngine
from database import Database
from ecobee import read_ecobees
from lacrosse import (
    EMAIL_VARIABLE, 
    PASSWORD_VARIABLE, 
    SENSORS as LACROSSE_SENSORS, 
    read_lacrosse
)
from recommendation import (
    ReadingFilter,
    Recommender,
    SuspectDetector,
    apply_calibration,
    average_zone_samples,
)

from notifier import send_flip, send_notification
from plants import check_plants_once, record_outcome_if_due
import os

import threading
from nws_alerts import fetch_dust_alerts
from nws_forecast import (
    get_forecast,
    get_forecast_temp_c,
    next_24h_range_c,
    overnight_low_c,
    rain_chance_percent,
)
from seasonal import (
    SEASON_LABELS,
    Conditions,
    Decision,
    SeasonalSettings,
    ThermostatStatus,
    choose_season,
    decide,
    predict_windows,
    settings_from_values,
)
from config import ConfigError, load_config

# Backfill handling (issue #82): the gateway buffers readings during
# a Wi-Fi outage and drains them with age_s (seconds between receipt
# at the gateway and drain). The Pi computes the true timestamp from
# its own clock. Readings older than the threshold are backfill:
# stored at their computed time, but they must not move the current
# verdict, the reading filter, or flip alerts.
BACKFILL_THRESHOLD_S = 600  # 10 min
MAX_AGE_S = 7 * 24 * 3600   # sanity clamp: ignore older ages
ECOBEE_POLL_SECONDS = 300
# Internal wake-up only: the poller queues plain data, then this
# message makes paho's callback thread drain and recalculate it.
ECOBEE_READY_TOPIC = "homeclimate/ecobee/ready"
LACROSSE_POLL_SECONDS = 300
PLANT_POLL_SECONDS = 300


def save_suspects(path, suspects):
    """Write the current suspect flags for the dashboard (issue #52).

    {node_id: reason} plus a timestamp. Failures just print — a
    missing flag file is not worth crashing the logging service over.
    """
    try:
        with open(path, "w") as f:
            json.dump(
                {"updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "suspects": suspects},
                f,
            )
    except OSError as e:
        print(f"Could not write {path}: {e}")

def reading_timestamp(payload):
    """(ts_iso, age_s) for a sensor payload. ts is None for a live
    reading (store at arrival). A bogus age_s (wrong type, negative,
    absurdly large) is ignored and the reading treated as live."""
    age = payload.get("age_s")
    if not isinstance(age, (int, float)) or isinstance(age, bool):
        return None, 0
    if age <= 0 or age > MAX_AGE_S:
        return None, 0
    ts = datetime.now(timezone.utc) - timedelta(seconds=age)
    return ts.isoformat(timespec="seconds"), age

def refresh_settings(userdata):
    """Apply database settings live (issue #60 Phase 3).

    Called as readings arrive, so a settings-page change affects
    the next recommendation. A failed read keeps last good values.
    """
    try:
        s = userdata["db"].get_settings()
    except Exception as e:
        print(f"Settings read failed, keeping last good values: {e}", flush=True)
        return
    r = userdata["recommender"]
    userdata["seasonal_settings"] = settings_from_values(s)
    userdata["comparison_groups"] = {
        side: {
            "nodes": s.get(f"comparison.{side}_nodes", True),
            "ecobee": s.get(f"comparison.{side}_ecobee", True),
            "lacrosse": s.get(
                f"comparison.{side}_lacrosse", side == "b"),
        } for side in ("a", "b")
    }
    userdata["comparison_mode"] = s.get("comparison.mode", "group")
    userdata["comparison_sensors"] = {
        side: [x for x in s.get(f"comparison.{side}_sensors", "").split(",") if x]
        for side in ("a", "b")
    }
    userdata["recommendation_sources"] = {
        "nodes": s.get("recommendation.use_nodes", True),
        "ecobee": s.get("recommendation.use_ecobee", True),
        "lacrosse": s.get("recommendation.use_lacrosse", True),
    }
    d = userdata["detector"]
    d.indoor_threshold_c = s["data_quality.suspect_indoor_c"]
    d.outdoor_threshold_c = s["data_quality.suspect_outdoor_c"]
    d.nws_threshold_c = s["data_quality.suspect_nws_c"]
    d.stuck_hours = s["data_quality.suspect_stuck_hours"]
    d.stuck_tolerance_c = s["data_quality.suspect_stuck_c"]
    ntfy = userdata.setdefault("ntfy", {})
    ntfy["enabled"] = s["ntfy.enabled"]
    ntfy["quiet_start"] = s["ntfy.quiet_start"]
    ntfy["quiet_end"] = s["ntfy.quiet_end"]

def active_dust_alert(alerts, now):
    """(event, latest_expiration) for unexpired dust alerts (#65).

    A failed National Weather Service (NWS) poll keeps the last rows
    in the database, so expiration is checked here every reading.
    An alert with no usable expiration stays active rather than
    being ignored.
    """
    active = []
    for alert in alerts:
        expires = None
        raw = alert.get("expires")
        if raw:
            try:
                expires = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except (AttributeError, ValueError):
                expires = None
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        if expires is None or expires > now:
            active.append((alert.get("event") or "Dust alert", expires))
    if not active:
        return None, None
    expirations = [expires for _, expires in active if expires is not None]
    return active[0][0], max(expirations) if expirations else None

def seasonal_evaluation(userdata, hidden, now=None, forecast=None):
    """Judge Current now and return the shared comparison context.

    The official decision and every input a candidate must share
    (settings, season, forecast, dust veto, Current samples) are
    returned together, so Module 4 cannot accidentally judge the
    candidate under different weather or settings.
    """
    now = now or datetime.now(timezone.utc)
    forecast = get_forecast(now) if forecast is None else forecast
    settings = userdata.get("seasonal_settings", SeasonalSettings())
    choice = choose_season(
        settings, forecast, now, userdata.get("thermostats"))
    state = userdata.get("seasonal_state", "CLOSED")
    direction = userdata.get("seasonal_direction")
    if choice.season != userdata.get("seasonal_season"):
        # Never carry an OPEN latch into a new season.
        state, direction = "CLOSED", None

    sources = userdata.get("recommendation_sources") or {
        "nodes": True, "ecobee": True, "lacrosse": True}
    indoor_samples, outdoor_samples = (
        userdata["recommender"].zone_samples(hidden=hidden))
    all_indoor_samples, all_outdoor_samples = (
        indoor_samples, outdoor_samples)
    indoor_samples = tuple(
        sample for sample in indoor_samples
        if sources.get(sample.source, True))
    outdoor_samples = tuple(
        sample for sample in outdoor_samples
        if sources.get(sample.source, True))
    if sources.get("lacrosse", True):
        lacrosse_indoor, lacrosse_outdoor = (
            userdata["db"].get_lacrosse_recommendation_samples(
                LACROSSE_SENSORS, now,
                max_age_seconds=userdata["recommender"].max_age_seconds,
                window=userdata["recommender"].window))
        indoor_samples += lacrosse_indoor
        outdoor_samples += lacrosse_outdoor
    else:
        lacrosse_indoor, lacrosse_outdoor = (
            userdata["db"].get_lacrosse_recommendation_samples(
                LACROSSE_SENSORS, now,
                max_age_seconds=userdata["recommender"].max_age_seconds,
                window=userdata["recommender"].window))
    all_indoor_samples += lacrosse_indoor
    all_outdoor_samples += lacrosse_outdoor
    indoor = average_zone_samples(indoor_samples)
    outdoor = average_zone_samples(outdoor_samples)
    dust_alert, dust_expires = active_dust_alert(
        userdata["db"].get_nws_alerts(), now)
    if indoor is None or outdoor is None:
        missing = "indoor" if indoor is None else "outdoor"
        prefix = "closing" if state == "OPEN" else "staying closed"
        decision = Decision(
            "CLOSED", None, [f"{prefix}: no fresh {missing} readings"])
    else:
        decision = decide(
            settings,
            choice.season,
            Conditions(indoor[0], indoor[2], outdoor[0], outdoor[2]),
            forecast,
            now,
            state=state,
            direction=direction,
            dust_alert=dust_alert,
        )

    windows = []
    if indoor is not None:
        windows = predict_windows(
            settings,
            choice.season,
            indoor[0],
            indoor[2],
            forecast,
            now,
            state=decision.state,
            direction=decision.direction,
            dust_alert=dust_alert,
            dust_expires=dust_expires,
        )
    result = next_24h_range_c(forecast, now) if forecast else None
    details = {
        "season": choice.season,
        "season_label": SEASON_LABELS.get(choice.season),
        "season_reason": choice.reason,
        "direction": decision.direction,
        "predicted_windows": [
            {
                "start": window.start.isoformat(),
                "end": window.end.isoformat(),
                "direction": window.direction,
            }
            for window in windows
        ],
        "overnight_low_c": overnight_low_c(forecast, now) if forecast else None,
        "next_24h_high_c": result[1] if result else None,
        "rain_chance": rain_chance_percent(forecast, now) if forecast else None,
        "forecast_updated_at": (
            forecast.fetched_at.isoformat() if forecast else None),
    }
    userdata["seasonal_season"] = choice.season
    userdata["seasonal_state"] = decision.state
    userdata["seasonal_direction"] = decision.direction
    return {
        "decision": decision,
        "details": details,
        "settings": settings,
        "season": choice.season,
        "forecast": forecast,
        "now": now,
        "dust_alert": dust_alert,
        "baseline_samples": (indoor_samples, outdoor_samples),
        "all_samples": (all_indoor_samples, all_outdoor_samples),
        "indoor": indoor,
        "outdoor": outdoor,
    }

def seasonal_recommendation(userdata, hidden, now=None, forecast=None):
    """Judge the house now and build dashboard details (#65)."""
    evaluation = seasonal_evaluation(
        userdata, hidden, now=now, forecast=forecast)
    decision = evaluation["decision"]
    return decision.state, decision.reasons, evaluation["details"]

def record_comparison_snapshots(userdata, evaluation):
    """Store due five-minute comparison snapshots (#68, Module 4).

    Called only from publish_recommendation(), in the Message
    Queuing Telemetry Transport (MQTT) callback thread that owns
    the official recommender and latch. Sensor and ecobee
    publishes already arrive on a five-minute cadence; the
    five-minute bucket guard means extra publishes do not create
    extra snapshots, and the La Crosse poller stays store-only.

    Candidate failure is isolated by the caller: comparisons may
    never block or change the official verdict, flips, or alerts.
    Returns the number of snapshots inserted.
    """
    now = evaluation["now"]
    bucket = now.replace(
        minute=(now.minute // 5) * 5, second=0, microsecond=0)
    if userdata.get("comparison_snapshot_bucket") == bucket:
        return 0
    engine = userdata.setdefault("comparison_engine", ComparisonEngine())
    inserted = 0
    for definition in engine.definitions:
        if definition.candidate_kind != "current_plus_lacrosse":
            continue
        lacrosse_indoor, lacrosse_outdoor = (
            userdata["db"].get_lacrosse_recommendation_samples(
                LACROSSE_SENSORS,
                now,
                max_age_seconds=userdata["recommender"].max_age_seconds,
                window=userdata["recommender"].window,
            )
        )
        groups = userdata.get("comparison_groups") or {
            "a": {"nodes": True, "ecobee": True, "lacrosse": False},
            "b": {"nodes": True, "ecobee": True, "lacrosse": True},
        }
        all_indoor, all_outdoor = evaluation.get(
            "all_samples", evaluation["baseline_samples"])
        def side_samples(side):
            if userdata.get("comparison_mode") == "individual":
                chosen = (userdata.get("comparison_sensors") or {}).get(side, [])
                return (
                    tuple(s for s in all_indoor if s.node_id in chosen),
                    tuple(s for s in all_outdoor if s.node_id in chosen),
                )
            chosen = groups[side]
            return (
                tuple(sample for sample in all_indoor
                    if chosen.get(sample.source, True)),
                tuple(sample for sample in all_outdoor
                    if chosen.get(sample.source, True)),
            )
        result = engine.evaluate(
            definition,
            evaluation["decision"],
            side_samples("a"),
            side_samples("b"),
            evaluation["settings"],
            evaluation["season"],
            evaluation["forecast"],
            now,
            dust_alert=evaluation["dust_alert"],
        )
        if userdata["db"].record_comparison_snapshot(
                definition, result, now, evaluation["season"],
                userdata.get("comparison_mode", "group")):
            inserted += 1
    userdata["comparison_snapshot_bucket"] = bucket
    return inserted

def thermostat_statuses(rows):
    """Database thermostat rows as seasonal.ThermostatStatus values.

    Only mode and time cross this boundary. Target and thresholds
    stay in the database until Settings proves which value it should
    suggest; season selection never uses thermostat temperatures.
    """
    statuses = {}
    for alias, row in (rows or {}).items():
        try:
            updated = datetime.fromisoformat(row["updated_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        statuses[alias] = ThermostatStatus(alias, row.get("mode"), updated)
    return statuses

def drain_ecobee_updates(userdata):
    """Apply queued ecobee polls in the MQTT callback thread.

    The poller owns network and its own database connection; this
    thread alone owns the recommender, seasonal latch, flips, and
    alerts, so no lock is needed. Ecobee humidity is deliberately
    not fed to the average, even for a promoted thermostat: remotes
    have none and the thermostat value may be derived, while ESP32
    humidity is the settled dew-point source. Other/none/unassigned
    removes any old group membership.
    """
    updates = userdata.get("ecobee_updates")
    if updates is None:
        return False
    changed = False
    while True:
        try:
            update = updates.get_nowait()
        except queue.Empty:
            return changed
        userdata["thermostats"] = update["thermostats"]
        for item in update["items"]:
            age = 0.0
            try:
                stamp = datetime.fromisoformat(item["ts"])
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                age = max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())
            except (KeyError, TypeError, ValueError):
                pass
            location_type = item.get("type") or "none"
            if (location_type == "other"
                    and item["node_id"].endswith("-thermostat")):
                # Thermostats count in the Ecobee group (#94 build).
                location_type = "indoor"
            userdata["recommender"].update(
                item["node_id"], item["temp_c"], item.get("humidity"),
                ts=time.monotonic() - age,
                location_type=location_type,
            )
        changed = True

def publish_recommendation(client, userdata):
    """Drain ecobee data, judge once, and publish every consumer.

    Sensor readings and the ecobee wake-up share this path, so a
    flip can be logged or alerted only once. Suspect detection stays
    ESP32-only: ecobee values are quantized, rooms legitimately
    differ, and a steady room could look stuck. Silence health
    checks still see ecobee history in the database.
    """
    drain_ecobee_updates(userdata)
    hidden = userdata["db"].get_retired_node_ids()
    evaluation = seasonal_evaluation(userdata, hidden)
    try:
        userdata["db"].record_nws_forecast(evaluation["forecast"])
    except Exception as error:
        print(f"NWS forecast store failed ({type(error).__name__})",
            flush=True)
    decision = evaluation["decision"]
    verdict, reasons = decision.state, decision.reasons
    userdata["db"].set_latest_recommendation(
        verdict, reasons, evaluation["details"])
    try:
        record_comparison_snapshots(userdata, evaluation)
    except Exception as error:
        # Comparisons are observational. A candidate or snapshot
        # failure must never delay flips, alerts, or publishing.
        print(f"comparison snapshot failed ({type(error).__name__})",
            flush=True)
    node_temps = {
        node: temp for node, temp in
        userdata["recommender"].node_averages(hidden=hidden).items()
        if not node.startswith("ecobee-")
    }
    node_types = {
        node: kind for node, kind in
        userdata["recommender"].node_types(hidden=hidden).items()
        if not node.startswith("ecobee-")
    }
    suspects = userdata["detector"].check(
        node_temps, nws_temp_c=get_forecast_temp_c(), node_types=node_types)
    if suspects != userdata.get("last_suspects"):
        save_suspects("suspect_state.json", suspects)
        userdata["last_suspects"] = suspects
    if verdict != userdata["last_verdict"]:
        userdata["db"].insert_event(
            "recommendation", f"{userdata['last_verdict']} -> {verdict}")
        print(f"Recommendation flipped: {userdata['last_verdict']} -> {verdict}",
              flush=True)
        userdata["last_verdict"] = verdict
        ntfy_cfg = userdata.get("ntfy", {})
        if ntfy_cfg.get("enabled", True):
            send_flip(
                ntfy_cfg.get("topic", ""), verdict, reasons,
                ntfy_cfg.get("quiet_start", 22),
                ntfy_cfg.get("quiet_end", 7))
    # Retained: the verdict is state, not an event.
    client.publish(
        "homeclimate/recommendation",
        json.dumps({"recommendation": verdict, "reasons": reasons}),
        retain=True)
    # D10 (#63): synthetic ecobee devices have no display number,
    # so they can never enter this gateway LED mapping.
    mapping = userdata["db"].get_display_mapping()
    if mapping != userdata.get("last_display_mapping"):
        client.publish("homeclimate/gateway/display",
                       json.dumps(mapping), retain=True)
        userdata["last_display_mapping"] = mapping
    return verdict, reasons

def poll_ecobees_once(db, updates, reader=read_ecobees):
    """One read-only poll: store it, queue it, return True if queued."""
    readings = reader()
    items, modes = [], []
    for alias in ("Home", "Hall"):
        reading = (readings or {}).get(alias)
        if reading is None:
            continue
        try:
            items.extend(db.record_ecobee_reading(reading))
        except Exception as error:
            print(f"ecobee: {alias} store failed ({type(error).__name__})",
                  flush=True)
            continue
        modes.append(f"{alias} {reading.mode}")
    if not modes:
        return False
    updates.put({
        "items": items,
        "thermostats": thermostat_statuses(db.get_thermostat_statuses()),
    })
    print(f"ecobee: {', '.join(modes)}; {len(items)} node reading(s)",
          flush=True)
    return True

def ecobee_poller(db_path, client, updates, stop_event,
                  reader=read_ecobees, interval=ECOBEE_POLL_SECONDS):
    """Poll Home/Hall now and every five minutes, read-only (#65).

    Own database connection, like the NWS poller. Missing optional library, pairing file, network,
    or a store failure leaves the ESP32-only service running. The
    wait subtracts poll time, so an 11-second read keeps a five-
    minute cadence. If the wake-up publish fails, the queue is
    drained by the next sensor reading.
    """
    db = Database(db_path)
    try:
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                if poll_ecobees_once(db, updates, reader):
                    result = client.publish(ECOBEE_READY_TOPIC, "ready")
                    if result.rc != 0:
                        print(f"ecobee: wake-up publish failed ({result.rc})",
                              flush=True)
            except Exception as error:
                print(f"ecobee: poll failed ({type(error).__name__})", flush=True)
            stop_event.wait(max(0.0, interval - (time.monotonic() - started)))
    finally:
        db.close()

def poll_lacrosse_once(db, reader=read_lacrosse):
    """One cloud poll: store it, return new timestamps or None.

    The reader asks for the last 15 minutes and the database keeps
    each timestamp once, so overlapping polls only fill gaps. It
    already prints one bounded unavailable line (exception type
    only) when the library, login, or network fails, so None needs
    no second log line here.
    """
    sensors = reader()
    if sensors is None:
        return None
    inserted = db.record_lacrosse_sensors(sensors)
    readings = sum(len(sensor.readings) for sensor in sensors)
    print(f"lacrosse: {len(sensors)} sensor(s), {readings} reading(s), "
          f"{inserted} new timestamp(s)", flush=True)
    return inserted

def lacrosse_poller(db_path, stop_event, reader=read_lacrosse,
                    interval=LACROSSE_POLL_SECONDS, environ=None):
    """Poll La Crosse now and every five minutes, store only (#68).

    Deliberately no MQTT client, queue, or wake-up topic, unlike
    the ecobee poller: La Crosse is a comparison input, so storing
    it must not move the official recommendation, suspect flags,
    flips, or alerts. Current stays exactly today's sensors.

    Own database connection, like the other pollers. One thread
    and a wait that subtracts poll time mean polls never overlap;
    the reader's bounded calls (20 seconds each, 5 to log out)
    cannot reach the five-minute interval. Missing credentials
    disable the poller with one line instead of retrying forever.
    A cloud outage, missing optional library, or store failure
    leaves the rest of Home Climate running, and the next success
    line shows recovery. ``environ`` is injectable only for tests.
    """
    environ = os.environ if environ is None else environ
    if not environ.get(EMAIL_VARIABLE) or not environ.get(PASSWORD_VARIABLE):
        print("lacrosse: disabled, credentials not set", flush=True)
        return
    db = Database(db_path)
    try:
        while not stop_event.is_set():
            started = time.monotonic()
            try:
                poll_lacrosse_once(db, reader)
            except Exception as error:
                print(f"lacrosse: poll failed ({type(error).__name__})",
                      flush=True)
            stop_event.wait(max(0.0, interval - (time.monotonic() - started)))
    finally:
        db.close()

def release_pending_node_updates(client, db, gateway_version):
    """Send node updates held during a gateway update (issue #57).

    Only the target gateway version releases them. A failed gateway
    update therefore leaves the requests queued for a successful
    retry, instead of updating nodes that may need the new gateway.
    """
    for update in db.get_pending_node_updates():
        if update["gateway_version"] != gateway_version:
            continue
        result = client.publish(
            f"homeclimate/cmd/{update['node_id']}",
            json.dumps({"ota": True, "url": update["url"]}),
        )
        if result.rc == 0:
            db.clear_pending_node_update(update["node_id"])
            print(f"Released queued node update for {update['node_id']}",
                  flush=True)
        else:
            print(f"Queued node update for {update['node_id']} "
                  f"could not be published ({result.rc})", flush=True)
            
def on_connect(client, userdata, flags, reason_code, properties=None):
    print(f"Connected to broker: {reason_code}")
    for topic in userdata["topics"]:
        client.subscribe(topic)
        print(f"Subscribed to topic: {topic}")

def on_message(client, userdata, msg):
    if msg.topic == ECOBEE_READY_TOPIC:
        refresh_settings(userdata)
        verdict, reasons = publish_recommendation(client, userdata)
        print(f"ecobee: recommendation {verdict}: {'; '.join(reasons)}",
            flush=True)
        return
    
    if msg.topic == "homeclimate/pairing":
        handle_pairing(userdata, msg)
        return
    
    # Status messages (homeclimate/status/#) are not readings — route them
    # before the sensor path, or they'd land as NULL rows in readings.
    if msg.topic.startswith("homeclimate/status/"):
        handle_status(userdata, msg)
        return

    try:
        payload = json.loads(msg.payload.decode())
    except json.JSONDecodeError:
        print(f"Ignoring bad JSON on {msg.topic}")
        return
    node_id = payload.get("node_id")

    if not node_id:
        print(f"Ignoring message without node_id on {msg.topic}")
        return

    # Per-device temp calibration (issue #52): correct a known bias
    # (e.g. indoor0 reads ~3C high from gateway board heat) before
    # filtering and storage, so the DB, the average, and the detector
    # all see the corrected value. The journal line at the end of
    # this function still prints the raw payload.

    # Resolve the reading's identity (issue #63): the MAC comes from
    # the gateway's D6 payload (Module 3); before the gateway is
    # flashed, mac is None and resolve falls back to the node_id.
    mac = payload.get("mac")
    device_id, location_id = userdata["db"].resolve_reading_identity(node_id, mac)

    # The reading's location type (issue #63, Module 4): the
    # recommender and the suspect detector group by where a node
    # is, not by what it's called. An unknown location (None)
    # falls back to the node_id prefix inside the recommender.
    location_type = None

    if location_id is not None:
        loc = userdata["db"].get_location(location_id)

        if loc is not None:
            location_type = loc["type"]
            
    # Offset lives in the database now (issue #60 Phase 3), read
    # per reading so a settings-modal change applies live.
    offset = userdata["db"].get_temp_offset(device_id)
    temp_c = apply_calibration(
        {device_id: offset}, device_id, payload.get("temp_c"), node_id=node_id
    )
    humidity = payload.get("humidity")

    ts, age_s = reading_timestamp(payload)

    if age_s > BACKFILL_THRESHOLD_S:
        # Backfill (issue #82): store at the computed timestamp only.
        # No filter, recommender, suspect check, or flip logic — an
        # hours-old reading must not move the current verdict.
        if userdata["db"].reading_exists(node_id, ts, device_id=device_id):
            print(f"Backfill {node_id} at {ts} already stored, skipped", flush=True)
            return
        userdata["db"].insert_reading(
            node_id,
            temp_c,
            humidity,
            payload.get("batt_v"),
            payload.get("fw_version"),
            device_id=device_id,
            location_id=location_id,
            ts=ts,
        )
        print(f"Backfill {node_id} stored at {ts} (age {int(age_s)}s)", flush=True)
        return

    # A live indoor0 report proves the gateway is back, even if its
    # temperature is rejected below. Release held node updates only
    # when it reports their target gateway firmware (#57).
    if node_id == "indoor0":
        release_pending_node_updates(
            client, userdata["db"], payload.get("fw_version"))

    accepted, reason = userdata["filter"].check(
        node_id, temp_c, humidity,
        payload.get("boot_count"),
    )
    if not accepted:
        print(f"Ignoring {node_id} reading ({reason}): {msg.payload.decode()}")
        return

    userdata["db"].insert_reading(
        node_id,
        temp_c,
        humidity,
        payload.get("batt_v"),
        payload.get("fw_version"),
        device_id=device_id,
        location_id=location_id,
        ts=ts,
    )
    userdata["db"].clear_node_status(node_id)
    refresh_settings(userdata)
    userdata["recommender"].update(
        node_id, temp_c, humidity, location_type=location_type
    )    
    verdict, reasons = publish_recommendation(client, userdata)

    stamp = datetime.now().isoformat(timespec='seconds')
    print(f"{stamp} {msg.topic}: {msg.payload.decode()} -> {verdict}: {'; '.join(reasons)}")

def nws_poller(db_path, client, ntfy_cfg, nws_cfg, stop_event):
    """Background thread (issue #17): poll NWS for dust alerts.

    Polls every poll_interval_minutes; writes the current active set to
    the nws_alerts table, publishes it retained to homeclimate/alerts, and
    notifies via ntfy when a NEW warning appears — but only if the
    windows are open (verdict OPEN), and never during quiet hours. Owns
    its own Database connection — sqlite3 connections must not be shared
    across threads. paho's publish() is thread-safe.
    """
    db = Database(db_path)
    # Exact house coordinates come from the environment (systemd override)
    # — never from the repo. Falls back to the Gilbert center in config.
    lat = float(os.environ.get("NWS_LATITUDE", nws_cfg.get("latitude", 33.3528)))
    lon = float(os.environ.get("NWS_LONGITUDE", nws_cfg.get("longitude", -111.7890)))
    interval = nws_cfg.get("poll_interval_minutes", 15) * 60
    previous_ids = set()
    first_poll = True
    try:
        while not stop_event.is_set():
            alerts = fetch_dust_alerts(lat, lon)
            if alerts is not None:
                db.set_nws_alerts(alerts)
                client.publish(
                    "homeclimate/alerts",
                    json.dumps({"alerts": alerts}),
                    retain=True,
                )
                print(f"nws: {len(alerts)} active dust alert(s)")
                current_ids = {a["id"] for a in alerts}
                if not first_poll and ntfy_cfg.get("enabled", True):
                    verdict, _ = db.get_latest_recommendation()
                    for alert in alerts:
                        if alert["id"] not in previous_ids and verdict == "OPEN":
                            send_notification(
                                ntfy_cfg.get("topic", ""),
                                alert["event"],
                                alert["headline"] or alert["event"],
                                ntfy_cfg.get("quiet_start", 22),
                                ntfy_cfg.get("quiet_end", 7),
                            )
                previous_ids = current_ids
                first_poll = False
            stop_event.wait(interval)
    finally:
        db.close()

def plant_poller(db_path, ntfy_cfg, stop_event):
    """Plant freeze warnings (#94): before dark, never overnight.

    Own database connection, like the other pollers. Settings are
    read every check so the Plants card applies without a restart.
    A failed check prints and waits for the next one; it must never
    stop the logging service.
    """
    db = Database(db_path)
    try:
        while not stop_event.is_set():
            try:
                settings = db.get_settings()
                now = datetime.now(timezone.utc)
                record_outcome_if_due(db, settings, now)
                def notify(title, message):
                    if not settings["ntfy.enabled"]:
                        return False
                    return send_notification(
                        ntfy_cfg.get("topic", ""), title, message,
                        settings["ntfy.quiet_start"],
                        settings["ntfy.quiet_end"])
                check_plants_once(
                    db, settings, get_forecast(now), now, notify)
            except Exception as error:
                print(f"plants: check failed ({type(error).__name__})",
                      flush=True)
            stop_event.wait(PLANT_POLL_SECONDS)
    finally:
        db.close()

def handle_status(userdata, msg):
    """Node status message (issue #18): {"node_id": ..., "status": "ota_ready",
    "ip": ...}. Stored in node_status for the dashboard; NOT a reading."""
    try:
        payload = json.loads(msg.payload.decode())
    except json.JSONDecodeError:
        print(f"Ignoring bad status JSON on {msg.topic}")
        return
    node_id = payload.get("node_id")
    if not node_id:
        print(f"Ignoring status without node_id on {msg.topic}")
        return
    userdata["db"].set_node_status(node_id, payload.get("status", ""), payload.get("ip"))
    print(f"{datetime.now().isoformat(timespec='seconds')} STATUS {node_id}: {payload.get('status')} {payload.get('ip', '')}")

def handle_pairing(userdata, msg):
    """Pairing announcement (issue #21): {"type":"pair","node_id": ...,
    "mac": ...}. Recorded in paired_devices; the dashboard offers naming
    for devices whose node_id is empty or provisional. NOT a reading."""
    try:
        payload = json.loads(msg.payload.decode())
    except json.JSONDecodeError:
        print(f"Ignoring bad pairing JSON on {msg.topic}")
        return
    mac = payload.get("mac")
    if not mac:
        print(f"Ignoring pairing without mac on {msg.topic}")
        return
    userdata["db"].record_pairing(mac, payload.get("node_id", ""))
    print(f"{datetime.now().isoformat(timespec='seconds')} PAIR {payload.get('node_id', '')} {mac}")

def main():
    try:
        config = load_config()
    except ConfigError as e:
        print(f"Config error: {e}", flush=True)
        raise SystemExit(1)
    mqtt_config = config["mqtt"]
    db = Database(config["database"]["path"])
    db.seed_temp_offsets(config.get("calibration", {}))
    db.seed_settings(config)
    recommender = Recommender(config)
    detector = SuspectDetector(config)
    reading_filter = ReadingFilter(config)

    ntfy_cfg = config.get("ntfy", {})
    ntfy_cfg["topic"] = os.environ.get("NTFY_TOPIC", "")


    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_connect = on_connect
    client.on_message = on_message
    ecobee_updates = queue.Queue()
    topics = list(mqtt_config["topics"])
    if ECOBEE_READY_TOPIC not in topics:
        topics.append(ECOBEE_READY_TOPIC)
    client.user_data_set({
        "topics": topics, "db": db, "recommender": recommender,
        "last_verdict": "CLOSED", "ntfy": config.get("ntfy", {}),
        "filter": reading_filter, "detector": detector,
        "last_suspects": None, "ecobee_updates": ecobee_updates,
        "comparison_engine": ComparisonEngine(),
        # Freshness is judged by choose_season(); stale rows fall
        # back to forecast, fresh rows work before the first poll.
        "thermostats": thermostat_statuses(db.get_thermostat_statuses()),
    })

    # The broker may not be up yet when this service starts — retry
    # instead of crashing and letting systemd restart us in a loop.

    while True:
        try:
            client.connect(mqtt_config["host"], mqtt_config["port"])
            break
        except OSError as e:
            print(f"Broker not available: {e}. Retrying in 5 seconds...")
            time.sleep(5)

    stop_event = threading.Event()
    poller = threading.Thread(
        target=nws_poller,
        args=(config["database"]["path"], client, ntfy_cfg, config.get("nws", {}), stop_event),
        daemon=True,
    )
    poller.start()

    threading.Thread(
        target=ecobee_poller,
        args=(config["database"]["path"], client, ecobee_updates, stop_event),
        daemon=True,
    ).start()

    threading.Thread(
        target=plant_poller,
        args=(config["database"]["path"], ntfy_cfg, stop_event),
        daemon=True,
    ).start()

    threading.Thread(
        target=lacrosse_poller,
        args=(config["database"]["path"], stop_event),
        daemon=True,
    ).start()


    try:
        client.loop_forever()
    except KeyboardInterrupt:
        print("Stopping...")
    finally:
        stop_event.set()
        client.disconnect()
        db.close()

if __name__ == "__main__":
    main()