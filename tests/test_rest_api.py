"""App API v1 over HTTP: device tokens, JSON errors, /meta."""

from __future__ import annotations

import datetime
import re

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest import api as rest_api


@pytest.fixture
def store(tmp_path) -> DeviceStore:
    return DeviceStore(tmp_path)


@pytest.fixture
def client(store) -> TestClient:
    return TestClient(build_app(store), raise_server_exceptions=False)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_meta_answers_a_paired_device(client, store) -> None:
    _, token = store.add("iPhone")
    r = client.get("/app/v1/meta", headers=auth(token))
    assert r.status_code == 200
    body = r.json()
    assert body["api"] == 1
    assert body["server"] and body["timezone"]
    assert body["today"] == datetime.date.today().isoformat()
    assert set(body) == {"api", "server", "timezone", "today", "config"}
    # 0.25: what the app takes from the config — the defaults when nothing is configured.
    cfg = body["config"]
    assert cfg["tabs"] == ["today", "tasks", "cards", "agents", "search"]
    assert cfg["work"] == {"namespace": "_work", "archive": ["archive"], "exclude": []}
    assert cfg["agents"] == {"namespace": "_agents", "write_prefix": "byAgent"}
    assert cfg["plans"] == {"tag": "_week_plan", "section_prefix": "_", "soon_days": 7}
    assert cfg["tasks"] == {"category_prefix": "_"}
    assert cfg["cards"] == {"deck_root": "byAgent/cards"}
    assert set(cfg["features"]) == {"plans", "now", "worklog", "soon"}


def test_the_bearer_scheme_is_case_insensitive(client, store) -> None:
    _, token = store.add("iPhone")
    assert client.get("/app/v1/meta", headers={"Authorization": f"bearer {token}"}).status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"Authorization": "Bearer kvali_not-a-real-token"},
    ],
)
def test_no_valid_token_means_401_in_the_error_shape(client, headers) -> None:
    r = client.get("/app/v1/meta", headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json() == {
        "error": {"code": "unauthorized", "message": "missing, unknown or revoked device token"}
    }


def test_a_revoked_device_gets_401(client, store) -> None:
    device, token = store.add("iPhone")
    assert client.get("/app/v1/meta", headers=auth(token)).status_code == 200
    store.revoke(device.id)
    assert client.get("/app/v1/meta", headers=auth(token)).status_code == 401


def test_the_mcp_token_is_not_a_device_token(client, monkeypatch) -> None:
    monkeypatch.setenv("LOGSEQ_MCP_HTTP_TOKEN", "agent-secret")
    assert client.get("/app/v1/meta", headers=auth("agent-secret")).status_code == 401


def test_without_a_token_even_unknown_paths_answer_401(client) -> None:
    """The token is checked before routing: a stranger cannot map the API."""
    for path in ("/app/v1/nope", "/mcp", "/", "/app/v1/pair"):
        assert client.get(path).status_code == 401


def test_unknown_paths_and_methods_answer_in_the_error_shape(client, store) -> None:
    _, token = store.add("iPhone")
    r = client.get("/app/v1/nope", headers=auth(token))
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"
    r = client.post("/app/v1/meta", headers=auth(token))
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "method_not_allowed"


def test_an_unexpected_failure_is_a_json_500_without_details(client, store, monkeypatch) -> None:
    _, token = store.add("iPhone")

    def boom():
        raise RuntimeError("secret internals")

    monkeypatch.setattr(rest_api, "server_version", boom)
    r = client.get("/app/v1/meta", headers=auth(token))
    assert r.status_code == 500
    assert r.json() == {"error": {"code": "internal_error", "message": "internal server error"}}


def test_a_request_updates_the_device_last_seen(client, store) -> None:
    device, token = store.add("iPhone")
    client.get("/app/v1/meta", headers=auth(token))
    assert store.get(device.id).last_seen_at is not None


def test_the_timezone_is_the_iana_name_from_tz(monkeypatch) -> None:
    monkeypatch.setenv("TZ", "America/Chicago")
    assert rest_api.server_timezone() == "America/Chicago"
    monkeypatch.setenv("TZ", ":Europe/Berlin")
    assert rest_api.server_timezone() == "Europe/Berlin"


@pytest.mark.parametrize("value", ["Not/AZone", "XYZ-9", ""])
def test_a_tz_that_is_not_a_zone_name_is_reported_as_an_offset(monkeypatch, value) -> None:
    """Set TZ rules the clock, so /etc/localtime's name would be a lie."""
    monkeypatch.setenv("TZ", value)
    assert re.fullmatch(r"UTC[+-]\d\d:\d\d", rest_api.server_timezone())


def test_websockets_are_refused_even_with_a_token(client, store) -> None:
    _, token = store.add("iPhone")
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/app/v1/meta", headers=auth(token)):
            pass
    assert exc.value.code == 1008
