"""Read-only ecobee data from HomeKit (issue #65).

The parser is deliberately pure: it turns the accessory list
returned by aiohomekit into plain values. The network reader at
the bottom imports aiohomekit only when called, so this file stays
testable on Windows and in Continuous Integration (CI) without
installing the HomeKit, Bluetooth, and cryptography dependencies.
The optional Pi dependency is pinned in requirements-ecobee.txt.

Nothing here can change a thermostat. We keep the target
temperature and the heating/cooling thresholds as separate values
because Jacob's Hall thermostat reported different target and
heating-threshold temperatures; which one Settings should suggest
must be proved against the ecobee app before that wiring is built.
"""

import asyncio
import contextlib
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ALIASES = ("Home", "Hall")
DEFAULT_PAIRING_FILE = Path("~/.config/homeclimate/homekit.json")
DISCOVERY_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 20.0

BASE_UUID = "-0000-1000-8000-0026BB765291"

ACCESSORY_INFORMATION = "0000003E" + BASE_UUID
THERMOSTAT = "0000004A" + BASE_UUID
TEMPERATURE_SENSOR = "0000008A" + BASE_UUID
BATTERY = "00000096" + BASE_UUID

CURRENT_STATE = "0000000F" + BASE_UUID
CURRENT_HUMIDITY = "00000010" + BASE_UUID
CURRENT_TEMPERATURE = "00000011" + BASE_UUID
HEATING_THRESHOLD = "00000012" + BASE_UUID
COOLING_THRESHOLD = "0000000D" + BASE_UUID
NAME = "00000023" + BASE_UUID
TARGET_MODE = "00000033" + BASE_UUID
TARGET_TEMPERATURE = "00000035" + BASE_UUID
BATTERY_LEVEL = "00000068" + BASE_UUID

MODES = {0: "off", 1: "heat", 2: "cool", 3: "auto"}
RUNNING = {0: "idle", 1: "heating", 2: "cooling"}


@dataclass(frozen=True)
class RemoteSensor:
    accessory_id: int
    name: str
    temp_c: float
    battery_percent: float | None = None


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


def _remote_battery(accessory):
    # Low-battery status is repeated on several ecobee services.
    # The percentage belongs to the Battery service, so read only
    # there rather than accepting a same-numbered characteristic
    # from some other service.
    for service in _services(accessory):
        if _uuid(service.get("type")) == BATTERY:
            return _number(
                _characteristics(service).get(BATTERY_LEVEL), 0.0, 100.0)
    return None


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
                remotes.append(RemoteSensor(
                    accessory_id, remote_name, temp_c,
                    _remote_battery(accessory)))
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

async def _wait_for_discovery(pairings, seconds):
    """Give zeroconf a bounded chance to report current endpoints.

    aiohomekit starts with the address and port in the pairing file,
    then replaces them when discovery supplies a description. The
    ecobee port changed after a reboot, so reading immediately could
    spend the library's connection timeout on the old port. If a
    thermostat is not discovered, we still try its saved endpoint.
    """
    if not pairings or seconds <= 0:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not all(getattr(pairing, "description", None)
                  for pairing in pairings.values()):
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        await asyncio.sleep(min(0.1, remaining))


async def _read_pairings(pairings, timeout):
    """Read each alias independently; one failure loses only itself."""
    readings = {alias: None for alias in ALIASES}
    for alias in ALIASES:
        pairing = pairings.get(alias)
        if pairing is None:
            continue
        try:
            accessories = await asyncio.wait_for(
                pairing.list_accessories_and_characteristics(), timeout
            )
            readings[alias] = parse_ecobee(
                alias, accessories, datetime.now(timezone.utc)
            )
        except Exception as error:
            # Type only: useful in the journal without printing the
            # pairing file, keys, or a library traceback.
            print(f"ecobee: {alias} unavailable ({type(error).__name__})",
                  flush=True)
    return readings


@contextlib.asynccontextmanager
async def _homekit_session(path):
    """Open one aiohomekit controller session and yield its pairings.

    This follows aiohomekit 4.0.1's own command-line construction.
    The browser needs both HomeKit types even though the ecobees use
    Transmission Control Protocol (TCP): installing aiohomekit also
    installs aiocoap, which enables its User Datagram Protocol (UDP)
    transport, and Controller startup requires a browser for it.

    Controller's default characteristic cache is in memory. We fetch
    /accessories on every poll, so no cache file is needed. We also
    never save the pairing file: discovery supplies a changed
    endpoint in memory, and not rewriting private keys is safer.
    """
    from aiohomekit.controller import Controller
    from aiohomekit.zeroconf import ZeroconfServiceListener
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconf

    # Discovery can start a background accessories refresh inside
    # aiohomekit. Its failure would duplicate our compact unavailable
    # line as a traceback, so this module reports read failures itself.
    logging.getLogger("aiohomekit").setLevel(logging.CRITICAL)

    zeroconf = AsyncZeroconf()
    controller = Controller(async_zeroconf_instance=zeroconf)
    async with zeroconf:
        browser = AsyncServiceBrowser(
            zeroconf.zeroconf,
            ["_hap._tcp.local.", "_hap._udp.local."],
            listener=ZeroconfServiceListener(),
        )
        try:
            async with controller:
                controller.load_data(str(path))
                pairings = {
                    alias: controller.aliases[alias]
                    for alias in ALIASES
                    if alias in controller.aliases
                }
                try:
                    yield pairings
                finally:
                    # Controller shutdown unregisters transports but
                    # does not close pairing connections or reconnect
                    # tasks, so a repeated poller must close them here.
                    for pairing in pairings.values():
                        with contextlib.suppress(Exception):
                            await asyncio.wait_for(pairing.close(), 5.0)
        finally:
            await browser.async_cancel()


async def _read_ecobees(path, discovery_seconds, timeout, session):
    readings = {alias: None for alias in ALIASES}
    try:
        async with session(path) as pairings:
            await _wait_for_discovery(pairings, discovery_seconds)
            readings = await _read_pairings(pairings, timeout)
    except Exception as error:
        # Missing optional library, unreadable pairing file, or a
        # zeroconf startup failure means unavailable, never a crash.
        # If cleanup failed after successful reads, keep the readings.
        if not any(readings.values()):
            print(f"ecobee: unavailable ({type(error).__name__})", flush=True)
    return readings


def read_ecobees(path=DEFAULT_PAIRING_FILE,
                 discovery_seconds=DISCOVERY_SECONDS,
                 timeout=READ_TIMEOUT_SECONDS, session=None):
    """Return Home and Hall readings, with None for unavailable ones.

    The future poller owns a thread, so asyncio.run() can own a fresh
    event loop for each bounded poll. ``session`` is injectable only
    so tests can supply fake pairings without aiohomekit installed.
    This is read-only: the only thermostat request is GET /accessories
    through list_accessories_and_characteristics().
    """
    path = Path(path).expanduser()
    if not path.is_file():
        return {alias: None for alias in ALIASES}
    return asyncio.run(_read_ecobees(
        path, discovery_seconds, timeout, session or _homekit_session
    ))


def _format_reading(alias, reading):
    if reading is None:
        return f"{alias}: unavailable"
    remotes = ", ".join(
        f"{remote.name} {remote.temp_c:.1f}°C"
        + ("" if remote.battery_percent is None
           else f" battery={remote.battery_percent:.0f}%")
        for remote in reading.remotes
    ) or "none"
    return (
        f"{alias}: {reading.mode} {reading.running} "
        f"current={reading.current_temp_c}°C "
        f"target={reading.target_temp_c}°C "
        f"heating={reading.heating_threshold_c}°C "
        f"cooling={reading.cooling_threshold_c}°C "
        f"humidity={reading.humidity}% remotes={remotes}"
    )


if __name__ == "__main__":
    for alias, reading in read_ecobees().items():
        print(_format_reading(alias, reading), flush=True)