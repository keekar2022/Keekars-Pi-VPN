# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import adguard, tailscale
from app.auth import current_user
from app.main import app

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def helper():
    spec = importlib.util.spec_from_file_location("pi_wg_helperd", ROOT / "deploy/pi-wg-helperd/helper.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _capture_helper_runs(helper, monkeypatch, stdout=b"{}", rc=0):
    calls = []

    async def fake(*args, input_data=None, timeout=None):
        calls.append(list(args))
        return rc, stdout, b"detail"
    monkeypatch.setattr(helper, "_run", fake)
    return calls


def test_helper_tailscale_commands_call_fixed_gateway_actions(helper, monkeypatch):
    calls = _capture_helper_runs(helper, monkeypatch, stdout=b'{"ips": ["100.1.1.1"]}')
    assert asyncio.run(helper.cmd_ts_info({})) == {"ips": ["100.1.1.1"]}
    asyncio.run(helper.cmd_ts_exit_node({"enabled": False}))
    asyncio.run(helper.cmd_ts_ping({"peer": "100.2.2.2"}))
    asyncio.run(helper.cmd_ts_netcheck({}))
    gateway = ["/usr/bin/python3", "/opt/pi-gateway/pi_gateway.py"]
    assert calls == [gateway + ["tailscale-info"], gateway + ["exit-node", "--state", "off"],
                     gateway + ["ping", "--peer", "100.2.2.2"], gateway + ["netcheck"]]


@pytest.mark.parametrize("request_data", [{"enabled": "yes"}, {}, {"enabled": 1}])
def test_helper_exit_node_requires_boolean(helper, monkeypatch, request_data):
    _capture_helper_runs(helper, monkeypatch)
    with pytest.raises(helper.HelperError):
        asyncio.run(helper.cmd_ts_exit_node(request_data))


@pytest.mark.parametrize("peer", ["-c", "100.2.2.2; reboot", "host", None, "8.8.8.8 --x"])
def test_helper_ping_rejects_non_ip_input(helper, monkeypatch, peer):
    calls = _capture_helper_runs(helper, monkeypatch)
    with pytest.raises(helper.HelperError):
        asyncio.run(helper.cmd_ts_ping({"peer": peer}))
    assert calls == []


def test_helper_reports_gateway_failure_without_raw_output(helper, monkeypatch):
    _capture_helper_runs(helper, monkeypatch, rc=1)
    with pytest.raises(helper.HelperError):
        asyncio.run(helper.cmd_ts_info({}))


@pytest.fixture
def client():
    app.dependency_overrides[current_user] = lambda: {"name": "test"}
    try:
        with TestClient(app, base_url="https://testserver") as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(current_user, None)


def test_tailscale_api_and_page(monkeypatch, client):
    calls = []

    async def fake_call(cmd, **params):
        calls.append((cmd, params))
        return {"ips": ["100.1.1.1"]} if cmd == "ts_info" else {"ok": True}
    monkeypatch.setattr(tailscale, "_call", fake_call)
    assert client.get("/api/tailscale/status").json() == {"ips": ["100.1.1.1"]}
    assert client.post("/api/tailscale/exit-node", json={"enabled": False}).status_code == 200
    assert client.post("/api/tailscale/ping", json={"peer": "100.2.2.2"}).json() == {"ok": True}
    assert client.post("/api/tailscale/netcheck").status_code == 200
    assert client.post("/api/tailscale/ping", json={"peer": "not-an-ip"}).status_code == 422
    assert ("ts_exit_node", {"enabled": False}) in calls
    page = client.get("/tailscale")
    assert page.status_code == 200 and "/static/tailscale.js" in page.text
    assert 'href="/tailscale"' in page.text and 'href="/adguard/"' in page.text


def test_tailscale_and_adguard_require_login():
    with TestClient(app, base_url="https://testserver") as anonymous:
        for path in ("/tailscale", "/api/tailscale/status", "/adguard/", "/adguard/control/status"):
            assert anonymous.get(path, follow_redirects=False).status_code == 303


def _mock_adguard(monkeypatch, handler):
    seen = []

    class Streaming(httpx.AsyncBaseTransport):
        # Unlike MockTransport, leaves the body unread, like a real upstream.
        async def handle_async_request(self, request):
            await request.aread()
            seen.append(request)
            response = handler(request)
            return httpx.Response(response.status_code, headers=response.headers,
                                  stream=httpx.ByteStream(response.content))
    monkeypatch.setattr(adguard, "_transport", Streaming)
    return seen


def test_adguard_proxy_rewrites_redirects_and_cookies(monkeypatch, client):
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "/login.html"})
        return httpx.Response(200, headers={"Set-Cookie": "agh_session=abc; Path=/; HttpOnly",
                                            "Content-Type": "application/json"}, json={"ok": True})
    seen = _mock_adguard(monkeypatch, handler)
    redirect = client.get("/adguard/", follow_redirects=False)
    assert redirect.status_code == 302 and redirect.headers["location"] == "/adguard/login.html"
    client.cookies.set("agh_session", "old")
    response = client.post("/adguard/control/login?x=1", json={"name": "a", "password": "b"})
    assert response.json() == {"ok": True}
    assert "Path=/adguard/" in response.headers["set-cookie"]
    forwarded = seen[-1]
    assert str(forwarded.url) == "http://127.0.0.1:30005/control/login?x=1"
    assert json.loads(forwarded.content) == {"name": "a", "password": "b"}
    assert forwarded.headers["cookie"] == "agh_session=old"
    assert "session=" not in forwarded.headers["cookie"].replace("agh_session=", "")
    assert forwarded.headers["x-forwarded-for"]


def test_adguard_proxy_stays_on_loopback_and_sets_relaxed_csp(monkeypatch, client):
    seen = _mock_adguard(monkeypatch, lambda r: httpx.Response(200, text="<html></html>",
                                                               headers={"Content-Type": "text/html"}))
    response = client.get("/adguard//evil.example/x")
    assert seen[-1].url.host == "127.0.0.1" and seen[-1].url.port == 30005
    csp = response.headers["content-security-policy"]
    assert "'unsafe-inline'" in csp and response.headers["x-frame-options"] == "DENY"
    assert "'unsafe-inline'" not in client.get("/tailscale").headers["content-security-policy"]


def test_adguard_proxy_bare_path_redirects_and_limits(monkeypatch, client):
    _mock_adguard(monkeypatch, lambda r: httpx.Response(200))
    assert client.get("/adguard", follow_redirects=False).headers["location"] == "/adguard/"
    assert client.request("TRACE", "/adguard/x").status_code == 405
    too_big = client.post("/adguard/control/x", content=b"x" * (adguard.MAX_BODY + 1))
    assert too_big.status_code == 413


def test_adguard_unreachable_returns_generic_502(monkeypatch, client):
    def boom(request):
        raise httpx.ConnectError("refused", request=request)
    _mock_adguard(monkeypatch, boom)
    response = client.get("/adguard/")
    assert response.status_code == 502 and "refused" not in response.text


def test_adguard_proxy_never_requests_encoding_client_did_not_ask_for(monkeypatch, client):
    seen = _mock_adguard(monkeypatch, lambda r: httpx.Response(200, text="ok", headers={"Date": "x"}))
    response = client.get("/adguard/x", headers={"Accept-Encoding": ""})
    assert seen[-1].headers["accept-encoding"] == "identity"
    assert response.headers.get_list("date") != ["x"]
    client.get("/adguard/x", headers={"Accept-Encoding": "gzip"})
    assert seen[-1].headers["accept-encoding"] == "gzip"


def test_one_shared_layout_for_every_page():
    css = Path("app/static/style.css").read_text()
    templates = Path("app/templates")
    assert "main { margin: 0; padding: 1.5rem; }" in css
    assert ".hint { font-size: 0.8rem; color: #64748b; }" in css
    assert ".wide" not in css
    for page in templates.glob("*.html"):
        html = page.read_text()
        if page.name != "base.html":
            assert '{% extends "base.html" %}' in html, page.name
            assert "<style" not in html and 'style="' not in html, page.name
        assert "main_attrs" not in html and "wide" not in html, page.name
