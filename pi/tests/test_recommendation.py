"""Tests for pi/recommendation.py (issue #24)."""

import math

import pytest

from recommendation import apply_calibration, dew_point, NodeAverage, Recommender, ReadingFilter, SuspectDetector


# --- dew point (Magnus formula) ---

def test_dew_point_known_value():
    # 25C at 50% RH -> dew point ~13.8C (standard Magnus result).
    assert dew_point(25, 50) == pytest.approx(13.8, abs=0.1)


def test_dew_point_at_saturation():
    # At 100% RH the dew point equals the air temperature.
    assert dew_point(20, 100) == pytest.approx(20.0, abs=0.01)


def test_dew_point_missing_data():
    assert dew_point(None, 50) is None
    assert dew_point(25, None) is None
    assert dew_point(25, 0) is None


# --- rolling average ---

def test_average_of_three():
    avg = NodeAverage(3)
    avg.add(20, 40)
    avg.add(22, 40)
    avg.add(24, 40)
    temp, hum, dp = avg.average()
    assert temp == pytest.approx(22.0)
    assert hum == pytest.approx(40.0)


def test_average_drops_oldest():
    avg = NodeAverage(3)
    for t in (20, 22, 24, 26):
        avg.add(t, 40)
    temp, _, _ = avg.average()
    assert temp == pytest.approx(24.0)  # (22 + 24 + 26) / 3


def test_average_skips_nan():
    avg = NodeAverage(3)
    avg.add(20, 40)
    avg.add(math.nan, 40)
    avg.add(22, 40)
    temp, _, _ = avg.average()
    assert temp == pytest.approx(21.0)


def test_average_empty_is_none():
    assert NodeAverage(3).average() is None


# --- recommender (hysteresis + dew-point gate) ---
# window=1 so each update fully replaces the average — the window
# behavior is covered by the NodeAverage tests above.

def _recommender():
    return Recommender({"recommendation": {"average_readings": 1}})


def test_opens_when_cooler_and_dry():
    r = _recommender()
    r.update("indoor1", 25, 40)
    r.update("outdoor1", 20, 30)
    state, _ = r.recommend()
    assert state == "OPEN"


def test_stays_closed_below_open_margin():
    r = _recommender()
    r.update("indoor1", 25, 40)
    r.update("outdoor1", 24, 30)  # margin 1.0C < open 2.0C
    state, _ = r.recommend()
    assert state == "CLOSED"


def test_hysteresis_holds_then_closes():
    r = _recommender()
    r.update("indoor1", 25, 40)
    r.update("outdoor1", 20, 30)
    assert r.recommend()[0] == "OPEN"
    # Margin 1.0C: at the hold threshold, still open.
    r.update("outdoor1", 24, 30)
    assert r.recommend()[0] == "OPEN"
    # Margin 0.5C: below hold, closes.
    r.update("outdoor1", 24.5, 30)
    assert r.recommend()[0] == "CLOSED"


def test_dew_point_gate_blocks_opening():
    r = _recommender()
    r.update("indoor1", 25, 40)
    # 5C cooler, but humid outside — outdoor dew point is above indoor.
    r.update("outdoor1", 20, 90)
    state, _ = r.recommend()
    assert state == "CLOSED"


def test_dew_point_gate_closes_open_verdict():
    r = _recommender()
    r.update("indoor1", 25, 40)
    r.update("outdoor1", 20, 30)
    assert r.recommend()[0] == "OPEN"
    r.update("outdoor1", 20, 90)  # humidity jumps, gate fails
    assert r.recommend()[0] == "CLOSED"


def test_waiting_for_readings():
    r = _recommender()
    state, reasons = r.recommend()
    assert state == "CLOSED"
    assert "no fresh indoor readings — staying closed" in reasons
    r.update("indoor1", 25, 40)
    _, reasons = r.recommend()
    assert "no fresh outdoor readings — staying closed" in reasons


def test_unknown_node_ids_ignored():
    r = _recommender()
    r.update("node-B204", 20, 30)  # provisional id, no zone
    _, reasons = r.recommend()
    assert "no fresh indoor readings — staying closed" in reasons

def test_recommender_groups_by_location_type():
    # Issue #63, Module 4: grouping comes from the location's type,
    # not the node's name. A provisional id with an indoor type
    # feeds the indoor average.
    r = _recommender()
    r.update("node-ABCD", 25, 40, location_type="indoor")
    r.update("outdoor1", 20, 30, location_type="outdoor")
    state, _ = r.recommend()
    assert state == "OPEN"


def test_recommender_unknown_location_type_feeds_no_average():
    # A location type that is neither indoor nor outdoor (a future
    # type, e.g. a garage) feeds neither average — never guess.
    r = _recommender()
    r.update("node-ABCD", 25, 40, location_type="garage")
    r.update("outdoor1", 20, 30, location_type="outdoor")
    _, reasons = r.recommend()
    assert "no fresh indoor readings — staying closed" in reasons


def test_recommender_node_moving_zones():
    # A node that moves (e.g. pantry -> backyard) stops feeding
    # the zone it left. node_types() tracks the current type.
    r = _recommender()
    r.update("node-ABCD", 25, 40, location_type="indoor")
    r.update("outdoor1", 20, 30, location_type="outdoor")
    assert r.recommend()[0] == "OPEN"
    assert r.node_types() == {"node-ABCD": "indoor", "outdoor1": "outdoor"}
    # The node moves outdoors.
    r.update("node-ABCD", 20, 30, location_type="outdoor")
    assert r.node_types() == {"node-ABCD": "outdoor", "outdoor1": "outdoor"}
    # No indoor readings left — the verdict closes (it was OPEN,
    # so this is a "closing", not a "staying closed").
    state, reasons = r.recommend()
    assert state == "CLOSED"
    assert "closing: no fresh indoor readings" in reasons

def test_detector_groups_by_node_types():
    # Issue #63, Module 4: the suspect detector groups by location
    # type, not name. A provisional id with an indoor type joins
    # the indoor majority vote.
    d = make_detector()
    node_temps = {"node-ABCD": 27.0, "indoor1": 22.0, "indoor2": 22.5}
    node_types = {"node-ABCD": "indoor", "indoor1": "indoor", "indoor2": "indoor"}
    suspects = d.check(node_temps, now=0, node_types=node_types)
    assert "node-ABCD" in suspects
    assert "indoor1" not in suspects and "indoor2" not in suspects


def test_hidden_nodes_excluded_from_average():
    r = Recommender({"recommendation": {"average_readings": 1}})
    r.update("indoor1", 20.0, 50.0)
    r.update("indoor2", 30.0, 50.0)  # would skew the average if counted
    r.update("outdoor1", 10.0, 50.0)
    state, reasons = r.recommend(hidden={"indoor2"})
    assert state == "OPEN"
    # The indoor average is 20.0C (indoor2 excluded), not 25.0C.
    assert "20.0C" in reasons[0]


# --- ingestion filter (issue #52a) ---

def make_filter(max_jump_c=10.0):
    return ReadingFilter({"data_quality": {"max_jump_c": max_jump_c}})


def test_filter_first_reading_discarded():
    f = make_filter()
    accepted, reason = f.check("indoor1", 21.0, 50.0, boot_count=1)
    assert accepted is False
    assert reason == "first reading after boot"
    # The next wake (boot_count 2) is accepted.
    assert f.check("indoor1", 21.5, 50.0, boot_count=2) == (True, "")
    assert f.check("indoor1", 21.2, 51.0, boot_count=3) == (True, "")


def test_filter_boot_reset_discards():
    f = make_filter()
    assert f.check("indoor1", 21.0, 50.0, boot_count=5) == (False, "first reading after boot")
    assert f.check("indoor1", 21.0, 50.0, boot_count=6) == (True, "")
    # Power-on reset: the counter drops back to 1.
    accepted, reason = f.check("indoor1", 21.0, 50.0, boot_count=1)
    assert accepted is False
    assert reason == "first reading after boot"
    # The following wake is fine again.
    assert f.check("indoor1", 21.0, 50.0, boot_count=2) == (True, "")


def test_filter_boot_count_zero_skips_boot_check():
    # The always-on gateway reports boot_count 0 — no boot info.
    f = make_filter()
    assert f.check("indoor0", 26.0, 40.0, boot_count=0) == (True, "")
    assert f.check("indoor0", 26.5, 41.0, boot_count=0) == (True, "")


def test_filter_boot_count_none_skips_boot_check():
    f = make_filter()
    assert f.check("indoor1", 21.0, 50.0, boot_count=None) == (True, "")


def test_filter_rejects_out_of_range():
    f = make_filter()
    f.check("indoor1", 21.0, 50.0, boot_count=1)  # establish baseline
    f.check("indoor1", 21.0, 50.0, boot_count=2)
    assert f.check("indoor1", -45.0, 50.0, boot_count=3)[0] is False
    assert f.check("indoor1", 90.0, 50.0, boot_count=3)[0] is False
    assert f.check("indoor1", 21.0, 0.0, boot_count=3)[0] is False
    assert f.check("indoor1", 21.0, 101.0, boot_count=3)[0] is False
    assert f.check("indoor1", 21.0, 50.0, boot_count=3) == (True, "")


def test_filter_jump_spike_discarded():
    f = make_filter()
    f.check("indoor1", 20.0, 50.0, boot_count=1)
    f.check("indoor1", 20.0, 50.0, boot_count=2)
    # A one-off dip to 0C is discarded...
    accepted, reason = f.check("indoor1", 0.0, 50.0, boot_count=3)
    assert accepted is False
    assert "jump" in reason
    # ...and the next normal reading is accepted (last good is still 20C).
    assert f.check("indoor1", 20.5, 50.0, boot_count=4) == (True, "")


def test_filter_jump_step_accepted_on_confirm():
    f = make_filter()
    f.check("indoor1", 20.0, 50.0, boot_count=1)
    f.check("indoor1", 20.0, 50.0, boot_count=2)
    # A real step (node moved): first reading at the new temp is held...
    assert f.check("indoor1", 35.0, 50.0, boot_count=3)[0] is False
    # ...the second one agreeing with it is accepted as a real change.
    assert f.check("indoor1", 35.5, 50.0, boot_count=4) == (True, "")
    # And the new baseline is 35C, so a further small move is fine.
    assert f.check("indoor1", 35.2, 50.0, boot_count=5) == (True, "")


def test_filter_nan_passes_through():
    # NaN is the dead-sensor signal, not garbage — stored as NULL.
    f = make_filter()
    assert f.check("indoor1", float("nan"), float("nan"), boot_count=1) == (True, "")
    assert f.check("indoor1", None, None, boot_count=2) == (True, "")


# --- module 2: stale expiry (#52) ---

def make_recommender(max_age_minutes=15.0, window=3):
    cfg = {
        "recommendation": {
            "average_readings": window,
            "open_margin_c": 2.0,
            "hold_margin_c": 1.0,
            "dewpoint_margin_c": 1.0,
        },
        "data_quality": {"max_age_minutes": max_age_minutes},
    }
    return Recommender(cfg)

def test_average_drops_stale_readings():
    avg = NodeAverage(window=3, max_age_seconds=900)
    avg.add(20.0, 50.0, ts=0)
    avg.add(22.0, 50.0, ts=840)
    a = avg.average(now=960)
    assert a is not None and a[0] == 22.0
    assert avg.average(now=1800) is None

def test_stale_zone_closes_open_verdict():
    r = make_recommender()
    r.update("indoor1", 24.0, 50.0, ts=0)
    r.update("outdoor1", 20.0, 50.0, ts=0)
    assert r.recommend(now=0)[0] == "OPEN"
    state, reasons = r.recommend(now=16 * 60)
    assert state == "CLOSED"
    assert any("no fresh" in x for x in reasons)

def test_fresh_readings_keep_open():
    r = make_recommender()
    r.update("indoor1", 24.0, 50.0, ts=0)
    r.update("outdoor1", 20.0, 50.0, ts=0)
    assert r.recommend(now=0)[0] == "OPEN"
    r.update("indoor1", 24.0, 50.0, ts=10 * 60)
    r.update("outdoor1", 20.0, 50.0, ts=10 * 60)
    assert r.recommend(now=10 * 60)[0] == "OPEN"

def test_one_stale_zone_closes():
    r = make_recommender()
    r.update("indoor1", 24.0, 50.0, ts=0)
    r.update("outdoor1", 20.0, 50.0, ts=0)
    assert r.recommend(now=0)[0] == "OPEN"
    r.update("indoor1", 24.0, 50.0, ts=10 * 60)
    state, reasons = r.recommend(now=16 * 60)
    assert state == "CLOSED"
    assert any("outdoor" in x for x in reasons)

def test_stale_while_closed_stays_closed():
    r = make_recommender()
    r.update("indoor1", 20.0, 50.0, ts=0)
    r.update("outdoor1", 24.0, 50.0, ts=0)
    assert r.recommend(now=0)[0] == "CLOSED"
    state, reasons = r.recommend(now=16 * 60)
    assert state == "CLOSED"
    assert any("staying closed" in x for x in reasons)

def test_nan_does_not_refresh():
    r = make_recommender()
    r.update("indoor1", 24.0, 50.0, ts=0)
    r.update("outdoor1", 20.0, 50.0, ts=0)
    assert r.recommend(now=0)[0] == "OPEN"
    r.update("indoor1", float("nan"), float("nan"), ts=10 * 60)
    r.update("outdoor1", float("nan"), float("nan"), ts=10 * 60)
    state, _ = r.recommend(now=16 * 60)
    assert state == "CLOSED"

# --- module 3: suspect detection (#52) ---

def make_detector(**overrides):
    cfg = {"data_quality": {
        "suspect_indoor_c": 3.0,
        "suspect_outdoor_c": 8.0,
        "suspect_nws_c": 10.0,
        "suspect_stuck_hours": 12,
        "suspect_stuck_c": 0.2,
    }}
    cfg["data_quality"].update(overrides)
    return SuspectDetector(cfg)

def test_indoor_majority_vote_flags_outlier():
    d = make_detector()
    suspects = d.check({"indoor0": 22.0, "indoor1": 22.5, "indoor2": 27.0}, now=0)
    assert "indoor2" in suspects
    assert "indoor0" not in suspects and "indoor1" not in suspects

def test_indoor_vote_needs_three_nodes():
    d = make_detector()
    assert d.check({"indoor0": 22.0, "indoor1": 27.0}, now=0) == {}

def test_indoor_vote_tolerates_small_spread():
    d = make_detector()
    assert d.check({"indoor0": 22.0, "indoor1": 22.5, "indoor2": 23.0}, now=0) == {}

def test_outdoor_pair_disagree_flags_both_without_nws():
    d = make_detector()
    suspects = d.check({"outdoor1": 20.0, "outdoor2": 30.0}, now=0)
    assert "outdoor1" in suspects and "outdoor2" in suspects

def test_outdoor_nws_arbitration_flags_the_wrong_one():
    d = make_detector()
    suspects = d.check({"outdoor1": 20.0, "outdoor2": 35.0}, nws_temp_c=21.0, now=0)
    assert "outdoor2" in suspects and "outdoor1" not in suspects

def test_outdoor_nws_ambiguous_flags_both():
    d = make_detector()
    suspects = d.check({"outdoor1": 20.0, "outdoor2": 30.0}, nws_temp_c=21.0, now=0)
    assert "outdoor1" in suspects and "outdoor2" in suspects

def test_outdoor_pair_agreeing_is_fine():
    d = make_detector()
    assert d.check({"outdoor1": 20.0, "outdoor2": 21.0}, nws_temp_c=21.0, now=0) == {}

def test_stuck_sensor_flagged_after_window():
    d = make_detector()
    suspects = {}
    for h in range(13):
        suspects = d.check({"indoor1": 22.0}, now=h * 3600)
    assert "indoor1" in suspects

def test_stuck_sensor_not_flagged_before_window():
    d = make_detector()
    suspects = {}
    for h in range(6):
        suspects = d.check({"indoor1": 22.0}, now=h * 3600)
    assert "indoor1" not in suspects

def test_stuck_run_resets_on_change():
    d = make_detector()
    for h in range(11):
        d.check({"indoor1": 22.0}, now=h * 3600)
    d.check({"indoor1": 23.0}, now=11 * 3600)
    suspects = d.check({"indoor1": 23.0}, now=12 * 3600)
    assert "indoor1" not in suspects

def test_node_averages_returns_fresh_temps():
    r = make_recommender()
    r.update("indoor1", 24.0, 50.0, ts=0)
    r.update("outdoor1", 20.0, 50.0, ts=0)
    assert r.node_averages(now=0) == {"indoor1": 24.0, "outdoor1": 20.0}
    assert r.node_averages(now=16 * 60) == {}

def test_suspect_readings_stay_in_average():
    # The detector only flags — it never removes a reading. The zone
    # average still includes the outlier node's value.
    r = make_recommender()
    r.update("indoor0", 22.0, 50.0, ts=0)
    r.update("indoor1", 22.5, 50.0, ts=0)
    r.update("indoor2", 27.0, 50.0, ts=0)
    avg = r._zone_average(r.indoor, now=0)
    assert avg is not None and abs(avg[0] - 23.83) < 0.01


# --- calibration offset (#52) ---

def test_apply_calibration_applies_offset():
    assert apply_calibration({"indoor0": -3.0}, "indoor0", 26.0) == pytest.approx(23.0)

def test_apply_calibration_no_offset_for_unlisted_node():
    assert apply_calibration({"indoor0": -3.0}, "indoor1", 22.5) == pytest.approx(22.5)

def test_apply_calibration_empty_config():
    assert apply_calibration({}, "indoor0", 26.0) == pytest.approx(26.0)
    assert apply_calibration(None, "indoor0", 26.0) == pytest.approx(26.0)

def test_apply_calibration_none_passes_through():
    assert apply_calibration({"indoor0": -3.0}, "indoor0", None) is None

def test_apply_calibration_nan_passes_through():
    assert math.isnan(apply_calibration({"indoor0": -3.0}, "indoor0", float("nan")))


def test_apply_calibration_by_mac():
    # D8: calibration follows the device (MAC), not the node name.
    assert apply_calibration({"04:B2:47:97:E4:34": -4.6}, "04:B2:47:97:E4:34", 26.0) == pytest.approx(21.4)


def test_apply_calibration_falls_back_to_node_id():
    # Transition: the MAC is not in the config, but the old node_id key is.
    assert apply_calibration({"indoor0": -3.0}, "04:B2:47:97:E4:34", 26.0, node_id="indoor0") == pytest.approx(23.0)


def test_apply_calibration_mac_takes_priority_over_node_id():
    # Both keys present: the device (MAC) wins.
    cfg = {"04:B2:47:97:E4:34": -4.6, "indoor0": -3.0}
    assert apply_calibration(cfg, "04:B2:47:97:E4:34", 26.0, node_id="indoor0") == pytest.approx(21.4)

