from datetime import datetime, timezone

from ecobee import RemoteSensor, parse_ecobee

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

