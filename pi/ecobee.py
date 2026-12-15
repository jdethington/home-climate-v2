"""Read-only ecobee data from HomeKit (issue #65).

This first part is deliberately pure: it turns the accessory list
returned by aiohomekit into plain values, but it does not import
aiohomekit, open the private pairing file, or touch the network.
That keeps the parser testable on Windows and in Continuous
Integration (CI) without installing the HomeKit, Bluetooth, and
cryptography dependencies. The network reader comes next.

Nothing here can change a thermostat. We keep the target
temperature and the heating/cooling thresholds as separate values
because Jacob's Hall thermostat reported different target and
heating-threshold temperatures; which one Settings should suggest
must be proved against the ecobee app before that wiring is built.
"""

import math
from dataclasses import dataclass
from datetime import datetime

BASE_UUID = "-0000-1000-8000-0026BB765291"

ACCESSORY_INFORMATION = "0000003E" + BASE_UUID
THERMOSTAT = "0000004A" + BASE_UUID
TEMPERATURE_SENSOR = "0000008A" + BASE_UUID

CURRENT_STATE = "0000000F" + BASE_UUID
CURRENT_HUMIDITY = "00000010" + BASE_UUID
CURRENT_TEMPERATURE = "00000011" + BASE_UUID
HEATING_THRESHOLD = "00000012" + BASE_UUID
COOLING_THRESHOLD = "0000000D" + BASE_UUID
NAME = "00000023" + BASE_UUID
TARGET_MODE = "00000033" + BASE_UUID
TARGET_TEMPERATURE = "00000035" + BASE_UUID

MODES = {0: "off", 1: "heat", 2: "cool", 3: "auto"}
RUNNING = {0: "idle", 1: "heating", 2: "cooling"}


@dataclass(frozen=True)
class RemoteSensor:
    accessory_id: int
    name: str
    temp_c: float


@dataclass(frozen=True)
class EcobeeReading:
    name: str
    mode: str
    running: str | None
    current_temp_c: float | None
    target_temp_c: float | None
    heating_threshold_c: float | None
    cooling_threshold_c: float | None
    humidity: float | None
    remotes: tuple[RemoteSensor, ...]
    updated_at: datetime


def _uuid(value):
    """Normalize a full or shortened HomeKit Universally Unique
    Identifier (UUID). aiohomekit already returns full UUIDs, but
    accepting both makes the parser independent of that detail."""
    if not isinstance(value, str):
        return ""
    value = value.upper()
    if len(value) <= 8:
        return value.rjust(8, "0") + BASE_UUID
    return value


def _services(accessory):
    if not isinstance(accessory, dict):
        return []
    services = accessory.get("services")
    return services if isinstance(services, list) else []


def _characteristics(service):
    """{characteristic UUID: value} for one service."""
    out = {}
    characteristics = service.get("characteristics")
    if not isinstance(characteristics, list):
        return out
    for characteristic in characteristics:
        if isinstance(characteristic, dict) and "value" in characteristic:
            out[_uuid(characteristic.get("type"))] = characteristic["value"]
    return out


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or not low <= value <= high:
        return None
    return value


def _temperature(value):
    return _number(value, -40.0, 85.0)


def _choice(value, choices):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return choices.get(value)


def _remote_name(accessory, sensor_values):
    # Accessory Information carries the clean room name ("My Room").
    # The temperature service may call itself "My Room Temperature",
    # so it is only the fallback.
    for service in _services(accessory):
        if _uuid(service.get("type")) == ACCESSORY_INFORMATION:
            name = _characteristics(service).get(NAME)
            if isinstance(name, str) and name.strip():
                return name.strip()
    name = sensor_values.get(NAME)
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    if name.lower().endswith(" temperature"):
        name = name[:-len(" temperature")].strip()
    return name or None


def parse_ecobee(name, accessories, updated_at):
    """Parse one paired ecobee, or return None if it is unusable.

    ``accessories`` is the list returned by aiohomekit's
    ``list_accessories_and_characteristics()``: each accessory has
    an ``aid`` and ``services``; each service has a ``type`` and
    ``characteristics``; each characteristic has a ``type`` and,
    when readable, a ``value``.

    The thermostat is found by its Thermostat service, not by
    assuming accessory 1, although accessory 1 wins if a bridge
    ever reports more than one. Every other accessory with a
    Temperature Sensor service is a remote sensor. The thermostat's
    own current temperature will be tracked separately at first,
    outside the recommendation average, because ecobee may derive
    it from the sensors selected for the current comfort profile.
    If its history proves it is an independent thermostat sensor,
    it can be promoted to an indoor node without losing history.
    """
    
    if not isinstance(accessories, list):
        return None

    thermostat = None
    for accessory in accessories:
        if not isinstance(accessory, dict):
            continue
        for service in _services(accessory):
            if _uuid(service.get("type")) != THERMOSTAT:
                continue
            candidate = (accessory.get("aid"), _characteristics(service))
            if thermostat is None or candidate[0] == 1:
                thermostat = candidate
            break
    if thermostat is None:
        return None

    thermostat_id, values = thermostat
    mode = _choice(values.get(TARGET_MODE), MODES)
    if mode is None:
        return None

    remotes = []
    for accessory in accessories:
        if not isinstance(accessory, dict):
            continue
        accessory_id = accessory.get("aid")
        if accessory_id == thermostat_id or not isinstance(accessory_id, int):
            continue
        for service in _services(accessory):
            if _uuid(service.get("type")) != TEMPERATURE_SENSOR:
                continue
            sensor_values = _characteristics(service)
            temp_c = _temperature(sensor_values.get(CURRENT_TEMPERATURE))
            remote_name = _remote_name(accessory, sensor_values)
            if temp_c is not None and remote_name:
                remotes.append(RemoteSensor(accessory_id, remote_name, temp_c))
            break

    return EcobeeReading(
        name=name,
        mode=mode,
        running=_choice(values.get(CURRENT_STATE), RUNNING),
        current_temp_c=_temperature(values.get(CURRENT_TEMPERATURE)),
        target_temp_c=_temperature(values.get(TARGET_TEMPERATURE)),
        heating_threshold_c=_temperature(values.get(HEATING_THRESHOLD)),
        cooling_threshold_c=_temperature(values.get(COOLING_THRESHOLD)),
        humidity=_number(values.get(CURRENT_HUMIDITY), 0.0, 100.0),
        remotes=tuple(remotes),
        updated_at=updated_at,
    )
