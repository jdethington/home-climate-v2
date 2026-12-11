"""Health check (issue #54): is the system still reporting?

The checker asks the database when each node last reported and flags
any node silent longer than the configured threshold. Retired devices
(removed from the dashboard) are excluded — a removed node never
reports again, so flagging it would be a permanent false alarm.

The checker (module 1) asks the database when each node last reported.
Alerting (module 2) sends an ntfy alert on a new silent episode,
re-alerts hourly (every 24h once acknowledged), and alerts on recovery;
health alerts bypass quiet hours. Scheduling (module 3) is a systemd
timer that runs this script every 5 minutes.

The NaN sensor check (issue #75, Part 2) rides on the same timer: a
sensor that keeps reporting NaN is stuck, not silent, so the silence
check never trips on it. check_nan_sensors flags nodes whose last N
readings are all NULL; run_nan_check alerts per node (respecting
quiet hours), re-alerts hourly, and alerts on recovery.
"""

import argparse
import json
import os
from datetime import datetime, timedelta, timezone

import yaml

from database import Database
from notifier import send_notification, is_quiet_hour

DEFAULT_CONFIG_PATH = "config.yaml"


def parse_ts(ts):
    """Parse a UTC ISO timestamp from the DB into an aware datetime."""
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def find_silent_nodes(last_seen, now, threshold_minutes):
    """Nodes silent longer than the threshold.

    last_seen: {node_id: datetime of last reading}.
    Returns [(node_id, silent_minutes), ...] sorted worst first.
    """
    silent = []
    for node_id, last in last_seen.items():
        minutes = (now - last).total_seconds() / 60
        if minutes > threshold_minutes:
            silent.append((node_id, minutes))
    silent.sort(key=lambda item: item[1], reverse=True)
    return silent


def check_health(db, threshold_minutes, now=None):
    """Check every known (non-hidden) node. Returns a status dict."""
    now = now or datetime.now(timezone.utc)
    last_seen = {
        node_id: parse_ts(ts) for node_id, ts in db.get_last_seen().items()
    }
    retired = db.get_retired_node_ids()
    visible = {n: t for n, t in last_seen.items() if n not in retired}
    silent = find_silent_nodes(visible, now, threshold_minutes)
    return {
        "checked_at": now.isoformat(timespec="seconds"),
        "total_nodes": len(visible),
        "silent": silent,
        "all_silent": bool(visible) and len(silent) == len(visible),
    }


def check_nan_sensors(db, streak=6):
    """Nodes whose last `streak` readings are all NULL (sensor stuck).

    A stuck sensor keeps reporting, so the #54 silence check never
    trips on it — this is the check that catches it. Retired devices are
    excluded, same as the silence check. Returns a sorted list of
    stuck node_ids.
    """
    retired = db.get_retired_node_ids()
    stuck = []
    for node_id in db.get_last_seen():
        if node_id in retired:
            continue    
        if db.get_nan_streak(node_id, streak) >= streak:
            stuck.append(node_id)
    stuck.sort()
    return stuck


# --- NaN sensor alert (issue #75, Part 2) ---


def fresh_nan_state():
    """Empty per-node NaN episode state: {node_id: episode}.

    Each episode is {"stuck_since": iso, "last_alert_at": iso or None,
    "next_alert_at": iso or None}. last_alert_at is None until the
    first alert actually sends (an episode first seen during quiet
    hours waits for the first alert, it does not count as alerted).
    """
    return {}


def load_nan_state(path):
    try:
        with open(path) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_nan_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, indent=2)


def format_nan_duration(minutes):
    """Human-friendly stuck duration (D4): X min, X hours X minutes,
    or X days X hours X minutes."""
    total = int(minutes)
    if total < 60:
        return f"{total} min"
    hours, mins = divmod(total, 60)
    min_word = "minute" if mins == 1 else "minutes"
    if hours < 24:
        hour_word = "hour" if hours == 1 else "hours"
        return f"{hours} {hour_word} {mins} {min_word}"
    days, hours = divmod(hours, 24)
    day_word = "day" if days == 1 else "days"
    hour_word = "hour" if hours == 1 else "hours"
    return f"{days} {day_word} {hours} {hour_word} {mins} {min_word}"


def format_nan_alert(node_id, minutes_stuck, kind):
    """(title, message) for a stuck / re-alert / recovered NaN alert.

    The message names the node and how long it was stuck (D5).
    """
    duration = format_nan_duration(minutes_stuck)
    if kind == "recovered":
        return ("Home Climate: sensor recovered",
                f"{node_id} is reading again — it was stuck for {duration}.")
    if kind == "realert":
        return ("Home Climate: sensor still stuck",
                f"{node_id} still stuck — no reading for {duration}.")
    return ("Home Climate: sensor stuck",
            f"{node_id} has sent no reading for {duration} — "
            "sensor may be stuck.")


def decide_nan_alerts(nan_state, stuck_nodes, now, streak_minutes):
    """What NaN alerts to send this run.

    stuck_nodes: node_ids currently stuck (from check_nan_sensors).
    Returns [(node_id, kind, title, message), ...]. A node that just
    became stuck — or one first seen during quiet hours and never
    alerted yet — alerts as "stuck"; one still stuck and past
    next_alert_at re-alerts; one no longer stuck alerts as
    "recovered" and leaves the state. This function only decides;
    the caller sends and updates the state.
    """
    alerts = []
    stuck = set(stuck_nodes)
    for node_id in sorted(stuck):
        episode = nan_state.get(node_id)
        if episode is None or episode.get("last_alert_at") is None:
            minutes = streak_minutes if episode is None else (
                (now - parse_ts(episode["stuck_since"])).total_seconds() / 60
            )
            title, message = format_nan_alert(node_id, minutes, "stuck")
            alerts.append((node_id, "stuck", title, message))
        else:
            next_at = episode.get("next_alert_at")
            if next_at is not None and now < parse_ts(next_at):
                continue
            minutes = (now - parse_ts(episode["stuck_since"])).total_seconds() / 60
            title, message = format_nan_alert(node_id, minutes, "realert")
            alerts.append((node_id, "realert", title, message))
    for node_id in sorted(nan_state):
        if node_id not in stuck:
            episode = nan_state[node_id]
            minutes = (now - parse_ts(episode["stuck_since"])).total_seconds() / 60
            title, message = format_nan_alert(node_id, minutes, "recovered")
            alerts.append((node_id, "recovered", title, message))
    return alerts


def send_nan_alert(topic, title, message, ntfy_cfg):
    """NaN alerts respect quiet hours (issue #75 decision D2)."""
    return send_notification(
        topic, title, message,
        ntfy_cfg.get("quiet_start", 22),
        ntfy_cfg.get("quiet_end", 7),
        respect_quiet_hours=True,
    )


def run_nan_check(config, db, now, dry_run=False, nan_streak=None):
    """One NaN check cycle: detect, decide, alert, update state.

    Runs inside the same 5-minute timer as the silence check.
    Episodes are per-node in nan_state.json; a new episode is
    recorded even if its first alert is deferred by quiet hours,
    so the alert fires when quiet hours end instead of being lost.
    """
    health_cfg = config.get("health", {})
    if nan_streak is None:
        nan_streak = health_cfg.get("nan_streak_readings", 6)
    realert_hours = health_cfg.get("nan_realert_hours", 1)
    state_path = health_cfg.get("nan_state_file", "nan_state.json")
    nan_state = load_nan_state(state_path)

    stuck_nodes = check_nan_sensors(db, streak=nan_streak)
    if stuck_nodes:
        for node_id in stuck_nodes:
            print(f"STUCK: {node_id} — NaN for {nan_streak} readings")
    else:
        print(f"OK: no stuck sensors (streak {nan_streak})")

    # Nodes report every 5 min, so a streak of N readings means the
    # sensor has been unable to produce a reading for about N*5 min.
    streak_minutes = nan_streak * 5
    changed = False
    for node_id in stuck_nodes:
        if node_id not in nan_state:
            nan_state[node_id] = {
                "stuck_since": (
                    now - timedelta(minutes=streak_minutes)
                ).isoformat(timespec="seconds"),
                "last_alert_at": None,
                "next_alert_at": None,
            }
            changed = True

    alerts = decide_nan_alerts(nan_state, stuck_nodes, now, streak_minutes)
    if dry_run:
        for node_id, kind, title, message in alerts:
            print(f"[dry run] would send '{title}': {message}")
        return
    if not alerts:
        if changed:
            save_nan_state(state_path, nan_state)
        return

    ntfy_cfg = config.get("ntfy", {})
    quiet = is_quiet_hour(
        datetime.now(),
        ntfy_cfg.get("quiet_start", 22),
        ntfy_cfg.get("quiet_end", 7),
    )
    topic = os.environ.get("NTFY_TOPIC", "")
    for node_id, kind, title, message in alerts:
        if quiet:
            print(f"[nan] quiet hours, deferring '{title}' for {node_id}")
            continue
        sent = send_nan_alert(topic, title, message, ntfy_cfg)
        if not sent:
            print(f"[nan] alert not sent for {node_id} — state unchanged.")
            continue
        if kind == "recovered":
            nan_state.pop(node_id, None)
            print(f"[nan] recovery alert sent for {node_id} — episode cleared.")
        else:
            episode = nan_state[node_id]
            episode["last_alert_at"] = now.isoformat(timespec="seconds")
            episode["next_alert_at"] = (
                now + timedelta(hours=realert_hours)
            ).isoformat(timespec="seconds")
        changed = True
    if changed:
        save_nan_state(state_path, nan_state)


def fresh_state():
    return {
        "silent": False,
        "silent_since": None,
        "silent_nodes": [],
        "last_alert_at": None,
        "acked_at": None,
        "next_alert_at": None,
    }


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return fresh_state()


def save_state(path, state):
    with open(path, "w") as f:
        json.dump(state, f, indent=2)


def format_alert(status, kind):
    """(title, message) for a down / realert / recovered alert."""
    if kind == "recovered":
        return ("Home Climate: recovered",
                "Readings resumed — all nodes reporting.")
    silent = status["silent"]
    if status["all_silent"]:
        longest = silent[0][1]
        title = ("Home Climate: still down" if kind == "realert"
                 else "Home Climate: system down")
        return (title,
                f"No readings from any node for {longest:.0f} min — "
                "gateway or broker may be down.")
    detail = ", ".join(
        f"{node_id} ({minutes:.0f} min)" for node_id, minutes in silent
    )
    title = ("Home Climate: still silent" if kind == "realert"
             else "Home Climate: node silent")
    return (title, f"Silent nodes: {detail}.")


def decide_alert(state, status, now):
    """What to send this run. Returns (kind, title, message) or Nones.

    kind is "down" (new episode), "realert" (still silent and due),
    or "recovered". The next-alert time lives in the state file, so
    this function needs no intervals — it just reads next_alert_at.
    """
    if status["silent"]:
        if not state.get("silent"):
            kind = "down"
        else:
            next_at = state.get("next_alert_at")
            if next_at is not None and now < parse_ts(next_at):
                return None, None, None
            kind = "realert"
        title, message = format_alert(status, kind)
        return kind, title, message
    if state.get("silent"):
        title, message = format_alert(status, "recovered")
        return "recovered", title, message
    return None, None, None


def acknowledge_episode(state, now, realert_after_ack_hours=24):
    """Acknowledge the current silent episode. Returns False if none."""
    if not state.get("silent"):
        return False
    state["acked_at"] = now.isoformat(timespec="seconds")
    state["next_alert_at"] = (
        now + timedelta(hours=realert_after_ack_hours)
    ).isoformat(timespec="seconds")
    return True


def send_health_alert(topic, title, message, ntfy_cfg):
    """Health alerts bypass quiet hours (issue #54 decision)."""
    return send_notification(
        topic, title, message,
        ntfy_cfg.get("quiet_start", 22),
        ntfy_cfg.get("quiet_end", 7),
        respect_quiet_hours=False,
    )


def print_status(status, threshold):
    if status["total_nodes"] == 0:
        print("WARNING: no nodes in the database")
    elif not status["silent"]:
        print(f"OK: {status['total_nodes']} nodes reporting "
              f"(threshold {threshold} min)")
    else:
        for node_id, minutes in status["silent"]:
            print(f"SILENT: {node_id} — no reading for {minutes:.0f} min")
        if status["all_silent"]:
            print("SYSTEM DOWN: no readings from any node")


def run_check(config, threshold=None, dry_run=False, acknowledge=False, nan_streak=None):
    """One check cycle: detect, decide, alert, update state.

    Runs the silence check (#54) and then the NaN sensor check
    (#75, Part 2) in the same cycle, so one timer run covers both.
    """
    health_cfg = config.get("health", {})
    state_path = health_cfg.get("state_file", "health_state.json")
    state = load_state(state_path)
    now = datetime.now(timezone.utc)
    if acknowledge:
        if dry_run:
            print("[dry run] would acknowledge the current episode")
            return
        if acknowledge_episode(
            state, now, health_cfg.get("realert_after_ack_hours", 24)
        ):
            save_state(state_path, state)
            print(f"Acknowledged — next re-alert at {state['next_alert_at']}")
        else:
            print("Nothing to acknowledge — no silent episode.")
        return
    if threshold is None:
        threshold = health_cfg.get("silence_minutes", 30)
    db = Database(config.get("database", {}).get("path", "homeclimate.db"))
    topic = os.environ.get("NTFY_TOPIC", "")
    ntfy_cfg = config.setdefault("ntfy", {})
    # Quiet hours / enabled live in the database (issue #60 Phase 3);
    # this runs every 5 minutes, so each run sees current settings.
    try:
        s = db.get_settings()
        ntfy_cfg["enabled"] = s["ntfy.enabled"]
        ntfy_cfg["quiet_start"] = s["ntfy.quiet_start"]
        ntfy_cfg["quiet_end"] = s["ntfy.quiet_end"]
    except Exception as e:
        print(f"Settings read failed, using config: {e}", flush=True)
    status = check_health(db, threshold, now=now)
    print_status(status, threshold)
    kind, title, message = decide_alert(state, status, now)
    if kind is None:
        if status["silent"] and not dry_run:
            state["silent_nodes"] = [n for n, _ in status["silent"]]
            save_state(state_path, state)
    elif dry_run:
        print(f"[dry run] would send '{title}': {message}")
    else:
        sent = send_health_alert(topic, title, message, ntfy_cfg)
        if not sent:
            print("Alert not sent (no topic set, or ntfy unreachable) — "
                  "state unchanged.")
        elif kind in ("down", "realert"):
            state["silent"] = True
            state["silent_since"] = (
                state.get("silent_since") or now.isoformat(timespec="seconds")
            )
            state["silent_nodes"] = [n for n, _ in status["silent"]]
            state["last_alert_at"] = now.isoformat(timespec="seconds")
            interval = (
                health_cfg.get("realert_after_ack_hours", 24)
                if state.get("acked_at")
                else health_cfg.get("realert_hours", 1)
            )
            state["next_alert_at"] = (
                now + timedelta(hours=interval)
            ).isoformat(timespec="seconds")
            save_state(state_path, state)
        else:  # recovered
            save_state(state_path, fresh_state())
            print("Recovery alert sent — episode cleared.")

    run_nan_check(config, db, now, dry_run=dry_run, nan_streak=nan_streak)


def load_config(path=DEFAULT_CONFIG_PATH):
    with open(path) as f:
        return yaml.safe_load(f)


def main():
    parser = argparse.ArgumentParser(description="Check node silence (#54) and stuck sensors (#75).")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--threshold-minutes", type=float, default=None,
                        help="Override config health.silence_minutes (testing).")
    parser.add_argument("--nan-streak-readings", type=int, default=None,
                        help="Override config health.nan_streak_readings (testing).")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print the alert that would be sent; send nothing, write nothing.")
    parser.add_argument("--acknowledge", action="store_true",
                        help="Acknowledge the current silent episode (re-alerts switch to 24h).")
    args = parser.parse_args()
    config = load_config(args.config)
    run_check(config, threshold=args.threshold_minutes,
              dry_run=args.dry_run, acknowledge=args.acknowledge,
              nan_streak=args.nan_streak_readings)
    

if __name__ == "__main__":
    main()
