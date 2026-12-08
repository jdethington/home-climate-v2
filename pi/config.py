"""Config loading + validation (issue #64).

A mis-indented config.yaml killed the homeclimate service twice
(issues #18 and #21) with a bare KeyError. Loading now validates
the config up front and fails fast with one clear error naming
every missing or wrong-typed key, instead of crashing mid-run.

Two tiers:
- REQUIRED: keys the code reads with bare [] access
  (mqtt.host/port/topics, database.path). Missing one is fatal.
- OPTIONAL: keys read with .get() defaults. Absent is fine, but a
  present value of the wrong type is flagged — a typo like
  max_jump_c: "ten" would otherwise break at runtime.
"""

import yaml


class ConfigError(Exception):
    """Raised when config.yaml is missing, unparseable, or invalid."""
    pass


REQUIRED = {
    "mqtt.host": str,
    "mqtt.port": int,
    "mqtt.topics": list,
    "database.path": str,
}

OPTIONAL = {
    "recommendation.open_margin_c": (int, float),
    "recommendation.hold_margin_c": (int, float),
    "recommendation.dewpoint_margin_c": (int, float),
    "recommendation.average_readings": int,
    "data_quality.max_jump_c": (int, float),
    "data_quality.max_age_minutes": (int, float),
    "data_quality.suspect_indoor_c": (int, float),
    "data_quality.suspect_outdoor_c": (int, float),
    "data_quality.suspect_nws_c": (int, float),
    "data_quality.suspect_stuck_hours": (int, float),
    "data_quality.suspect_stuck_c": (int, float),
    "dashboard.port": int,
    "dashboard.lan_subnet": str,
    "dashboard.session_days": int,
    "dashboard.login_max_attempts": int,
    "dashboard.login_lockout_minutes": int,
    "firmware.dir": str,
    "firmware.base_url": str,
    "ntfy.enabled": bool,
    "ntfy.quiet_start": int,
    "ntfy.quiet_end": int,
    "nws.latitude": (int, float),
    "nws.longitude": (int, float),
    "nws.poll_interval_minutes": (int, float),
    "health.silence_minutes": (int, float),
    "health.realert_hours": (int, float),
    "health.realert_after_ack_hours": (int, float),
    "health.state_file": str,
    "health.nan_streak_readings": int,
    "health.nan_realert_hours": (int, float),
    "health.nan_state_file": str,
    "backup.local_dir": str,
    "backup.keep_local_days": int,
    "backup.keep_cloud_days": int,
    "backup.destinations": list,
}


def _lookup(config, dotted):
    """Walk a dotted path; return (value, error).

    error is None on success, else a message naming the problem:
    a missing key, or an intermediate that is not a section.
    """
    parts = dotted.split(".")
    node = config
    for i, part in enumerate(parts):
        if not isinstance(node, dict):
            return None, f"{'.'.join(parts[:i])} must be a section, got {type(node).__name__}"
        if part not in node:
            return None, f"missing key: {dotted}"
        node = node[part]
    return node, None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _check(path, value, expected, errors):
    """Append an error if value does not match expected.

    expected is a type (str/int/bool/list) or (int, float) for numbers.
    bool is never a valid int/float here (bool is an int subclass).
    """
    if expected is str:
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{path} must be a non-empty string, got {value!r}")
    elif expected is bool:
        if not isinstance(value, bool):
            errors.append(f"{path} must be true/false, got {value!r}")
    elif expected is int:
        if not _is_int(value):
            errors.append(f"{path} must be an integer, got {value!r}")
    elif expected == (int, float):
        if not _is_number(value):
            errors.append(f"{path} must be a number, got {value!r}")
    elif expected is list:
        if not isinstance(value, list):
            errors.append(f"{path} must be a list, got {value!r}")
    else:
        raise AssertionError(f"unknown expected type for {path}: {expected!r}")


def validate_config(config):
    """Check a parsed config dict; raise ConfigError listing every problem.

    Collects all errors instead of stopping at the first, so one
    fix pass covers everything. Returns the config unchanged.
    """
    errors = []
    if not isinstance(config, dict):
        raise ConfigError(
            f"config must be a mapping of sections, got {type(config).__name__}"
        )
    for path, expected in REQUIRED.items():
        value, err = _lookup(config, path)
        if err:
            errors.append(err)
            continue
        _check(path, value, expected, errors)
    for path, expected in OPTIONAL.items():
        value, err = _lookup(config, path)
        if err:
            # Optional and absent is fine; a non-dict section is a
            # real problem, not an absence.
            if err.startswith("missing key"):
                continue
            errors.append(err)
            continue
        _check(path, value, expected, errors)
    # mqtt.topics must be a non-empty list of non-empty strings.
    topics, err = _lookup(config, "mqtt.topics")
    if err is None and isinstance(topics, list):
        if not topics:
            errors.append("mqtt.topics must not be empty")
        else:
            for topic in topics:
                if not isinstance(topic, str) or not topic.strip():
                    errors.append(f"mqtt.topics must contain only non-empty strings, got {topic!r}")
                    break
    # backup.destinations, if present, must be a list of strings.
    dests, err = _lookup(config, "backup.destinations")
    if err is None and isinstance(dests, list):
        for dest in dests:
            if not isinstance(dest, str):
                errors.append(f"backup.destinations must contain only strings, got {dest!r}")
                break
    # calibration, if present, must map device MACs (or node ids during
    # the transition) to numbers.
    calib, err = _lookup(config, "calibration")
    if err is None:
        if not isinstance(calib, dict):
            errors.append(f"calibration must be a section, got {type(calib).__name__}")
        else:
            for node_id, offset in calib.items():
                if not _is_number(offset):
                    errors.append(f"calibration.{node_id} must be a number, got {offset!r}")
    if errors:
        raise ConfigError("Invalid config:\n" + "\n".join(f"  - {e}" for e in errors))
    return config


def load_config(path="config.yaml"):
    """Load config.yaml and validate it; raise ConfigError on any problem."""
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except OSError as e:
        raise ConfigError(f"could not read config file {path}: {e}")
    except yaml.YAMLError as e:
        raise ConfigError(f"config file {path} is not valid YAML: {e}")
    if config is None:
        raise ConfigError(f"config file {path} is empty")
    return validate_config(config)
