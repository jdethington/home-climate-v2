"""Read-only La Crosse View cloud data (issue #68).

La Crosse offers no public API and no local connection like the
ecobees' HomeKit, so the Pi reads Jacob's own La Crosse View account
through the unofficial ``lacrosse-view`` library. That makes this
the one Home Climate input that depends on a vendor cloud: if the
cloud, the account, or the library breaks, the reader returns None
and everything else keeps running on the ESP32 and ecobee data.

The parser is deliberately pure, like ecobee.py: it turns the
library's sensor objects into plain values, and the network reader
at the bottom imports ``lacrosse_view`` only when called. This file
therefore stays testable on Windows and in Continuous Integration
(CI) without the library. The optional Pi dependency is pinned in
requirements-lacrosse.txt.

Only the Home and Dairy cloud locations are read; both are at
Jacob's house now. A third location on the account is never even
requested. Known sensors are matched by cloud location plus the
name Jacob gave them in the app, so renaming a sensor in the app
means updating SENSORS below. The library also exposes a stable
cloud device ID for each sensor, which the parser carries through
for the database; it is private, so it never appears in this repo,
in a log line, or in the one-shot check at the bottom.

Credentials come only from the LACROSSE_VIEW_EMAIL and
LACROSSE_VIEW_PASSWORD environment variables, set on the Pi outside
the repo. They are never logged or returned.
"""

import asyncio
import contextlib
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone

EMAIL_VARIABLE = "LACROSSE_VIEW_EMAIL"
PASSWORD_VARIABLE = "LACROSSE_VIEW_PASSWORD"
TIMEZONE = "America/Phoenix"
WINDOW_MINUTES = 15
READ_TIMEOUT_SECONDS = 20.0

# Cloud field -> (reading attribute, required unit, low, high).
# Units are the ones Jacob's Pi test proved on 2026-12-16. A field
# reporting any other unit is dropped rather than guessed at: the
# cloud has changed units by region before, and a Fahrenheit value
# stored as Celsius would poison the history. La Crosse's derived
# FeelsLike, WindChill, and HeatIndex fields are not listed, so they
# are ignored; we calculate anything we need ourselves.
FIELDS = {
    "Temperature": ("temp_c", "degrees_celsius", -40.0, 60.0),
    "Humidity": ("humidity", "relative_humidity", 0.0, 100.0),
    "BarometricPressure": ("pressure_mbar", "millibars", 800.0, 1100.0),
    "WindSpeed": ("wind_speed_kmh", "kilometers_per_hour", 0.0, 200.0),
    "WindHeading": ("wind_heading_deg", "degrees", 0.0, 360.0),
}


@dataclass(frozen=True)
class SensorDefinition:
    """One known sensor: where the cloud knows it, and where it is."""

    key: str
    cloud_location: str
    app_name: str
    display_name: str
    location_type: str
    zone: str | None
    fields: tuple[str, ...]


# Placements are Jacob's, 2026-12-16. Each sensor gets its own
# dashboard location later, so the display names differ from the
# ESP32 and ecobee cards already in the same rooms. The rain sensor
# is Other because it has no temperature. These are first-sight
# defaults only; a later dashboard change must stand.
SENSORS = (
    SensorDefinition(
        "jacob-desk", "Dairy", "Office", "Jacob Desk",
        "indoor", "zone1", ("Temperature", "Humidity")),
    SensorDefinition(
        "back-porch-weather", "Dairy", "Barn", "Back Porch Weather",
        "outdoor", None, ("Temperature", "Humidity")),
    SensorDefinition(
        "kitchen-weather", "Home", "Home Inside", "Kitchen Weather",
        "indoor", "zone1",
        ("Temperature", "Humidity", "BarometricPressure")),
    SensorDefinition(
        "backyard-fence", "Home", "Outside Weather", "Backyard Fence",
        "outdoor", None,
        ("Temperature", "Humidity", "WindSpeed", "WindHeading")),
    SensorDefinition(
        "backyard-rain", "Home", "Home Rain", "Backyard Rain",
        "other", None, ("Rain",)),
)

CLOUD_LOCATIONS = tuple(dict.fromkeys(s.cloud_location for s in SENSORS))


@dataclass(frozen=True)
class LaCrosseReading:
    updated_at: datetime
    temp_c: float | None = None
    humidity: float | None = None
    pressure_mbar: float | None = None
    wind_speed_kmh: float | None = None
    wind_heading_deg: float | None = None
    # The rain sensor was offline when this was built, so its unit
    # is unproved. Keep the raw value and the unit the cloud reports
    # instead of converting a guess into the history.
    rain_value: float | None = None
    rain_unit: str | None = None


@dataclass(frozen=True)
class LaCrosseSensor:
    definition: SensorDefinition
    cloud_device_id: str
    model: str | None
    readings: tuple[LaCrosseReading, ...]


def _number(value, low=None, high=None):
    # The cloud sends numbers, but other clients have seen numeric
    # strings, so accept both. Booleans are not readings.
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    if low is not None and not low <= value <= high:
        return None
    return value


def _timestamp(value):
    """Unix seconds as an aware UTC datetime, or None."""
    seconds = _number(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _field_values(data, field):
    """(unit, values) for one cloud field, however malformed."""
    field_data = data.get(field) if isinstance(data, dict) else None
    if not isinstance(field_data, dict):
        return None, []
    values = field_data.get("values")
    return field_data.get("unit"), values if isinstance(values, list) else []


def _readings(definition, data):
    """Group one sensor's field values into readings by timestamp.

    The cloud sends each field as its own list of {"s": value,
    "u": unix seconds}, with matching timestamps across fields.
    A bad unit, value, or timestamp drops only that one value, so
    one broken field never loses the good readings beside it. If a
    field repeats a timestamp, the last value wins.
    """
    by_time = {}
    for field in definition.fields:
        unit, values = _field_values(data, field)
        if field == "Rain":
            if not isinstance(unit, str) or not unit.strip():
                continue
            for item in values:
                if not isinstance(item, dict):
                    continue
                when = _timestamp(item.get("u"))
                value = _number(item.get("s"), 0.0, 100000.0)
                if when is not None and value is not None:
                    by_time.setdefault(when, {}).update(
                        rain_value=value, rain_unit=unit.strip())
            continue
        attribute, required_unit, low, high = FIELDS[field]
        if unit != required_unit:
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            when = _timestamp(item.get("u"))
            value = _number(item.get("s"), low, high)
            if when is None or value is None:
                continue
            if attribute == "wind_heading_deg":
                value %= 360.0
            by_time.setdefault(when, {})[attribute] = value
    return tuple(
        LaCrosseReading(updated_at=when, **by_time[when])
        for when in sorted(by_time)
    )


def parse_lacrosse(sensors_by_location):
    """Known sensors from {cloud location name: library sensors}.

    Sensors come back in SENSORS order, whatever order the cloud
    used. Unknown locations and sensors are ignored, and so is a
    known name with no stable cloud device ID, because the database
    would have nothing safe to key its history on. A known sensor
    with no values in the window is still returned, with no
    readings: the stale desk display and the offline rain sensor
    should get their cards and simply show stale.
    """
    parsed = []
    for definition in SENSORS:
        sensors = sensors_by_location.get(definition.cloud_location) or []
        for sensor in sensors:
            name = getattr(sensor, "name", None)
            if (not isinstance(name, str)
                    or name.strip() != definition.app_name):
                continue
            device_id = getattr(sensor, "device_id", None)
            if not isinstance(device_id, str) or not device_id.strip():
                break
            model = getattr(sensor, "model", None)
            parsed.append(LaCrosseSensor(
                definition=definition,
                cloud_device_id=device_id.strip(),
                model=model.strip() if isinstance(model, str) and model.strip()
                else None,
                readings=_readings(definition, getattr(sensor, "data", None)),
            ))
            break
    return tuple(parsed)


def _client():
    from lacrosse_view import LaCrosse

    return LaCrosse()


async def _read(email, password, start, end, timeout, client_factory):
    # The library can debug-log request URLs and whole responses,
    # which would put the account token and private device IDs in
    # the journal. This module reports failures itself, by type.
    logging.getLogger("lacrosse_view").setLevel(logging.CRITICAL)
    client = client_factory()
    logged_in = False
    try:
        await asyncio.wait_for(client.login(email, password), timeout)
        logged_in = True
        locations = await asyncio.wait_for(client.get_locations(), timeout)
        sensors_by_location = {}
        for location in locations:
            name = getattr(location, "name", None)
            if name not in CLOUD_LOCATIONS or name in sensors_by_location:
                continue
            try:
                sensors_by_location[name] = await asyncio.wait_for(
                    client.get_sensors(
                        location, tz=TIMEZONE,
                        start=str(start), end=str(end)),
                    timeout)
            except Exception as error:
                # One location failing loses only itself.
                print(f"lacrosse: {name} unavailable "
                      f"({type(error).__name__})", flush=True)
        if not sensors_by_location:
            return None
        return parse_lacrosse(sensors_by_location)
    finally:
        if logged_in:
            # Best effort: a failed logout must not lose the readings
            # or crash the poller. With no session of our own, the
            # library opens and closes one for each request.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.logout(), 5.0)


def read_lacrosse(now=None, minutes=WINDOW_MINUTES,
                  timeout=READ_TIMEOUT_SECONDS, client_factory=None,
                  environ=None):
    """Known sensors from the last ``minutes``, or None if unavailable.

    The future poller runs every five minutes and asks for fifteen,
    so one missed poll still leaves every timestamp to store once.
    The library sets no timeouts of its own, so every call is
    bounded here. Missing credentials, a missing optional library,
    a login failure, or a network failure all mean unavailable,
    never a crash. ``client_factory`` and ``environ`` are injectable
    only so tests can supply fakes without the library installed.
    This is read-only: login, two location reads, logout.
    """
    environ = os.environ if environ is None else environ
    email = environ.get(EMAIL_VARIABLE)
    password = environ.get(PASSWORD_VARIABLE)
    if not email or not password:
        return None
    end = int((now or datetime.now(timezone.utc)).timestamp())
    try:
        return asyncio.run(_read(
            email, password, end - minutes * 60, end, timeout,
            client_factory or _client))
    except Exception as error:
        # Type only: useful in the journal without printing the
        # account, the token, or a library traceback.
        print(f"lacrosse: unavailable ({type(error).__name__})", flush=True)
        return None


def _format_sensor(sensor):
    if not sensor.readings:
        return f"{sensor.definition.display_name}: no readings in window"
    latest = sensor.readings[-1]
    values = [
        f"{name}={value}"
        for name, value in (
            ("temp_c", latest.temp_c),
            ("humidity", latest.humidity),
            ("pressure_mbar", latest.pressure_mbar),
            ("wind_speed_kmh", latest.wind_speed_kmh),
            ("wind_heading_deg", latest.wind_heading_deg),
            ("rain", None if latest.rain_value is None
             else f"{latest.rain_value} {latest.rain_unit}"),
        )
        if value is not None
    ]
    return (f"{sensor.definition.display_name}: "
            f"{len(sensor.readings)} readings, latest "
            f"{latest.updated_at.isoformat()} " + " ".join(values))


if __name__ == "__main__":
    result = read_lacrosse()
    if result is None:
        print("lacrosse: unavailable", flush=True)
    else:
        for sensor in result:
            print(_format_sensor(sensor), flush=True)
            