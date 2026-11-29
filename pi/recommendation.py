"""Recommendation logic (issue #10): dew-point gate + hysteresis.

All thresholds live in config.yaml,
not here — tuning must never require a reflash.

Averages: v1 kept a 5-minute rolling average over 30-second readings
(10 samples). v2 nodes send every 5 minutes, so a literal 5-minute
window would hold a single reading. Instead the average covers the
last N readings (config: average_readings, default 3 = 15 minutes).

Readings older than max_age_minutes (config: data_quality, default 15)
drop out of the average, so a node that stops reporting stops feeding
the verdict. A zone with no fresh readings fails CLOSED instead of
holding the last verdict.

Also hosts ReadingFilter (issue #52a): Pi-side sanity checks that keep
garbage readings out of the database and the average.

"""

import math
import time
from collections import deque

# Magnus formula for dew point (Celsius)
MAGNUS_A = 17.271
MAGNUS_B = 237.7

def dew_point(temp_c, humidity):
    """Dew point in Celsius from temperature (C) and relative humidity (%)."""
    if temp_c is None or humidity is None or humidity <= 0:
        return None
    alpha = (MAGNUS_A * temp_c) / (MAGNUS_B + temp_c) + math.log(humidity / 100.0)
    return (MAGNUS_B * alpha) / (MAGNUS_A - alpha)

# Physical limits for a DHT reading (issue #52a). The DHT22 spans
# -40..80C / 0..100% RH; the DHT11 is narrower (0..50C / 20..90%).
# Anything outside -40..85C is not a real temperature in this house.
TEMP_MIN_C = -40.0
TEMP_MAX_C = 85.0


class ReadingFilter:
    """Pi-side sanity filter for incoming readings (issue #52a).

    Rejects (does not store, does not feed the recommender):
    - the first reading after a (re)boot. The node's boot_count lives in
      RTC memory, which clears on power-on, so a reboot shows up as the
      counter dropping (or a node never seen before). The first DHT read
      after power-on is often garbage (e.g. 0.2C / 0% on the gateway's
      first boot). A boot_count of 0 means "no boot info" — the always-on
      gateway reports 0 — and skips this check (its first-boot garbage
      is caught by the jump check instead).
    - physically impossible values (temp outside -40..85C, humidity
      outside 0..100%). Humidity of exactly 0% is rejected too — the
      dew-point math treats it as missing anyway.
    - implausible jumps vs the node's last accepted reading. A single
      spike is discarded; two consecutive readings that agree with each
      other are accepted as a real step change (e.g. a node moved to a
      new spot), so a genuine move is delayed one cycle, never rejected
      forever.
    NaN/None readings pass through untouched — they are the "sensor
    dead" signal, stored as NULL and skipped by the average.
    Returns (accepted, reason); reason is "" when accepted.

    """

    def __init__(self, config=None):
        cfg = (config or {}).get("data_quality", {})
        self.max_jump_c = cfg.get("max_jump_c", 10.0)
        self._last = {}     # node_id -> (temp_c, humidity) last accepted
        self._pending = {}  # node_id -> (temp_c, humidity) rejected-for-jump
        self._boot = {}     # node_id -> last boot_count

    def check(self, node_id, temp_c, humidity, boot_count=None):
        # Whether this is the first reading after a (re)boot. The counter
        # drops on power-on (RTC memory clears) or is new to us.
        is_boot = False
        if boot_count is not None and boot_count != 0:
            last_boot = self._boot.get(node_id)
            is_boot = last_boot is None or boot_count <= last_boot
        # NaN/None is the dead-sensor signal, not garbage — pass it on.
        # It still counts as a reading, so record the boot count.
        if temp_c is None or humidity is None:
            if boot_count is not None and boot_count != 0:
                self._boot[node_id] = boot_count
            return True, ""
        if math.isnan(temp_c) or math.isnan(humidity):
            if boot_count is not None and boot_count != 0:
                self._boot[node_id] = boot_count
            return True, ""
        # The first numeric reading after a (re)boot is often garbage.
        # Record the new counter so the next wake isn't flagged too.
        if is_boot:
            self._boot[node_id] = boot_count
            return False, "first reading after boot"
        # Physically impossible values. A rejection here does NOT advance
        # the boot record — otherwise a repeat of the same reading (same
        # boot_count) would look like another boot.
        if not (TEMP_MIN_C <= temp_c <= TEMP_MAX_C):
            return False, f"temp {temp_c:.1f}C outside {TEMP_MIN_C:.0f}..{TEMP_MAX_C:.0f}C"
        if not (0 < humidity <= 100):
            return False, f"humidity {humidity:.1f}% outside 0..100%"
        # Implausible jump vs the last accepted reading.
        last = self._last.get(node_id)
        if last is not None and abs(temp_c - last[0]) > self.max_jump_c:
            pending = self._pending.get(node_id)
            if pending is not None and abs(temp_c - pending[0]) <= self.max_jump_c:
                # Two in a row agree — a real step change, not a spike.
                self._pending.pop(node_id, None)
                self._last[node_id] = (temp_c, humidity)
                if boot_count is not None and boot_count != 0:
                    self._boot[node_id] = boot_count
                return True, ""
            self._pending[node_id] = (temp_c, humidity)
            return False, (f"temp jump {last[0]:.1f}C -> {temp_c:.1f}C "
                        f"(>{self.max_jump_c:.1f}C in one cycle)")
        self._pending.pop(node_id, None)
        self._last[node_id] = (temp_c, humidity)
        if boot_count is not None and boot_count != 0:
            self._boot[node_id] = boot_count
        return True, ""

class NodeAverage:
    """Rolling average for one node, over the last N readings.

    Readings older than max_age_seconds drop out, so a node that
    stops reporting stops feeding the average.
    """

    def __init__(self, window, max_age_seconds=900):
        self.readings = deque(maxlen=window)
        self.max_age_seconds = max_age_seconds

    def add(self, temp_c, humidity, ts=None):
        # Skip dead-sensor readings (NaN) so one bad reading doesn't ruin the average
        # the node is still alive, just blind
        if temp_c is None or humidity is None:
            return
        if math.isnan(temp_c) or math.isnan(humidity):
            return
        if ts is None:
            ts = time.monotonic()
        self.readings.append((ts, temp_c, humidity))

    def average(self, now=None):
        if now is None:
            now = time.monotonic()
        cutoff = now - self.max_age_seconds
        while self.readings and self.readings[0][0] < cutoff:
            self.readings.popleft()
        if not self.readings:
            return None
        n = len(self.readings)
        temp = sum(r[1] for r in self.readings) / n
        hum = sum(r[2] for r in self.readings) / n
        return temp, hum, dew_point(temp, hum)
    
class Recommender:
    """OPEN/CLOSED verdict from indoor vs outdoor averages.

    State latches: OPEN locks in at >= open_margin cooler and holds
    until the margin drops below hold_margin. The dew-point gate is
    evaluated every cycle: outdoor dew point must stay at least
    dewpoint_margin below indoor dew point, or the verdict closes.
    """

    def __init__(self, config=None):
        cfg = (config or {}).get("recommendation", {})
        self.open_margin = cfg.get("open_margin_c", 2.0)
        self.hold_margin = cfg.get("hold_margin_c", 1.0)
        self.dewpoint_margin = cfg.get("dewpoint_margin_c", 1.0)
        self.window = cfg.get("average_readings", 3)
        dq = (config or {}).get("data_quality", {})
        self.max_age_seconds = dq.get("max_age_minutes", 15) * 60
        self.indoor = {}
        self.outdoor = {}
        self.state = "CLOSED"  # initial state

    def _group(self, node_id):
        # Node IDs carry their zone: indoor1, outdoor1, etc.
        if node_id.startswith("indoor"):
            return self.indoor
        elif node_id.startswith("outdoor"):
            return self.outdoor
        else:
            return None

    def update(self, node_id, temp_c, humidity, ts=None):
        group = self._group(node_id)
        if group is None:
            return
        avg = group.get(node_id)
        if avg is None:
            avg = NodeAverage(self.window, self.max_age_seconds)
            group[node_id] = avg
        avg.add(temp_c, humidity, ts=ts)

    def _zone_average(self, group, hidden=frozenset(), now=None):
        """Average over all nodes in a zone (indoor or outdoor),
        skipping nodes the user removed."""
        temps, hums = [], []
        for node_id, avg in group.items():
            if node_id in hidden:
                continue
            a = avg.average(now=now)
            if a is None:
                continue
            temps.append(a[0])
            hums.append(a[1])
        if not temps:
            return None
        temps = sum(temps) / len(temps)
        hums = sum(hums) / len(hums)
        return temps, hums, dew_point(temps, hums)

    def recommend(self, hidden=frozenset(), now=None):
        """Return (state, reasons): the verdict and why, in plain words."""
        indoor = self._zone_average(self.indoor, hidden, now=now)
        outdoor = self._zone_average(self.outdoor, hidden, now=now)
        if indoor is None:
            was_open = self.state == "OPEN"
            self.state = "CLOSED"
            if was_open:
                return "CLOSED", ["closing: no fresh indoor readings"]
            return "CLOSED", ["no fresh indoor readings — staying closed"]
        if outdoor is None:
            was_open = self.state == "OPEN"
            self.state = "CLOSED"
            if was_open:
                return "CLOSED", ["closing: no fresh outdoor readings"]
            return "CLOSED", ["no fresh outdoor readings — staying closed"]
        indoor_temp, indoor_hum, indoor_dp = indoor
        outdoor_temp, outdoor_hum, outdoor_dp = outdoor
        margin = indoor_temp - outdoor_temp
        reasons = []
        if margin >= 0:
            reasons.append(
                f"outdoor {outdoor_temp:.1f}C is {margin:.1f}C cooler "
                f"than indoor {indoor_temp:.1f}C"
            )
        else:
            reasons.append(
                f"outdoor {outdoor_temp:.1f}C is {-margin:.1f}C warmer "
                f"than indoor {indoor_temp:.1f}C"
            )
        # A missing dew point fails the gate closed — never open on
        # conditions you cannot verify.
        dp_ok = (indoor_dp is not None and outdoor_dp is not None
                and outdoor_dp <= indoor_dp - self.dewpoint_margin)
        if indoor_dp is None or outdoor_dp is None:
            reasons.append("dew point unavailable (missing humidity)")
        elif dp_ok:
            reasons.append(
                f"outdoor dew point {outdoor_dp:.1f}C is below "
                f"indoor {indoor_dp:.1f}C"
            )
        else:
            reasons.append(
                f"outdoor dew point {outdoor_dp:.1f}C is above "
                f"indoor {indoor_dp:.1f}C "
                f"(needs <= {indoor_dp - self.dewpoint_margin:.1f}C)"
            )
        if self.state == "OPEN":
            if margin < self.hold_margin or not dp_ok:
                self.state = "CLOSED"
                if margin < self.hold_margin:
                    reasons.append(
                        f"closing: margin {margin:.1f}C below "
                        f"hold {self.hold_margin:.1f}C"
                    )
                else:
                    reasons.append("closing: dew point gate failed")
            else:
                reasons.append(
                    f"staying open: margin {margin:.1f}C above "
                    f"hold {self.hold_margin:.1f}C"
                )
        else:  # CLOSED
            if margin >= self.open_margin and dp_ok:
                self.state = "OPEN"
                reasons.append(
                    f"opening: margin {margin:.1f}C meets "
                    f"open {self.open_margin:.1f}C"
                )
            elif margin < self.open_margin:
                reasons.append(
                    f"staying closed: margin {margin:.1f}C below "
                    f"open {self.open_margin:.1f}C"
                )
        return self.state, reasons
