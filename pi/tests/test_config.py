"""Tests for pi/config.py (issue #64)."""

from pathlib import Path

from config import ConfigError, load_config, validate_config


def valid_config():
    return {
        "mqtt": {"host": "192.168.0.104", "port": 1883, "topics": ["homeclimate/sensor/#"]},
        "database": {"path": "homeclimate.db"},
        "recommendation": {"average_readings": 3},
        "data_quality": {"max_jump_c": 10.0},
    }


def test_valid_config_passes():
    assert validate_config(valid_config()) == valid_config()


def test_missing_mqtt_section_names_all_three_keys():
    cfg = valid_config()
    del cfg["mqtt"]
    try:
        validate_config(cfg)
    except ConfigError as e:
        msg = str(e)
    else:
        raise AssertionError("expected ConfigError")
    assert "mqtt.host" in msg
    assert "mqtt.port" in msg
    assert "mqtt.topics" in msg


def test_missing_database_path():
    cfg = valid_config()
    del cfg["database"]["path"]
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "database.path" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_topics_deindented_to_top_level():
    # The #18/#21 bug: topics: sat at top level instead of under mqtt:.
    cfg = valid_config()
    cfg["topics"] = cfg["mqtt"].pop("topics")
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "mqtt.topics" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_port_must_be_an_integer():
    cfg = valid_config()
    cfg["mqtt"]["port"] = "1883"
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "mqtt.port" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_topics_must_be_a_list():
    cfg = valid_config()
    cfg["mqtt"]["topics"] = "homeclimate/sensor/#"
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "mqtt.topics" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_topics_must_not_be_empty():
    cfg = valid_config()
    cfg["mqtt"]["topics"] = []
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "mqtt.topics" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_topics_must_contain_strings():
    cfg = valid_config()
    cfg["mqtt"]["topics"] = ["homeclimate/sensor/#", 42]
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "mqtt.topics" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_optional_key_wrong_type_is_flagged():
    cfg = valid_config()
    cfg["recommendation"]["average_readings"] = "three"
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "recommendation.average_readings" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_optional_section_absent_is_fine():
    cfg = {"mqtt": {"host": "h", "port": 1883, "topics": ["t"]}, "database": {"path": "d.db"}}
    assert validate_config(cfg) == cfg


def test_calibration_must_be_a_section():
    cfg = valid_config()
    cfg["calibration"] = "indoor0"
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "calibration" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_calibration_offset_must_be_a_number():
    cfg = valid_config()
    cfg["calibration"] = {"indoor0": "-3.0"}
    try:
        validate_config(cfg)
    except ConfigError as e:
        assert "calibration.indoor0" in str(e)
    else:
        raise AssertionError("expected ConfigError")


def test_multiple_errors_are_all_listed():
    cfg = valid_config()
    del cfg["mqtt"]["host"]
    del cfg["database"]["path"]
    try:
        validate_config(cfg)
    except ConfigError as e:
        msg = str(e)
    else:
        raise AssertionError("expected ConfigError")
    assert "mqtt.host" in msg
    assert "database.path" in msg


def test_load_config_reads_a_valid_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text('mqtt:\n  host: "h"\n  port: 1883\n  topics: ["t"]\ndatabase:\n  path: "d.db"\n')
    assert load_config(str(path))["mqtt"]["host"] == "h"


def test_load_config_missing_file(tmp_path):
    try:
        load_config(str(tmp_path / "nope.yaml"))
    except ConfigError:
        pass
    else:
        raise AssertionError("expected ConfigError")


def test_load_config_bad_yaml(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("mqtt: [unclosed\n")
    try:
        load_config(str(path))
    except ConfigError:
        pass
    else:
        raise AssertionError("expected ConfigError")


def test_load_config_empty_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("")
    try:
        load_config(str(path))
    except ConfigError:
        pass
    else:
        raise AssertionError("expected ConfigError")


def test_checked_in_config_is_valid():
    # The repo's own config.yaml must pass validation.
    # Resolve it next to this test file (pi/config.yaml), not the
    # working directory — pytest may run from the repo root.
    path = Path(__file__).resolve().parent.parent / "config.yaml"
    cfg = load_config(str(path))
    assert cfg["mqtt"]["host"]
    assert cfg["database"]["path"]
