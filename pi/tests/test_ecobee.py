import asyncio
import contextlib
from datetime import datetime, timezone

from ecobee import RemoteSensor, _format_reading, parse_ecobee, read_ecobees

NOW = datetime(2026, 12, 15, 20, 53, tzinfo=timezone.utc)
BASE = "-0000-1000-8000-0026BB765291"


def _uuid(short):
    return short.rjust(8, "0") + BASE


def _service(short, iid, values):
    return {
        "type": _uuid(short),
        "iid": iid,
        "characteristics": [
            {"type": _uuid(kind), "iid": iid + index + 1, "value": value}
            for index, (kind, value) in enumerate(values.items())
        ],
    }


def _thermostat(aid=1, mode=1, running=0, target=16.7):
    return {
        "aid": aid,
        "services": [
            _service("3E", 1, {"23": "Hall"}),
            _service("4A", 16, {
                "0F": running,
                "33": mode,
                "11": 23.3,
                "35": target,
                "36": 1,
                "0D": 26.1,
                "12": 20.0,
                "10": 39.0,
            }),
        ],
    }


def _remote(aid, name, temp_c, clean_name=True):
    services = []
    if clean_name:
        services.append(_service("3E", 1, {"23": name}))
    services.append(_service("8A", 208, {
        "11": temp_c,
        "23": f"{name} Temperature",
    }))
    return {"aid": aid, "services": services}


def test_parse_hall_and_remote_without_mixing_setpoints():
    reading = parse_ecobee(
        "Hall",
        [_remote(4295133082, "My Room", 23.3), _thermostat()],
        NOW,
    )
    assert reading.name == "Hall"
    assert reading.mode == "heat"
    assert reading.running == "idle"
    assert reading.current_temp_c == 23.3
    assert reading.target_temp_c == 16.7
    assert reading.heating_threshold_c == 20.0
    assert reading.cooling_threshold_c == 26.1
    assert reading.humidity == 39.0
    assert reading.remotes == (RemoteSensor(4295133082, "My Room", 23.3),)
    assert reading.updated_at == NOW


def test_modes_and_running_states():
    expected = [
        (0, "off", 0, "idle"),
        (1, "heat", 1, "heating"),
        (2, "cool", 2, "cooling"),
        (3, "auto", 0, "idle"),
    ]
    for mode, mode_name, running, running_name in expected:
        reading = parse_ecobee(
            "Home", [_thermostat(mode=mode, running=running)], NOW
        )
        assert (reading.mode, reading.running) == (mode_name, running_name)


def test_remote_name_fallback_and_thermostat_not_a_remote():
    thermostat = _thermostat()
    thermostat["services"].append(
        _service("8A", 40, {"11": 23.3, "23": "Hall Temperature"})
    )
    reading = parse_ecobee(
        "Home",
        [
            thermostat,
            _remote(4295343932, "Kitchen", 18.7, clean_name=False),
            _remote(4295496399, "Aprtment", 21.2, clean_name=False),
        ],
        NOW,
    )
    assert [remote.name for remote in reading.remotes] == [
        "Kitchen", "Aprtment"
    ]


def test_short_uuids_and_accessory_one_wins():
    other = _thermostat(aid=9, mode=2)
    home = _thermostat(aid=1, mode=1)
    for accessory in (other, home):
        for service in accessory["services"]:
            service["type"] = service["type"][6:8]
            for characteristic in service["characteristics"]:
                characteristic["type"] = characteristic["type"][6:8]
    assert parse_ecobee("Home", [other, home], NOW).mode == "heat"


def test_unusable_data_fails_closed():
    assert parse_ecobee("Home", None, NOW) is None
    assert parse_ecobee("Home", [], NOW) is None
    assert parse_ecobee("Home", [_thermostat(mode=9)], NOW) is None
    assert parse_ecobee("Home", [_thermostat(mode=True)], NOW) is None


def test_bad_optional_values_do_not_lose_the_mode_or_good_remotes():
    thermostat = _thermostat()
    values = thermostat["services"][1]["characteristics"]
    values[0]["value"] = 9       # unknown running state
    values[2]["value"] = "warm"  # current temperature
    values[7]["value"] = 101.0   # humidity
    reading = parse_ecobee(
        "Hall",
        [
            thermostat,
            _remote(10, "Good", 20.0),
            _remote(11, "Bad", 500.0),
            {"aid": 12, "services": "broken"},
        ],
        NOW,
    )
    assert reading.mode == "heat"
    assert reading.running is None
    assert reading.current_temp_c is None
    assert reading.humidity is None
    assert [remote.name for remote in reading.remotes] == ["Good"]


class _Pairing:
    def __init__(self, accessories=None, error=None, delay=0):
        self.accessories = accessories
        self.error = error
        self.delay = delay
        self.description = object()  # already discovered

    async def list_accessories_and_characteristics(self):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.accessories


def _session(pairings=None, error=None):
    @contextlib.asynccontextmanager
    async def session(path):
        if error:
            raise error
        yield pairings or {}

    return session


def _pairing_file(tmp_path):
    path = tmp_path / "homekit.json"
    path.write_text("{}")  # fake sessions never read it
    return path


def test_reader_missing_file_is_unavailable(tmp_path):
    assert read_ecobees(tmp_path / "missing.json") == {
        "Home": None, "Hall": None
    }


def test_reader_missing_library_is_unavailable(tmp_path):
    readings = read_ecobees(
        _pairing_file(tmp_path),
        session=_session(error=ModuleNotFoundError("aiohomekit")),
    )
    assert readings == {"Home": None, "Hall": None}


def test_reader_one_failure_and_missing_alias_do_not_lose_the_other(tmp_path):
    home = _Pairing([_thermostat(), _remote(10, "Kitchen", 18.7)])
    readings = read_ecobees(
        _pairing_file(tmp_path), discovery_seconds=0,
        session=_session({"Home": home, "Hall": _Pairing(error=OSError())}),
    )
    assert readings["Home"].mode == "heat"
    assert readings["Home"].remotes[0].name == "Kitchen"
    assert readings["Hall"] is None

    readings = read_ecobees(
        _pairing_file(tmp_path), discovery_seconds=0,
        session=_session({"Home": home}),
    )
    assert readings["Home"] is not None
    assert readings["Hall"] is None


def test_reader_timeout_is_bounded_per_thermostat(tmp_path):
    readings = read_ecobees(
        _pairing_file(tmp_path), discovery_seconds=0, timeout=0.01,
        session=_session({
            "Home": _Pairing([_thermostat()], delay=1),
            "Hall": _Pairing([_thermostat()]),
        }),
    )
    assert readings["Home"] is None
    assert readings["Hall"].mode == "heat"


def test_one_shot_format_is_one_safe_line():
    reading = parse_ecobee(
        "Hall", [_thermostat(), _remote(10, "My Room", 23.3)], NOW
    )
    line = _format_reading("Hall", reading)
    assert "\n" not in line
    assert "Hall: heat idle" in line
    assert "target=16.7°C" in line
    assert "heating=20.0°C" in line
    assert "remotes=My Room 23.3°C" in line
    assert _format_reading("Home", None) == "Home: unavailable"


def test_remote_battery_only_from_battery_service():
    remote = _remote(4295343932, "Kitchen", 18.7)
    # Live dump shape: low status repeats elsewhere; percentage is
    # in Battery service 96. A decoy 68 elsewhere must not win.
    remote["services"][1]["characteristics"].append(
        {"type": _uuid("68"), "iid": 999, "value": 12})
    remote["services"].append(_service("96", 192, {"68": 100, "79": 0}))
    bad = _remote(11, "Bad Battery", 20.0)
    bad["services"].append(_service("96", 192, {"68": 101}))
    reading = parse_ecobee("Home", [_thermostat(), remote, bad], NOW)
    assert [x.battery_percent for x in reading.remotes] == [100.0, None]
