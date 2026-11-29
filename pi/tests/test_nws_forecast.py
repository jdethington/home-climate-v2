"""Tests for the cached NWS forecast fetch (issue #52, module 3)."""
import pytest
import nws_forecast

@pytest.fixture(autouse=True)
def _reset_cache():
    nws_forecast._cache["temp_c"] = None
    nws_forecast._cache["fetched_at"] = 0.0
    yield
    nws_forecast._cache["temp_c"] = None
    nws_forecast._cache["fetched_at"] = 0.0

def test_cache_returns_same_value_without_refetch(monkeypatch):
    calls = []
    def fake_fetch():
        calls.append(1)
        return 20.0
    monkeypatch.setattr(nws_forecast, "fetch_forecast_temp_c", fake_fetch)
    assert nws_forecast.get_forecast_temp_c(now=0) == 20.0
    assert nws_forecast.get_forecast_temp_c(now=1800) == 20.0
    assert len(calls) == 1

def test_fetch_failure_returns_none_when_no_cache(monkeypatch):
    monkeypatch.setattr(nws_forecast, "fetch_forecast_temp_c", lambda: None)
    assert nws_forecast.get_forecast_temp_c(now=0) is None
