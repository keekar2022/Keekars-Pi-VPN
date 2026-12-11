# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import json

import pytest
from fastapi.testclient import TestClient

from app import monitor
from app.auth import current_user
from app.main import app


def test_absent_gateway_status_preserves_existing_dashboard(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "_GATEWAY_STATUS_PATH", tmp_path / "absent.json", raising=False)
    assert monitor._load_gateway_status() is None


def test_unsupported_banner_status_is_exposed_to_authenticated_clients(monkeypatch, tmp_path):
    path = tmp_path / "status.json"
    data = {"state": "unsupported",
            "message": "Container/Docker Run is not supported on this Pi; AdGuard was not installed.",
            "dns": "unchanged", "checked_at": "2026-12-11T00:00:00+00:00"}
    path.write_text(json.dumps(data))
    monkeypatch.setattr(monitor, "_GATEWAY_STATUS_PATH", path, raising=False)
    app.dependency_overrides[current_user] = lambda: {"name": "test"}
    try:
        with TestClient(app) as client:
            response = client.get("/api/monitor/stats")
        assert response.status_code == 200
        assert response.json()["gateway_status"] == data
    finally:
        app.dependency_overrides.pop(current_user, None)


def test_status_endpoint_remains_authenticated():
    with TestClient(app) as client:
        response = client.get("/api/monitor/stats", follow_redirects=False)
    assert response.status_code == 303


def test_malformed_status_is_reported_not_silently_healthy(monkeypatch, tmp_path, caplog):
    path = tmp_path / "status.json"
    path.write_text('{"state":"healthy","message":42}')
    monkeypatch.setattr(monitor, "_GATEWAY_STATUS_PATH", path, raising=False)
    result = monitor._load_gateway_status()
    assert result["state"] == "failed"
    assert "gateway_status_read_failed" in caplog.text


def test_oversized_status_is_rejected(monkeypatch, tmp_path, caplog):
    path = tmp_path / "status.json"
    path.write_text(" " * 16385)
    monkeypatch.setattr(monitor, "_GATEWAY_STATUS_PATH", path, raising=False)
    assert monitor._load_gateway_status()["state"] == "failed"
    assert "gateway_status_read_failed" in caplog.text


def test_gateway_addition_preserves_existing_rollback_alerts(monkeypatch, tmp_path):
    path = tmp_path / "rollback.json"
    alert = {"reason": "synthetic failed update", "packages_reverted": []}
    path.write_text(json.dumps(alert))
    monkeypatch.setattr(monitor, "_ROLLBACK_ALERT_PATH", path)
    assert monitor._load_rollback_alert() == alert


@pytest.mark.parametrize("field,value", [("state", []), ("dns", {})])
def test_invalid_status_field_types_do_not_break_monitoring(monkeypatch, tmp_path, field, value):
    path = tmp_path / "status.json"
    data = {"state": "healthy", "message": "test", "dns": "filtered",
            "checked_at": "2026-12-11T00:00:00+00:00"}
    data[field] = value
    path.write_text(json.dumps(data))
    monkeypatch.setattr(monitor, "_GATEWAY_STATUS_PATH", path)
    assert monitor._load_gateway_status()["state"] == "failed"
