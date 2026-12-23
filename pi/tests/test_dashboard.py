"""Dashboard auth tests (issue #58, Module 1).

The admin surface -- /admin, the full status API, state-changing
endpoints, firmware download -- must be reachable only from the
Local Area Network (LAN), and admin actions only with the password
session. Tunnel requests (cloudflared on the Pi, Cloudflare
headers present) get a plain 404. These tests simulate both by
setting REMOTE_ADDR and headers per request; they assert gating
behavior only, never database contents.
"""

from importlib.resources import files
import json
import sys
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

PI_DIR = Path(__file__).resolve().parent.parent
PASSWORD = "test-password"
LAN = {"REMOTE_ADDR": "192.168.0.50"}
TUNNEL = {"REMOTE_ADDR": "127.0.0.1"}
TUNNEL_HEADERS = {"CF-Connecting-IP": "203.0.113.9", "Cf-Ray": "test-ray"}


def load_dashboard(monkeypatch, password=PASSWORD):
    """Import dashboard fresh with the given password configured.

    dashboard.py reads its secrets from the environment and its
    config from config.yaml in the working directory at import
    time, so set both up first, then import a clean copy.
    password=None simulates the unconfigured (admin disabled) Pi.
    """
    monkeypatch.chdir(PI_DIR)
    monkeypatch.setenv("DASHBOARD_SECRET_KEY", "test-secret-key")
    if password is None:
        monkeypatch.delenv("DASHBOARD_PASSWORD_HASH", raising=False)
    else:
        monkeypatch.setenv(
            "DASHBOARD_PASSWORD_HASH",
            generate_password_hash(password, method="pbkdf2:sha256:1000"),
        )
    sys.modules.pop("dashboard", None)
    import dashboard

    dashboard.app.config["TESTING"] = True
    return dashboard


@pytest.fixture()
def client(monkeypatch):
    return load_dashboard(monkeypatch).app.test_client()


def login(client, password=PASSWORD):
    return client.post("/login", data={"password": password},
                       environ_base=LAN)


def test_view_page_lan_shows_admin_button(client):
    resp = client.get("/", environ_base=LAN)
    assert resp.status_code == 200
    assert b'href="/admin"' in resp.data


def test_view_page_tunnel_hides_admin_button(client):
    resp = client.get("/", environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert resp.status_code == 200
    assert b"/admin" not in resp.data


def load_dashboard_with_db(monkeypatch, tmp_path):
    """Dashboard backed by a seeded temp database (view API tests)."""
    dashboard = load_dashboard(monkeypatch)
    from database import Database

    db_path = str(tmp_path / "view.db")
    db = Database(db_path)
    db.set_latest_recommendation("OPEN", ["outdoor cooler"])
    db.insert_reading("indoor1", 21.0, 45.0, None, "1.1.13", location_id=2)
    db.insert_reading("outdoor1", 15.0, 30.0, None, "1.1.13", location_id=4)
    db.close()
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    return dashboard


def test_api_view_tunnel_is_trimmed(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    resp = client.get("/api/view", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 200
    data = resp.get_json()
    assert set(data) == {"recommendation", "reasons", "seasonal", "sensors", "lacrosse_sensors"}
    assert data["recommendation"] == "OPEN"
    assert len(data["sensors"]) == 2
    for sensor in data["sensors"]:
        assert set(sensor) == {"slug", "display_name", "type",
                    "temp_c", "humidity", "ts"}
    assert b"device_mac" not in resp.data
    assert b"fw_version" not in resp.data


def test_api_averages_tunnel(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    resp = client.get("/api/averages?hours=8", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 200
    series = resp.get_json()
    assert len(series) >= 1
    assert series[-1]["indoor_temp_c"] == 21.0
    assert series[-1]["outdoor_temp_c"] == 15.0


def test_api_averages_bad_hours(client):
    resp = client.get("/api/averages?hours=abc", environ_base=LAN)
    assert resp.status_code == 400
    

def test_admin_from_tunnel_is_404(client):
    resp = client.get("/admin", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_admin_lan_logged_out_redirects_to_login(client):
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/login")


def test_login_page_loads_on_lan(client):
    resp = client.get("/login", environ_base=LAN)
    assert resp.status_code == 200
    assert b'name="password"' in resp.data


def test_login_page_from_tunnel_is_404(client):
    resp = client.get("/login", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_cloudflare_header_blocks_even_with_lan_address(client):
    # A request claiming a LAN source but carrying Cloudflare
    # headers came through the tunnel: still 404.
    resp = client.get("/admin", environ_base=LAN,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_wrong_password_rejected(client):
    resp = login(client, password="wrong")
    assert resp.status_code == 200
    assert b"Wrong password" in resp.data
    # Still logged out afterwards.
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 302


def test_correct_password_logs_in(client):
    resp = login(client)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/admin")
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 200


def test_session_cookie_flags(client):
    resp = login(client)
    cookie = resp.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie


def test_logout_clears_session(client):
    login(client)
    resp = client.get("/logout", environ_base=LAN)
    assert resp.status_code == 302
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/login")


def test_api_status_from_tunnel_is_404(client):
    resp = client.get("/api/status", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_api_status_lan_logged_out_is_401(client):
    resp = client.get("/api/status", environ_base=LAN)
    assert resp.status_code == 401


def test_api_post_lan_logged_out_is_401(client):
    resp = client.post("/api/acknowledge", environ_base=LAN)
    assert resp.status_code == 401


def test_api_post_from_tunnel_is_404(client):
    resp = client.post("/api/acknowledge", environ_base=TUNNEL,
                       headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_firmware_lan_only(monkeypatch, tmp_path):
    dashboard = load_dashboard(monkeypatch)
    monkeypatch.setattr(dashboard, "FIRMWARE_DIR", str(tmp_path))
    (tmp_path / "version.json").write_text("{}")
    client = dashboard.app.test_client()
    # Nodes download from the LAN without logging in.
    resp = client.get("/firmware/version.json", environ_base=LAN)
    assert resp.status_code == 200
    resp = client.get("/firmware/version.json", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404


def test_admin_disabled_without_password_hash(monkeypatch):
    dashboard = load_dashboard(monkeypatch, password=None)
    client = dashboard.app.test_client()
    resp = client.get("/login", environ_base=LAN)
    assert resp.status_code == 200
    assert b"disabled" in resp.data
    resp = client.post("/login", data={"password": "anything"},
                       environ_base=LAN)
    assert b"disabled" in resp.data
    # No session was granted.
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 302


def test_login_lockout_after_max_failures(client):
    for _ in range(5):
        resp = login(client, password="wrong")
        assert resp.status_code == 200
        assert b"Wrong password" in resp.data
    # Locked: even the correct password is refused.
    resp = login(client)
    assert resp.status_code == 429
    assert b"Too many failed attempts" in resp.data
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 302


def test_login_lockout_expires(monkeypatch):
    dashboard = load_dashboard(monkeypatch)
    client = dashboard.app.test_client()
    for _ in range(5):
        login(client, password="wrong")
    assert login(client).status_code == 429
    # Simulate the lockout period passing.
    dashboard._login_locked_until[LAN["REMOTE_ADDR"]] = 0
    resp = login(client)
    assert resp.status_code == 302


def test_successful_login_clears_failures(client):
    for _ in range(4):
        login(client, password="wrong")
    assert login(client).status_code == 302
    client.get("/logout", environ_base=LAN)
    # Counter was cleared by the success: 4 more failures do not
    # lock, and the correct password still works.
    for _ in range(4):
        login(client, password="wrong")
    assert login(client).status_code == 302


def test_security_headers(client):
    resp = client.get("/", environ_base=LAN)
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["Referrer-Policy"] == "no-referrer"

# --- Data export (issue #61, Module 2) ---

def test_export_csv_download(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    resp = client.get("/api/export", environ_base=LAN)
    assert resp.status_code == 200
    assert resp.mimetype == "text/csv"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "homeclimate-raw-all-" in resp.headers["Content-Disposition"]
    lines = resp.data.decode().strip().splitlines()
    assert lines[0] == ("ts,node_id,location,temp_c,humidity,batt_v,"
                        "fw_version,battery_percent,pressure_mbar,"
                        "wind_speed_kmh,wind_heading_deg,rain_value,rain_unit")
    assert any(",indoor1,desk,21.0,45.0,,1.1.13" in line for line in lines)
    assert any(",outdoor1,back_porch,15.0,30.0,,1.1.13" in line
               for line in lines)


def test_export_location_and_resolution(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    resp = client.get("/api/export?location=desk", environ_base=LAN)
    assert b"indoor1" in resp.data
    assert b"outdoor1" not in resp.data
    resp = client.get("/api/export?resolution=daily", environ_base=LAN)
    lines = resp.data.decode().strip().splitlines()
    assert lines == ["date,location,temp_avg,temp_high,temp_low,"
                     "humidity_avg,sample_count"]


def test_export_validation(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    for query in ("resolution=weekly", "from=not-a-date",
                  "from=2026-12-05&to=2026-12-01",
                  "location=attic",
                  "from=2020-01-01&to=2021-06-01"):
        resp = client.get(f"/api/export?{query}", environ_base=LAN)
        assert resp.status_code == 400, query
    # Hourly is uncapped.
    resp = client.get("/api/export?resolution=hourly"
                      "&from=2020-01-01&to=2026-12-01",
                      environ_base=LAN)
    assert resp.status_code == 200


def test_export_gating(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    resp = client.get("/api/export", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    assert resp.status_code == 404
    resp = client.get("/api/export", environ_base=LAN)
    assert resp.status_code == 401

# --- Public view redesign (issue #60, Phase 1) ---

def test_view_page_links_static_assets(client):
    resp = client.get("/", environ_base=LAN)
    assert resp.status_code == 200
    assert b"/static/style.css" in resp.data
    assert b"/static/view.js" in resp.data
    assert b'id="chartToggle"' in resp.data
    assert b'id="cards-indoor"' in resp.data
    assert b'id="cards-outdoor"' in resp.data
    assert b'id="cardsSwitch"' in resp.data


def test_static_assets_serve_via_tunnel(client):
    for path in ("/static/style.css", "/static/view.js"):
        resp = client.get(path, environ_base=TUNNEL,
                          headers=TUNNEL_HEADERS)
        assert resp.status_code == 200, path


def test_api_view_history(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    resp = client.get("/api/view", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS)
    slugs = [s["slug"] for s in resp.get_json()["sensors"]]
    assert "desk" in slugs
    resp = client.get("/api/view/history?location=desk&hours=24",
                      environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert resp.status_code == 200
    rows = resp.get_json()
    assert len(rows) == 144
    assert rows[-1]["temp_c"] == 21.0
    assert set(rows[-1]) == {"ts", "temp_c", "humidity"}
    for hours, count in ((168, 168), (720, 120)):
        resp = client.get(
            f"/api/view/history?location=desk&hours={hours}",
            environ_base=TUNNEL, headers=TUNNEL_HEADERS)
        assert resp.status_code == 200
        assert len(resp.get_json()) == count
    for query in ("location=attic", "location=desk&hours=8",
                "location=desk&hours=72",
                "location=desk&hours=999",
                "location=desk&hours=abc"):
        resp = client.get(f"/api/view/history?{query}",
                          environ_base=TUNNEL, headers=TUNNEL_HEADERS)
        assert resp.status_code == 400, query

# --- Admin console (issue #60, Phase 2) ---

def test_admin_page_links_assets(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    resp = client.get("/admin", environ_base=LAN)
    assert resp.status_code == 200
    assert b"/static/style.css" in resp.data
    assert b"/static/admin.js" in resp.data
    assert b'id="nodeModal"' in resp.data
    assert b'id="exportModal"' in resp.data
    assert b"<header>" in resp.data
    assert b"<main>" in resp.data
    assert b"<footer>" in resp.data


def test_rename_location(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    resp = client.post("/api/location/name", environ_base=LAN,
                       json={"slug": "desk", "display_name": "Office"})
    assert resp.status_code == 200
    resp = client.get("/api/view", environ_base=LAN)
    names = [s["display_name"] for s in resp.get_json()["sensors"]]
    assert "Office" in names
    resp = client.post("/api/location/name", environ_base=LAN,
                       json={"slug": "attic", "display_name": "X"})
    assert resp.status_code == 404
    resp = client.post("/api/location/name", environ_base=TUNNEL,
                       headers=TUNNEL_HEADERS,
                       json={"slug": "desk", "display_name": "X"})
    assert resp.status_code == 404


def test_login_page_themed(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    resp = client.get("/login", environ_base=LAN)
    assert resp.status_code == 200
    assert b"/static/style.css" in resp.data
    assert b"/static/favicon.svg" in resp.data
    assert b"<header>" in resp.data
    assert b"<main>" in resp.data
    assert b"<footer>" in resp.data
    assert b'class="card login-card"' in resp.data


def test_device_settings_and_forget(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    from database import Database
    db = Database(dashboard.DB_PATH)
    mac = "04:B2:47:82:E4:EC"
    db.get_or_create_device(mac, "indoor1")
    db.assign_device(mac, 2)  # desk
    db.insert_reading("indoor1", 21.5, 45.0, None, "1.1.13",
                      device_id=mac, location_id=2,
                      ts="2099-01-01T00:00:00+00:00")
    other_mac = "04:B2:47:96:CF:CC"
    db.get_or_create_device(other_mac, "outdoor1")
    db.close()
    client = dashboard.app.test_client()
    login(client)
    resp = client.post("/api/device/settings", environ_base=LAN, json={
        "mac": mac, "slug": "desk", "location_type": "outdoor", "zone_role": "zone2",
        "temp_offset_c": -1.5, "display_number": 3})
    assert resp.status_code == 200
    sensors = client.get("/api/status", environ_base=LAN).get_json()["sensors"]
    updated = [x for x in sensors if x["slug"] == "desk"][0]
    assert updated["temp_offset_c"] == -1.5
    assert updated["zone_role"] == "zone2"
    assert updated["type"] == "outdoor"
    assert updated["display_number"] == 3
    resp = client.post("/api/device/settings", environ_base=LAN, json={
        "mac": other_mac, "slug": "back_porch", "location_type": "outdoor", "zone_role": None,
        "temp_offset_c": 0.0, "display_number": 3})
    assert resp.status_code == 409
    resp = client.post(f"/api/forget/{mac}", environ_base=LAN)
    assert resp.status_code == 200
    resp = client.post(f"/api/forget/{mac}", environ_base=LAN)
    assert resp.status_code == 404


def test_system_settings_page_and_api(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    assert client.get("/settings", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS).status_code == 404
    login(client)
    assert client.get("/settings", environ_base=LAN).status_code == 200
    data = client.get("/api/settings", environ_base=LAN).get_json()
    settings = data["settings"]
    assert data["defaults"]["seasonal.rain_chance_limit"] == 50.0
    settings["seasonal.rain_chance_limit"] = 60.0
    settings["ntfy.quiet_start"] = 21
    resp = client.post("/api/settings", json=settings, environ_base=LAN)
    assert resp.status_code == 200
    assert resp.get_json()["settings"]["seasonal.rain_chance_limit"] == 60.0

    settings["ntfy.quiet_start"] = 24
    assert client.post("/api/settings", json=settings,
                    environ_base=LAN).status_code == 400


def test_gateway_update_uses_its_own_manifest(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    firmware = tmp_path / "firmware"
    firmware.mkdir()
    monkeypatch.setattr(dashboard, "FIRMWARE_DIR", str(firmware))
    published = []
    monkeypatch.setattr(
        dashboard.mqtt_publish, "single",
        lambda topic, payload, **kwargs: published.append((topic, payload)))
    client = dashboard.app.test_client()
    login(client)

    # Nothing published yet, and the node route can never target indoor0.
    assert client.post("/api/gateway/update",
                       environ_base=LAN).status_code == 503
    assert client.post("/api/update/indoor0",
                       environ_base=LAN).status_code == 400

    (firmware / "gateway-version.json").write_text(json.dumps(
        {"version": "1.2.0", "file": "gateway.bin", "md5": "abc"}))
    status = client.get("/api/status", environ_base=LAN).get_json()
    assert status["latest_gateway_fw_version"] == "1.2.0"

    resp = client.post("/api/gateway/update", environ_base=LAN)
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "version": "1.2.0"}
    topic, payload = published[0]
    assert topic == "homeclimate/gateway/cmd"
    command = json.loads(payload)
    assert command["ota"] is True
    assert command["url"].endswith("/firmware/gateway.bin")
    assert command["version"] == "1.2.0"
    assert client.post("/api/gateway/update", environ_base=TUNNEL,
                       headers=TUNNEL_HEADERS).status_code == 404


def test_node_update_queues_during_gateway_update(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    firmware = tmp_path / "firmware"
    firmware.mkdir()
    monkeypatch.setattr(dashboard, "FIRMWARE_DIR", str(firmware))
    published = []
    monkeypatch.setattr(
        dashboard.mqtt_publish, "single",
        lambda topic, payload, **kwargs: published.append(topic))
    (firmware / "version.json").write_text(json.dumps(
        {"version": "1.2.0", "file": "node.bin", "md5": "abc"}))
    (firmware / "gateway-version.json").write_text(json.dumps(
        {"version": "1.2.0", "file": "gateway.bin", "md5": "def"}))
    from database import Database
    db = Database(dashboard.DB_PATH)
    db.set_node_status("indoor0", "ota_started", "192.168.0.204")
    db.close()

    client = dashboard.app.test_client()
    login(client)
    resp = client.post("/api/update/indoor1", environ_base=LAN)
    assert resp.status_code == 200
    assert resp.get_json()["queued"] is True
    assert resp.get_json()["message"] == (
        "Gateway update in progress. Node will update on completion.")
    assert published == []
    status = client.get("/api/status", environ_base=LAN).get_json()
    assert status["pending_node_updates"][0]["node_id"] == "indoor1"
    assert status["pending_node_updates"][0]["gateway_version"] == "1.2.0"


def test_seasonal_settings_defaults_and_validation(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    data = client.get("/api/settings", environ_base=LAN).get_json()
    settings = data["settings"]
    assert settings["seasonal.season"] == "auto"
    assert settings["seasonal.overriding_thermostat"] == "Home"
    assert settings["seasonal.rain_chance_limit"] == 50.0

    settings["seasonal.season"] = "winter"
    settings["seasonal.use_thermostat_mode"] = True
    assert client.post(
        "/api/settings", json=settings, environ_base=LAN
    ).status_code == 200

    invalid = dict(settings)
    invalid["seasonal.season"] = "monsoon"
    assert client.post(
        "/api/settings", json=invalid, environ_base=LAN
    ).status_code == 400

    invalid = dict(settings)
    invalid["seasonal.forecast_winter_high_c"] = invalid[
        "seasonal.forecast_summer_high_c"
    ]
    assert client.post(
        "/api/settings", json=invalid, environ_base=LAN
    ).status_code == 400

    invalid = dict(settings)
    invalid["seasonal.winter_heating_setpoint_c"] = invalid[
        "seasonal.winter_comfort_high_c"
    ]
    assert client.post(
        "/api/settings", json=invalid, environ_base=LAN
    ).status_code == 400

    invalid = dict(settings)
    invalid["seasonal.summer_cooling_setpoint_c"] = invalid[
        "seasonal.summer_comfort_low_c"
    ]
    assert client.post(
        "/api/settings", json=invalid, environ_base=LAN
    ).status_code == 400


def test_plant_settings_defaults_and_validation(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    data = client.get("/api/settings", environ_base=LAN).get_json()
    settings = data["settings"]
    assert settings["plants.sensor_slug"] == "back_porch"
    assert data["plant_sensors"] == [
        {"slug": "back_porch", "display_name": "Back Porch"},
        {"slug": "backyard", "display_name": "Backyard"},
    ]
    settings["plants.sensor_slug"] = "backyard"
    assert client.post(
        "/api/settings", json=settings, environ_base=LAN
    ).status_code == 200
    for key, value in (
        ("plants.sensor_slug", "pantry"),
        ("plants.enabled", "yes"),
        ("plants.warn_temp_c", settings["plants.urgent_temp_c"]),
        ("plants.warning_hour", settings["plants.update_hour"]),
    ):
        invalid = dict(settings)
        invalid[key] = value
        assert client.post(
            "/api/settings", json=invalid, environ_base=LAN
        ).status_code == 400


def test_plants_api_admin_status(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    assert client.get("/api/plants", environ_base=LAN).status_code == 401
    login(client)
    data = client.get("/api/plants", environ_base=LAN).get_json()
    assert data["sensor"] == {
        "slug": "back_porch", "display_name": "Back Porch"}
    assert data["enabled"] is True
    assert data["yard_sample_count"] == 0
    assert data["correction_mode"] == "auto"
    assert data["yard_correction_c"] == 0.0
    assert data["latest"] is None
    page = client.get("/admin", environ_base=LAN).get_data(as_text=True)
    assert "Plants" in page
    assert 'id="plantStats"' in page


def test_settings_page_has_seasonal_cards(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    page = client.get("/settings", environ_base=LAN).get_data(as_text=True)
    page = " ".join(page.split())
    for text in (
        "Season",
        "Banking",
        "Moisture and rain",
        'id="hamburger"',
        'data-key="seasonal.season"',
        'data-key="seasonal.winter_heating_setpoint_c"',
        'data-key="seasonal.rain_chance_limit"',
        "Plants",
        'data-key="plants.sensor_slug"',
        'id="plantSensor"',
        'id="plantCorrectionCurrent"',
        'data-key="plants.correction_mode"',
        'data-key="plants.manual_correction_c"',
        "Home: unavailable",
        'data-suggestion="heating"',
    ):
        assert text in page
    assert page.count('class="card settings-card collapsed"') == 6
    assert 'data-key="recommendation.open_margin_c"' not in page
    settings_js = (
        Path(dashboard.__file__).parent / "static" / "settings.js"
    ).read_text(encoding="utf-8")
    for token in ("renderPlantSensors", "exactStoredTemp", "dataset.celsius"):
        assert token in settings_js


def test_seasonal_details_public_trimmed_admin_full(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    from database import Database

    details = {
        "season": "winter",
        "season_label": "Winter",
        "season_reason": "forecast high 20.0C is below 23.9C",
        "direction": "warming",
        "predicted_windows": [],
        "overnight_low_c": 2.8,
        "next_24h_high_c": 20.0,
        "rain_chance": 0.0,
        "forecast_updated_at": "2026-12-15T16:27:26+00:00",
    }
    db = Database(dashboard.DB_PATH)
    db.set_latest_recommendation("OPEN", ["banking free heat"], details)
    db.close()

    client = dashboard.app.test_client()
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS).get_json()["seasonal"]
    assert public["season_label"] == "Winter"
    assert "overnight_low_c" not in public
    assert "forecast_updated_at" not in public

    login(client)
    admin = client.get("/api/status", environ_base=LAN).get_json()["seasonal"]
    assert admin == details


def test_ecobee_node_cannot_receive_esp32_firmware(client):
    login(client)
    resp = client.post("/api/update/ecobee-home-10", environ_base=LAN)
    assert resp.status_code == 400
    assert "no ESP32 firmware" in resp.get_json()["error"]


def _seed_ecobee(dashboard):
    from datetime import datetime, timezone

    from database import Database
    from ecobee import EcobeeReading, RemoteSensor

    db = Database(dashboard.DB_PATH)
    db.record_ecobee_reading(EcobeeReading(
        "Home", "heat", "idle", 19.9, 17.2, 17.2, 26.7, 37.0,
        (RemoteSensor(10, "Kitchen", 20.1, 100.0),),
        datetime.now(timezone.utc)))
    db.close()


def test_ecobee_admin_type_public_trimmed_and_settings_safe(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_ecobee(dashboard)
    client = dashboard.app.test_client()
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS).get_json()["sensors"]
    kitchen = next(s for s in public if s["display_name"] == "Kitchen")
    assert kitchen["humidity"] is None
    assert "sensor_type" not in kitchen
    assert "battery_percent" not in kitchen
    login(client)
    sensors = client.get("/api/status", environ_base=LAN).get_json()["sensors"]
    kitchen = next(s for s in sensors if s["display_name"] == "Kitchen")
    assert kitchen["sensor_type"] == "ecobee remote"
    assert (kitchen["batt_v"], kitchen["battery_percent"]) == (None, 100.0)
    resp = client.post("/api/device/settings", json={
        "mac": kitchen["device_mac"], "slug": kitchen["slug"],
        "location_type": "indoor", "zone_role": "zone1",
        "temp_offset_c": 0.5, "display_number": 3,
    }, environ_base=LAN)
    assert resp.status_code == 200
    from database import Database
    db = Database(dashboard.DB_PATH)
    assert db.get_device(kitchen["device_mac"])["display_number"] is None
    db.close()


def test_ecobee_remove_never_commands_gateway(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_ecobee(dashboard)
    monkeypatch.setattr(
        dashboard.mqtt_publish, "single",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("MQTT")))
    client = dashboard.app.test_client()
    login(client)
    resp = client.post("/api/remove/ecobee:Home:10", environ_base=LAN)
    assert resp.status_code == 200


def test_ecobee_dashboard_static_guards():
    admin = " ".join((PI_DIR / "static/admin.js").read_text(encoding="utf-8").split())
    view = " ".join((PI_DIR / "static/view.js").read_text(encoding="utf-8").split())
    page = " ".join((PI_DIR / "templates/index.html").read_text(encoding="utf-8").split())
    for text in ("const isEcobee", "isEcobee(s) || isLaCrosse(s)",
                 "fieldDisplayNumberRow", "fieldIntervalRow",
                 "firmwareNote", "hardwareRows", "batteryRow(s)",
                 "humidityRow(s)", "isEcobeeRemote", "battery_percent"):
        assert text in admin
    assert 'if (s.fw_version) parts.push("FW " + s.fw_version);' in admin
    assert "sensorMetricFields(" in view
    assert "modalHours" in view
    for text in ('id="fieldDisplayNumberRow"', 'id="fieldIntervalRow"',
                 'id="firmwareNote"'):
        assert text in page
    assert "static_url('admin.js')" in page


def test_thermostat_status_admin_fresh_stale_and_target_only(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    assert client.get("/api/thermostats", environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS).status_code == 404
    assert client.get("/api/thermostats", environ_base=LAN).status_code == 401
    login(client)
    missing = client.get("/api/thermostats", environ_base=LAN).get_json()
    assert missing["thermostats"]["Home"]["available"] is False
    assert missing["thermostats"]["Hall"]["available"] is False

    from datetime import datetime, timedelta, timezone

    from database import Database
    from ecobee import EcobeeReading

    now = datetime.now(timezone.utc)
    db = Database(dashboard.DB_PATH)
    # Proved in the ecobee app: Hall Work was 62 F, matching target
    # 16.7 C, not its 20.0 C heating threshold.
    db.record_ecobee_reading(EcobeeReading(
        "Hall", "heat", "idle", 23.1, 16.7, 20.0, 26.1, 41.0, (), now))
    db.record_ecobee_reading(EcobeeReading(
        "Home", "heat", "idle", 19.9, 17.2, 17.2, 26.7, 37.0, (),
        now - timedelta(minutes=16)))
    db.close()

    data = client.get("/api/thermostats", environ_base=LAN).get_json()
    hall = data["thermostats"]["Hall"]
    assert hall["available"] is True
    assert (hall["mode"], hall["running"], hall["current_temp_c"],
            hall["target_temp_c"], hall["humidity"]) == (
                "heat", "idle", 23.1, 16.7, 41.0)
    assert "heating_threshold_c" not in hall
    assert "cooling_threshold_c" not in hall
    assert data["thermostats"]["Home"]["available"] is False
    assert "target_temp_c" not in data["thermostats"]["Home"]
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS).get_json()
    assert "thermostats" not in public


def test_thermostat_settings_static_wiring():
    settings = " ".join((PI_DIR / "static/settings.js").read_text(encoding="utf-8").split())
    page = " ".join((PI_DIR / "templates/settings.html").read_text(encoding="utf-8").split())
    for text in (
        'fetch("/api/thermostats")',
        "thermostatStatusText",
        "current setpoint",
        "schedule setback such as Work",
        "Save settings to apply",
        '["heating", "heat"]',
        '["cooling", "cool"]',
        "seasonal.winter_heating_setpoint_c",
        "seasonal.summer_cooling_setpoint_c",
        "setInterval(loadThermostats, 60000)",
        "renderThermostats();",
    ):
        assert text in settings
    assert "heating_threshold_c" not in settings
    assert "cooling_threshold_c" not in settings
    assert "static_url('settings.js')" in page


def test_lacrosse_synthetic_guards_and_private_id_absent(
        monkeypatch, tmp_path):
    from datetime import datetime, timezone

    from database import Database
    from lacrosse import SENSORS, LaCrosseReading, LaCrosseSensor

    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    definition = next(x for x in SENSORS if x.key == "backyard-fence")
    db = Database(dashboard.DB_PATH)
    db.record_lacrosse_sensors([LaCrosseSensor(
        definition, "fake-private-fence", "LTV-WSDTH04",
        (LaCrosseReading(datetime.now(timezone.utc), temp_c=20.0,
                         humidity=27.0, wind_speed_kmh=6.6),))])
    db.close()
    client = dashboard.app.test_client()
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS)
    assert b"fake-private" not in public.data
    login(client)
    status = client.get("/api/status", environ_base=LAN)
    assert b"fake-private" not in status.data
    assert "lacrosse-backyard-fence" not in {
        x["slug"] for x in public.get_json()["sensors"]}
    assert "lacrosse-backyard-fence" in {
        x["slug"] for x in public.get_json()["lacrosse_sensors"]}
    assert "lacrosse-backyard-fence" not in {
        x["slug"] for x in status.get_json()["sensors"]}
    assert "lacrosse-backyard-fence" in {
        x["slug"] for x in status.get_json()["lacrosse_sensors"]}
    history = client.get(
        "/api/view/history?location=lacrosse-backyard-fence",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert history.status_code == 200
    assert b"fake-private" not in history.data
    sensor = {"device_mac": "lacrosse:backyard-fence",
              "slug": "lacrosse-backyard-fence"}
    assert client.post("/api/update/lacrosse-backyard-fence",
                       environ_base=LAN).status_code == 400
    resp = client.post("/api/device/settings", json={
        "mac": sensor["device_mac"], "slug": sensor["slug"],
        "location_type": "outdoor", "zone_role": None,
        "temp_offset_c": 0.0, "display_number": 3,
    }, environ_base=LAN)
    assert resp.status_code == 200
    monkeypatch.setattr(
        dashboard.mqtt_publish, "single",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("MQTT")))
    assert client.post("/api/remove/lacrosse:backyard-fence",
                       environ_base=LAN).status_code == 200
    db = Database(dashboard.DB_PATH)
    device = db.get_device("lacrosse:backyard-fence")
    assert (device["display_number"], device["active"]) == (None, 0)
    db.close()


def test_lacrosse_cards_public_trimmed_rain_admin_only(
        monkeypatch, tmp_path):
    from database import Database
    from lacrosse import SENSORS, LaCrosseSensor

    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    db = Database(dashboard.DB_PATH)
    db.record_lacrosse_sensors([
        LaCrosseSensor(x, f"fake-private-{x.key}", "Fake Model", ())
        for x in SENSORS])
    db.close()
    client = dashboard.app.test_client()
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS)
    cards = public.get_json()["lacrosse_sensors"]
    # Every seeded La Crosse sensor has never received data, so
    # all five are admin-only; Backyard Rain would stay hidden
    # even after it reports.
    assert cards == []
    assert b"fake-private" not in public.data
    assert b"device_mac" not in public.data
    login(client)
    status = client.get("/api/status", environ_base=LAN).get_json()
    assert len(status["lacrosse_sensors"]) == 5
    assert "lacrosse-backyard-rain" in {
        x["slug"] for x in status["lacrosse_sensors"]}
    assert not any(x["slug"].startswith("lacrosse-")
                   for x in status["sensors"])


def test_lacrosse_dashboard_static_wiring():
    files = {
        name: " ".join((PI_DIR / path).read_text(
            encoding="utf-8").split())
        for name, path in {
            "lacrosse": "static/lacrosse.js", "admin": "static/admin.js",
            "view": "static/view.js", "index": "templates/index.html",
            "page": "templates/view.html",
        }.items()
    }
    for text in ("lacrossePrimaryTs", "lacrosseCardRows",
                "lacrosseDetailRows", "pressureText", "windSpeedText",
                "headingText", "lacrosseSensorText", "Weather display",
                "Temp/humidity", "Not included", "SENSOR_METRICS",
                "COMPASS_POINTS", "sensorMetricButtons",
                "sensorMetricFields", "sensorDefaultMetric",
                "renderSensorChart", "spanGaps: false",
                "HISTORY_RANGES", "1 DAY", "7 DAY", "30 DAY",
                "10-min", "1h", "6h", "sensorRangeButtons",
                "sensorInitialHistoryHours", "sensorHistoryMetrics",
                "history_metrics_by_range", "Wind speed",
                "range.bucket", "avg", "wind_speed_avg_kmh",
                "Gust", "max", "showLine: false",
               "pointRadius: 3",
                "pointRadius: wind ? 2 : 0",
                "r.wind_speed_avg_kmh ?? r.wind_speed_kmh",
                "r.wind_gust_kmh ?? r.wind_speed_kmh",
                'metric === "humidity"', "? 0", "? 100",
                "max: direction ? 360",
                "stepSize: 45", "GRAPH_CACHE_TTL_MS",
                "5 * 60 * 1000", "graphSensorKey",
                "sameGraphSensor", "queueGraphPreload",
                "runGraphPreload", "loadGraphAvailability",
                "loadGraphHistory", "removeFromGraphPreloadQueue",
                "cachedGraphAvailability", "cachedGraphHistory",
                "preloadSensorGraphRanges",
                'metric === "battery_percent"',
                "batteryVoltage", "usbVoltage", "? 3.0", "? 4.2", "? 5.5"):
        assert text in files["lacrosse"]
        # A gust marker equal to the row's speed must still draw:
        # suppressing it hid every dot on un-downsampled charts.
        assert "wind_gust_kmh > r.wind_speed_kmh" not in files["lacrosse"]
    for text in ("displaySensors", "fieldOffsetRow", "modalGraphBtn",
                "lacrosseSensorText", "modalMetricToggle",
                "modalGraphEmpty", "renderSensorChart",
                "sensorHistoryMetrics", "modalRangeToggle",
                "sensorInitialHistoryHours", "modalHours",
                "Show Graph", "Hide Graph",
                "graphBtn.hidden", "graphOptions",
                "/api/history/metrics?location=",
                "queueGraphPreload(visibleGraphSensors",
                "Loading graph…", "Could not load graph.",
                "modalGraphStatus", "keepMetricToggle"):
        assert text in files["admin"]
    assert "previousBucket" not in files["lacrosse"]
    assert "e.target.textContent = updateModalGraphLabels" not in files["admin"]
    assert "chartRows = []" not in files["lacrosse"]
    assert "showLaCrosseModal" not in files["view"]
    for text in ("graphOptions", "/api/view/history/metrics?location=",
                "queueGraphPreload(visibleGraphSensors",
                "graphPreloadReady", "Loading graph…",
                "Could not load graph.", "chart-${hours}h-status",
                "keepMetricToggle"):
        assert text in files["view"]
    assert "modalMetricToggle" in files["view"]
    assert "modalRangeToggle" in files["view"]
    assert "sensorInitialHistoryHours" in files["view"]
    assert "renderSensorChart" in files["view"]
    assert files["view"].count("min: temp ? undefined : 0") == 2
    assert files["view"].count("max: temp ? undefined : 100") == 2
    assert ">Show Graph</button>" in files["index"]
    assert 'id="modalMetricToggle"' in files["index"]
    assert 'id="modalRangeToggle"' in files["index"]
    assert 'id="modalGraphEmpty"' in files["index"]
    assert 'id="modalMetricToggle"' in files["page"]
    assert 'id="modalRangeToggle"' in files["page"]
    assert 'id="modalGraphEmpty"' in files["page"]
    assert "renderAverages(data.sensors" in files["view"]
    assert "static_url('style.css')" in files["index"]
    assert "static_url('style.css')" in files["page"]
    assert "static_url('seasonal.js')" in files["index"]
    assert "static_url('seasonal.js')" in files["page"]
    assert "static_url('lacrosse.js')" in files["index"]
    assert "static_url('lacrosse.js')" in files["page"]
    assert "static_url('admin.js')" in files["index"]
    assert "static_url('view.js')" in files["page"]
    assert 'id="modalInfo"' in files["page"]
    assert 'id="chart-8h-status"' in files["page"]
    assert 'id="chart-24h-status"' in files["page"]
    assert "Loading graph…" in files["page"]
    assert 'class="graph-button-row"' in files["index"]
    assert 'id="modalGraphStatus"' in files["index"]


def _seed_lacrosse_history(dashboard):
    from datetime import datetime, timedelta, timezone

    from database import Database
    from lacrosse import SENSORS, LaCrosseReading, LaCrosseSensor

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    readings = {
        "kitchen-weather": (LaCrosseReading(
            now, temp_c=18.4, humidity=33.0, pressure_mbar=978.0),),
        "backyard-fence": (
            LaCrosseReading(now - timedelta(hours=2), temp_c=20.0,
                            humidity=27.0),
            LaCrosseReading(now, wind_speed_kmh=6.6,
                            wind_heading_deg=321.0)),
        "backyard-rain": (LaCrosseReading(
            now, rain_value=2.54, rain_unit="millimeters"),),
    }
    db = Database(dashboard.DB_PATH)
    db.record_lacrosse_sensors([
        LaCrosseSensor(x, f"fake-private-{x.key}", "Fake Model",
                       readings.get(x.key, ()))
        for x in SENSORS])
    db.close()


def test_lacrosse_public_history_allowlist_and_rain_blocked(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_lacrosse_history(dashboard)
    client = dashboard.app.test_client()
    kitchen = client.get(
        "/api/view/history?location=lacrosse-kitchen-weather&hours=24",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert kitchen.status_code == 200
    rows = kitchen.get_json()
    assert rows[-1]["pressure_mbar"] == 978.0
    assert set(rows[-1]) == {
        "ts", "temp_c", "humidity", "pressure_mbar"}
    assert b"fake-private" not in kitchen.data
    assert b"device_mac" not in kitchen.data
    fence = client.get(
        "/api/view/history?location=lacrosse-backyard-fence&hours=24",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS).get_json()
    assert fence[-1]["temp_c"] is None
    assert fence[-1]["wind_heading_deg"] == 321.0
    assert fence[-1]["wind_speed_avg_kmh"] == 6.6
    assert fence[-1]["wind_gust_kmh"] == 6.6
    assert set(fence[-1]) == {
        "ts", "temp_c", "humidity", "wind_speed_kmh",
        "wind_heading_deg", "wind_speed_avg_kmh", "wind_gust_kmh"}
    desk = client.get(
        "/api/view/history?location=lacrosse-jacob-desk&hours=24",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert desk.status_code == 400
    desk_metrics = client.get(
        "/api/view/history/metrics?location=lacrosse-jacob-desk",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert desk_metrics.status_code == 400
    for hours, count in ((168, 168), (720, 120)):
        resp = client.get(
            "/api/view/history?location=lacrosse-backyard-fence"
            f"&hours={hours}",
            environ_base=TUNNEL, headers=TUNNEL_HEADERS)
        assert resp.status_code == 200
        assert len(resp.get_json()) == count
    for query in (
            "location=lacrosse-backyard-rain&hours=24",
            "location=lacrosse-kitchen-weather&hours=8",
            "location=lacrosse-kitchen-weather&hours=72",
            "location=lacrosse-kitchen-weather&hours=abc"):
        resp = client.get(f"/api/view/history?{query}",
                          environ_base=TUNNEL, headers=TUNNEL_HEADERS)
        assert resp.status_code == 400, query


def test_lacrosse_admin_history_all_five_and_auth(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_lacrosse_history(dashboard)
    client = dashboard.app.test_client()
    path = "/api/history?node_id=lacrosse-backyard-rain&hours=24"
    assert client.get(path, environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS).status_code == 404
    assert client.get(path, environ_base=LAN).status_code == 401
    login(client)
    rain = client.get(path, environ_base=LAN)
    assert rain.status_code == 200
    row = rain.get_json()[-1]
    assert (row["rain_value"], row["rain_unit"]) == (2.54, "millimeters")
    assert b"fake-private" not in rain.data
    desk = client.get(
        "/api/history?node_id=lacrosse-jacob-desk&hours=24",
        environ_base=LAN)
    assert desk.status_code == 200
    assert desk.get_json() == []
    for hours, count in ((168, 168), (720, 120)):
        resp = client.get(
            f"/api/history?node_id=lacrosse-backyard-rain&hours={hours}",
            environ_base=LAN)
        assert resp.status_code == 200
        assert len(resp.get_json()) == count   
    for query in ("node_id=lacrosse-backyard-rain&hours=8",
                  "node_id=lacrosse-backyard-rain&hours=72",
                  "node_id=lacrosse-backyard-rain&hours=abc",
                  "node_id=indoor1&hours=72",
                  "node_id=indoor1&hours=abc"):

        resp = client.get(f"/api/history?{query}", environ_base=LAN)
        assert resp.status_code == 400, query


def test_current_history_metrics_public_trimmed_admin_battery(
        monkeypatch, tmp_path):
    from database import Database

    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_ecobee(dashboard)
    db = Database(dashboard.DB_PATH)
    db.insert_reading("indoor1", 21.0, 45.0, 3.7, "1.1.13",
                      location_id=2)
    db.close()
    client = dashboard.app.test_client()
    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS).get_json()["sensors"]
    desk = next(s for s in public if s["slug"] == "desk")
    assert "history_metrics" not in desk
    assert "history_metrics_by_range" not in desk
    assert "batt_v" not in desk
    assert "battery_percent" not in desk
    desk_metrics = client.get(
        "/api/view/history/metrics?location=desk",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS).get_json()
    assert desk_metrics["history_metrics"] == ["temp_c", "humidity"]
    assert desk_metrics["history_metrics_by_range"]["720"] == [
        "temp_c", "humidity"]
    kitchen = next(s for s in public if s["display_name"] == "Kitchen")
    kitchen_metrics = client.get(
        f"/api/view/history/metrics?location={kitchen['slug']}",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS).get_json()
    # Temperature-only ecobee remote: no Humidity selector.
    assert kitchen_metrics["history_metrics"] == ["temp_c"]
    public_history = client.get(
        "/api/view/history?location=desk&hours=24",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS).get_json()
    assert set(public_history[-1]) == {"ts", "temp_c", "humidity"}
    login(client)
    sensors = client.get(
        "/api/status", environ_base=LAN).get_json()["sensors"]
    desk = next(s for s in sensors if s["slug"] == "desk")
    assert "history_metrics" not in desk
    assert "history_metrics_by_range" not in desk
    desk_metrics = client.get(
        "/api/history/metrics?location=desk",
        environ_base=LAN).get_json()
    assert desk_metrics["history_metrics"] == [
        "temp_c", "humidity", "batt_v"]
    assert desk_metrics["history_metrics_by_range"]["720"] == [
        "temp_c", "humidity", "batt_v"]
    kitchen = next(s for s in sensors if s["display_name"] == "Kitchen")
    kitchen_metrics = client.get(
        f"/api/history/metrics?location={kitchen['slug']}",
        environ_base=LAN).get_json()
    assert kitchen_metrics["history_metrics"] == [
        "temp_c", "battery_percent"]
    admin_history = client.get(
        "/api/history?node_id=indoor1&hours=24",
        environ_base=LAN).get_json()
    assert admin_history[-1]["batt_v"] == 3.7


def test_history_metrics_endpoints_and_never_data_public_filter(
        monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    from database import Database
    from lacrosse import SENSORS, LaCrosseReading, LaCrosseSensor

    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    stale = datetime.now(timezone.utc) - timedelta(days=2)
    readings = {
        "back-porch-weather": (LaCrosseReading(
            stale, temp_c=10.0, humidity=50.0),),
        "backyard-rain": (LaCrosseReading(
            stale, rain_value=1.0, rain_unit="millimeters"),),
    }
    db = Database(dashboard.DB_PATH)
    db.record_lacrosse_sensors([
        LaCrosseSensor(x, f"fake-private-{x.key}", "Fake Model",
                       readings.get(x.key, ()))
        for x in SENSORS])
    db.close()
    client = dashboard.app.test_client()

    public = client.get("/api/view", environ_base=TUNNEL,
                        headers=TUNNEL_HEADERS).get_json()
    # Stale/bad data remains public; never-reporting Jacob Desk,
    # Kitchen Weather, and Backyard Fence do not. Rain is
    # admin-only even though it has reported.
    assert {x["slug"] for x in public["lacrosse_sensors"]} == {
        "lacrosse-back-porch-weather"}
    assert all("history_metrics" not in x
               for x in public["sensors"] + public["lacrosse_sensors"])

    stale_metrics = client.get(
        "/api/view/history/metrics"
        "?location=lacrosse-back-porch-weather",
        environ_base=TUNNEL, headers=TUNNEL_HEADERS)
    assert stale_metrics.status_code == 200
    assert stale_metrics.get_json()["history_metrics"] == []
    assert stale_metrics.get_json()["history_metrics_by_range"][
        "168"] == ["temp_c", "humidity"]
    for slug in ("lacrosse-jacob-desk", "lacrosse-backyard-rain",
                 "missing"):
        resp = client.get(
            f"/api/view/history/metrics?location={slug}",
            environ_base=TUNNEL, headers=TUNNEL_HEADERS)
        assert resp.status_code == 400, slug

    admin_path = "/api/history/metrics?location=lacrosse-jacob-desk"
    assert client.get(admin_path, environ_base=TUNNEL,
                      headers=TUNNEL_HEADERS).status_code == 404
    assert client.get(admin_path, environ_base=LAN).status_code == 401
    login(client)
    desk = client.get(admin_path, environ_base=LAN)
    assert desk.status_code == 200
    assert desk.get_json()["history_metrics_by_range"] == {
        "24": [], "168": [], "720": []}
    rain = client.get(
        "/api/history/metrics?location=lacrosse-backyard-rain",
        environ_base=LAN)
    assert rain.status_code == 200
    assert rain.get_json()["history_metrics_by_range"]["168"] == [
        "rain_value"]


def _seed_comparison_snapshots(dashboard):
    from datetime import datetime, timedelta, timezone

    from comparisons import COMPARISONS, ComparisonResult
    from database import Database
    from recommendation import ZoneAverage
    from seasonal import Decision

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    end = now.replace(minute=(now.minute // 5) * 5)
    db = Database(dashboard.DB_PATH)
    definition = COMPARISONS[0]
    # Three observed buckets and one deliberate gap: agreement,
    # disagreement, gap, disagreement. The gap must stay unknown
    # and break the disagreement into two periods.
    rows = [
        (15, "CLOSED", "CLOSED", 20.0, 21.0),
        (10, "CLOSED", "OPEN", 20.0, 22.0),
        (0, "CLOSED", "OPEN", 20.0, 23.0),
    ]
    for minutes_ago, baseline_state, candidate_state, base_out, cand_out in rows:
        result = ComparisonResult(
            definition=definition,
            baseline=Decision(baseline_state, None, ["baseline why"]),
            candidate=Decision(
                candidate_state,
                "warming" if candidate_state == "OPEN" else None,
                ["candidate why"]),
            baseline_indoor=ZoneAverage(19.0, 40.0, 5.0, 5, 2),
            baseline_outdoor=ZoneAverage(base_out, 30.0, 4.0, 0, 0),
            candidate_indoor=ZoneAverage(19.5, 42.0, 6.0, 6, 4),
            candidate_outdoor=ZoneAverage(cand_out, 35.0, 7.0, 2, 2),
        )
        assert db.record_comparison_snapshot(
            definition, result, end - timedelta(minutes=minutes_ago),
            "winter")
    db.close()
    return end


def test_comparisons_page_and_api_are_admin_only(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    for path in ("/comparisons", "/api/comparisons"):
        assert client.get(
            path, environ_base=TUNNEL,
            headers=TUNNEL_HEADERS).status_code == 404
    page = client.get("/comparisons", environ_base=LAN)
    assert page.status_code == 302
    assert page.headers["Location"].endswith("/login")
    assert client.get(
        "/api/comparisons", environ_base=LAN).status_code == 401


def test_comparisons_api_validation_and_code_definition_fallback(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    assert client.get(
        "/api/comparisons?hours=12", environ_base=LAN).status_code == 400
    assert client.get(
        "/api/comparisons?comparison=missing",
        environ_base=LAN).status_code == 404
    data = client.get("/api/comparisons", environ_base=LAN).get_json()
    assert data["definition"]["id"] == "current-vs-lacrosse-v1"
    assert data["definition"]["baseline_label"] == "Current"
    assert data["definition"]["candidate_label"] == "With La Crosse"
    assert data["latest"] is None
    assert data["summary"]["observed_buckets"] == 0
    assert data["summary"]["unknown_buckets"] == 288
    assert len(data["points"]) == 288


def test_comparisons_api_summary_gaps_and_disagreements(
        monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_comparison_snapshots(dashboard)
    client = dashboard.app.test_client()
    login(client)
    data = client.get(
        "/api/comparisons?hours=24", environ_base=LAN).get_json()
    assert data["latest"]["season"] == "winter"
    assert data["latest"]["baseline"]["state"] == "CLOSED"
    assert data["latest"]["baseline"]["outdoor"]["sensor_count"] == 0
    assert data["latest"]["candidate"]["state"] == "OPEN"
    assert data["latest"]["candidate"]["direction"] == "warming"
    assert data["latest"]["candidate"]["indoor"]["sensor_count"] == 6
    summary = data["summary"]
    assert summary["observed_buckets"] == 3
    assert summary["unknown_buckets"] == 285
    assert summary["agreement_buckets"] == 1
    assert summary["disagreement_buckets"] == 2
    assert summary["disagreement_minutes"] == 10
    assert summary["agreement_percent"] == 100.0 / 3
    assert summary["average_indoor_temp_diff_c"] == 0.5
    assert summary["average_outdoor_temp_diff_c"] == 2.0
    disagreements = data["disagreements"]
    assert disagreements["total"] == 2
    assert disagreements["returned"] == 2
    assert disagreements["truncated"] is False
    assert disagreements["periods"][0]["minutes"] == 5
    assert disagreements["periods"][0]["candidate_reasons"] == [
        "candidate why"]
    assert b"fake-private" not in client.get(
        "/api/comparisons", environ_base=LAN).data


def test_comparisons_api_downsamples_long_ranges(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    _seed_comparison_snapshots(dashboard)
    client = dashboard.app.test_client()
    login(client)
    week = client.get(
        "/api/comparisons?hours=168", environ_base=LAN).get_json()
    month = client.get(
        "/api/comparisons?hours=720", environ_base=LAN).get_json()
    assert week["chart_bucket_minutes"] == 30
    assert len(week["points"]) == 336
    assert week["summary"]["expected_buckets"] == 2016
    assert month["chart_bucket_minutes"] == 180
    assert len(month["points"]) == 240
    assert month["summary"]["expected_buckets"] == 8640
    assert sum(p["observed_buckets"] for p in month["points"]) == 3


def test_comparisons_page_template_and_nav_links(monkeypatch, tmp_path):
    dashboard = load_dashboard_with_db(monkeypatch, tmp_path)
    client = dashboard.app.test_client()
    login(client)
    page = client.get("/comparisons", environ_base=LAN)
    assert page.status_code == 200
    for text in (b"Comparisons", b"Latest snapshot",
                 b"Agreement in range", b"OPEN / CLOSED timeline",
                 b"Disagreement periods", b"1 DAY", b"7 DAY", b"30 DAY"):
        assert text in page.data
    template = " ".join(
        (PI_DIR / "templates/comparisons.html").read_text(
            encoding="utf-8").split())
    for token in ("static_url('style.css')",
                  "static_url('comparisons.js')",
                  "chart.js@4.4.1", 'id="comparisonGroups"',
                  'id="comparisonTimelineChart"',
                  'id="comparisonMetricChart"'):
        assert token in template
    for name in ("index.html", "settings.html"):
        nav = (PI_DIR / "templates" / name).read_text(encoding="utf-8")
        assert 'href="/comparisons"' in nav


def test_comparisons_javascript_wiring_is_bounded_and_escaped():
    script = " ".join(
        (PI_DIR / "static/comparisons.js").read_text(
            encoding="utf-8").split())
    for token in ("/api/comparisons", "comparisonGroupsSave",
                  "comparisonRangeToggle", "comparisonMetricToggle",
                  "baseline_open_fraction", "candidate_open_fraction",
                  "indoor_temp_diff_c", "outdoor_temp_diff_c",
                  "escapeHtml", "spanGaps: false",
                  "Official recommendation is Settings"):
        assert token in script
    assert "lacrosse_identities" not in script
    assert "DASHBOARD_PASSWORD" not in script

