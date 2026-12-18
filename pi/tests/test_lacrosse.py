import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from lacrosse import _format_sensor, parse_lacrosse, read_lacrosse

BASE = 1766000000
NOW = datetime.fromtimestamp(BASE + 900, timezone.utc)
ENVIRON = {"LACROSSE_VIEW_EMAIL": "fake@example.com",
           "LACROSSE_VIEW_PASSWORD": "fake-password"}


def _field(unit, values):
    return {"unit": unit,
            "values": [{"s": value, "u": when} for when, value in values]}


def _sensor(name, data=None, model="Weather Station Display",
            device_id="fake-device"):
    return SimpleNamespace(
        name=name, model=model, device_id=device_id,
        sensor_field_names=list(data or {}), data=data)


def _fence():
    return _sensor("Outside Weather", {
        "Temperature": _field("degrees_celsius",
                              [(BASE + 60, 19.7), (BASE, 19.5)]),
        "Humidity": _field("relative_humidity",
                           [(BASE, 29.0), (BASE + 60, 28.0)]),
        "WindSpeed": _field("kilometers_per_hour", [(BASE + 60, 8.3)]),
        "WindHeading": _field("degrees", [(BASE + 60, 270.0)]),
        "FeelsLike": _field("degrees_fahrenheit", [(BASE + 60, 67.46)]),
        "WindChill": _field("degrees_fahrenheit", [(BASE + 60, 67.46)]),
        "HeatIndex": _field("degrees_fahrenheit", [(BASE + 60, 67.46)]),
    }, model="LTV-WSDTH04", device_id="fake-fence")


def test_known_sensors_in_order_with_placements():
    parsed = parse_lacrosse({
        "Home": [
            _sensor("Home Rain", {"Rain": _field("inches", [])},
                    model="Rain 2.0 Sensor", device_id="fake-rain"),
            _fence(),
            _sensor("Home Inside", {
                "Temperature": _field("degrees_celsius", [(BASE, 18.2)]),
                "Humidity": _field("relative_humidity", [(BASE, 33.0)]),
                "BarometricPressure": _field("millibars", [(BASE, 979.0)]),
            }, device_id="fake-kitchen"),
        ],
        "Dairy": [
            _sensor("Barn", {
                "Temperature": _field("degrees_celsius", [(BASE, 16.7)]),
                "Humidity": _field("relative_humidity", [(BASE, 42.0)]),
            }, model="Temperature and Humidity Sensor",
                device_id="fake-porch"),
            _sensor("Office", {}, device_id="fake-desk"),
        ],
    })
    assert [s.definition.key for s in parsed] == [
        "jacob-desk", "back-porch-weather", "kitchen-weather",
        "backyard-fence", "backyard-rain"]
    assert [(s.definition.display_name, s.definition.location_type,
             s.definition.zone) for s in parsed] == [
        ("Jacob Desk", "indoor", "zone1"),
        ("Back Porch Weather", "outdoor", None),
        ("Kitchen Weather", "indoor", "zone1"),
        ("Backyard Fence", "outdoor", None),
        ("Backyard Rain", "other", None)]
    assert parsed[2].readings[0].pressure_mbar == 979.0
    # The stale display and offline rain sensor still get their
    # sensors, just with no readings.
    assert parsed[0].readings == ()
    assert parsed[4].readings == ()


def test_unknown_locations_sensors_and_missing_ids_are_ignored():
    parsed = parse_lacrosse({
        "Taylor": [_sensor("Outside Weather", {}, device_id="fake-other")],
        "Home": [
            _sensor("Something New", {}, device_id="fake-new"),
            _sensor("Home Rain", {}, device_id=""),
            _fence(),
        ],
    })
    assert [s.definition.key for s in parsed] == ["backyard-fence"]


def test_fields_group_by_timestamp_sorted_without_derived_fields():
    fence = parse_lacrosse({"Home": [_fence()]})[0]
    assert fence.model == "LTV-WSDTH04"
    assert [r.updated_at for r in fence.readings] == [
        datetime.fromtimestamp(BASE, timezone.utc),
        datetime.fromtimestamp(BASE + 60, timezone.utc)]
    assert fence.readings[0].temp_c == 19.5
    assert fence.readings[0].wind_speed_kmh is None
    latest = fence.readings[1]
    assert (latest.temp_c, latest.humidity, latest.wind_speed_kmh,
            latest.wind_heading_deg) == (19.7, 28.0, 8.3, 270.0)
    assert latest.pressure_mbar is None


def test_duplicate_timestamp_last_wins_and_heading_wraps():
    sensor = _fence()
    sensor.data["Temperature"]["values"].append({"s": 20.0, "u": BASE + 60})
    sensor.data["WindHeading"]["values"] = [{"s": 360.0, "u": BASE + 60}]
    fence = parse_lacrosse({"Home": [sensor]})[0]
    assert len(fence.readings) == 2
    assert fence.readings[1].temp_c == 20.0
    assert fence.readings[1].wind_heading_deg == 0.0


def test_bad_units_and_values_do_not_lose_good_readings():
    sensor = _sensor("Home Inside", {
        # Fahrenheit must never be stored as Celsius.
        "Temperature": _field("degrees_fahrenheit", [(BASE, 64.8)]),
        "Humidity": {"unit": "relative_humidity", "values": [
            {"s": "33.0", "u": BASE},
            {"s": 140.0, "u": BASE + 60},
            {"s": True, "u": BASE + 120},
            {"s": 30.0, "u": "not-a-time"},
            "not-a-value",
        ]},
        "BarometricPressure": _field("millibars", [(BASE, 979.0)]),
    }, device_id="fake-kitchen")
    kitchen = parse_lacrosse({"Home": [sensor]})[0]
    assert len(kitchen.readings) == 1
    assert kitchen.readings[0].temp_c is None
    assert kitchen.readings[0].humidity == 33.0
    assert kitchen.readings[0].pressure_mbar == 979.0


def test_rain_keeps_raw_value_and_reported_unit():
    rain = parse_lacrosse({"Home": [_sensor(
        "Home Rain", {"Rain": _field("millimeters", [(BASE, 2.54)])},
        model="Rain 2.0 Sensor", device_id="fake-rain")]})[0]
    assert rain.readings[0].rain_value == 2.54
    assert rain.readings[0].rain_unit == "millimeters"
    assert rain.readings[0].temp_c is None


def test_rain_without_a_unit_is_dropped():
    rain = parse_lacrosse({"Home": [_sensor(
        "Home Rain", {"Rain": {"values": [{"s": 1.0, "u": BASE}]}},
        device_id="fake-rain")]})[0]
    assert rain.readings == ()


class _Client:
    def __init__(self, sensors=None, login_error=None, location_errors=(),
                 logout_error=None, hang=False):
        self.sensors = sensors or {}
        self.login_error = login_error
        self.location_errors = location_errors
        self.logout_error = logout_error
        self.hang = hang
        self.requested = []
        self.window = None
        self.logged_out = False

    async def login(self, email, password):
        if self.login_error:
            raise self.login_error

    async def get_locations(self):
        return [SimpleNamespace(name=name)
                for name in ("Dairy", "Home", "Taylor")]

    async def get_sensors(self, location, tz, start, end):
        self.requested.append(location.name)
        self.window = (tz, start, end)
        if self.hang:
            await asyncio.sleep(60)
        if location.name in self.location_errors:
            raise OSError("cloud down")
        return self.sensors.get(location.name, [])

    async def logout(self):
        self.logged_out = True
        if self.logout_error:
            raise self.logout_error


def _read(client, **kwargs):
    return read_lacrosse(now=NOW, client_factory=lambda: client,
                         environ=ENVIRON, **kwargs)


def test_reader_missing_credentials_is_unavailable():
    assert read_lacrosse(environ={}) is None
    assert read_lacrosse(
        environ={"LACROSSE_VIEW_EMAIL": "fake@example.com"}) is None


def test_reader_missing_library_is_unavailable(capsys):
    def factory():
        raise ModuleNotFoundError("lacrosse_view")

    assert read_lacrosse(client_factory=factory, environ=ENVIRON) is None
    assert "ModuleNotFoundError" in capsys.readouterr().out


def test_reader_login_failure_is_unavailable_without_logout():
    client = _Client(login_error=ValueError("bad login"))
    assert _read(client) is None
    assert not client.logged_out


def test_reader_requests_only_home_and_dairy_for_fifteen_minutes():
    client = _Client(sensors={"Home": [_fence()], "Dairy": []})
    parsed = _read(client)
    assert [s.definition.key for s in parsed] == ["backyard-fence"]
    assert client.requested == ["Dairy", "Home"]
    assert client.window == ("America/Phoenix", str(BASE), str(BASE + 900))
    assert client.logged_out


def test_reader_one_location_and_logout_failures_keep_the_other():
    client = _Client(sensors={"Home": [_fence()]},
                     location_errors=("Dairy",),
                     logout_error=OSError("logout down"))
    parsed = _read(client)
    assert [s.definition.key for s in parsed] == ["backyard-fence"]
    assert client.logged_out


def test_reader_all_locations_failing_is_unavailable():
    client = _Client(location_errors=("Dairy", "Home"))
    assert _read(client) is None
    assert client.logged_out


def test_reader_timeout_is_bounded():
    client = _Client(hang=True)
    assert _read(client, timeout=0.01) is None
    assert client.logged_out


def test_one_shot_format_never_shows_the_device_id():
    fence = parse_lacrosse({"Home": [_fence()]})[0]
    line = _format_sensor(fence)
    assert line.startswith("Backyard Fence: 2 readings, latest ")
    assert "wind_speed_kmh=8.3" in line
    assert "fake-fence" not in line
    stale = parse_lacrosse(
        {"Dairy": [_sensor("Office", {}, device_id="fake-desk")]})[0]
    assert _format_sensor(stale) == "Jacob Desk: no readings in window"

