"""Pairing: `kvali pair`, `POST /app/v1/pair`, and revoke removing the node.

No test reaches the network: Tailscale is an httpx.MockTransport.
"""

from __future__ import annotations

import datetime
import io
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import segno
from starlette.testclient import TestClient

from mcp_server_logseq.config import ConfigError, load_config
from mcp_server_logseq.rest import DeviceStore, build_app
from mcp_server_logseq.rest import devices as devices_mod
from mcp_server_logseq.rest import tailscale
from mcp_server_logseq.rest.api import PairLimiter
from mcp_server_logseq.rest.cli import _local, main, public_url, Failed
from mcp_server_logseq.rest.devices import SCHEMA_VERSION, StateError, hash_token

URL = "https://server.example.ts.net"
TS_KEY = "tskey-" + "auth-kTEST1CNTRL-abc/def+ghi="  # split: not a real key, keeps secret scanners quiet
CLIENT_SECRET = "tskey-" + "client-kTEST2CNTRL-supersecret"  # split: not a real secret


class FakeTailscale:
    """Answers the Tailscale API calls `kvali` makes; records them."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.devices: list[dict] = []
        self.answers: dict[tuple[str, str], httpx.Response] = {}
        self.deleted: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = (request.method, request.url.path)
        if route in self.answers:
            return self.answers[route]
        if route == ("POST", "/api/v2/oauth/token"):
            return httpx.Response(200, json={"access_token": "ts-access", "token_type": "Bearer"})
        if route == ("POST", "/api/v2/tailnet/-/keys"):
            return httpx.Response(200, json={"id": "kTEST1CNTRL", "key": TS_KEY})
        if route == ("GET", "/api/v2/tailnet/-/devices"):
            return httpx.Response(200, json={"devices": self.devices})
        if request.method == "DELETE" and request.url.path.startswith("/api/v2/device/"):
            self.deleted.append(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200)
        if request.method == "DELETE" and request.url.path.startswith("/api/v2/tailnet/-/keys/"):
            return httpx.Response(200)
        return httpx.Response(404, json={"message": "no such route in the fake"})

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]


def _no_network(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError(f"unexpected Tailscale call: {request.method} {request.url}")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path) -> None:
    # A developer's .env, config or OAuth client must not leak into the tests.
    monkeypatch.setattr("mcp_server_logseq.rest.cli.load_dotenv", lambda: None)
    monkeypatch.setenv("LOGSEQ_MCP_CONFIG", str(tmp_path / "no-config.toml"))
    monkeypatch.delenv(tailscale.ENV_CLIENT_ID, raising=False)
    monkeypatch.delenv(tailscale.ENV_CLIENT_SECRET, raising=False)
    monkeypatch.setattr(tailscale, "TRANSPORT", httpx.MockTransport(_no_network))


@pytest.fixture
def fake(monkeypatch) -> FakeTailscale:
    fake = FakeTailscale()
    monkeypatch.setattr(tailscale, "TRANSPORT", httpx.MockTransport(fake))
    monkeypatch.setenv(tailscale.ENV_CLIENT_ID, "client-id")
    monkeypatch.setenv(tailscale.ENV_CLIENT_SECRET, CLIENT_SECRET)
    return fake


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "state"
    DeviceStore(path)  # the server created it
    return path


def config(tmp_path, monkeypatch, text: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("LOGSEQ_MCP_CONFIG", str(path))


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def pair(capsys, state, *extra: str) -> tuple[int, str, str]:
    return run(capsys, "--state-dir", str(state), "pair", "--name", "iPhone", *extra)


def link_of(out: str) -> str:
    return out.splitlines()[0]


def params(link: str) -> dict[str, str]:
    parts = urlsplit(link)
    assert (parts.scheme, parts.netloc) == ("kvali", "pair")
    return {k: v[0] for k, v in parse_qs(parts.query, strict_parsing=True).items()}


def pairings(state) -> list[dict]:
    conn = sqlite3.connect(state / "state.sqlite3")
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM pairings")]
    conn.close()
    return rows


# -- kvali pair ---------------------------------------------------------------


def test_pair_prints_the_link_with_url_code_and_key_encoded(capsys, state, fake) -> None:
    code, out, err = pair(capsys, state, "--url", URL)
    assert code == 0
    link = link_of(out)
    assert link.startswith("kvali://pair?v=1&url=https%3A%2F%2Fserver.example.ts.net&code=")
    assert "&key=" + "tskey-" + "auth-kTEST1CNTRL-abc%2Fdef%2Bghi%3D" in link
    p = params(link)
    assert set(p) == {"v", "url", "code", "key"}
    assert p["v"] == "1" and p["url"] == URL and p["key"] == TS_KEY
    assert len(p["code"]) >= 22  # 128 bits, url-safe base64
    assert p["code"] not in err and TS_KEY not in err


def test_pair_prints_a_qr_of_exactly_the_link(capsys, state, fake) -> None:
    _, out, _ = pair(capsys, state, "--url", URL)
    link = link_of(out)
    qr = io.StringIO()
    segno.make(link, error="m").terminal(out=qr, compact=True)
    assert out == f"{link}\n{qr.getvalue()}"
    assert "█" in qr.getvalue()


def test_pair_says_who_and_until_when_on_stderr(capsys, state, fake) -> None:
    _, _, err = pair(capsys, state, "--url", URL, "--ttl", "900")
    [row] = pairings(state)
    assert "'iPhone' (ios)" in err and URL in err
    assert f"valid until {_local(row['expires_at'])} local time" in err
    assert "secret" in err and "once" in err and "joins your tailnet" in err
    created = datetime.datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    expires = datetime.datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
    assert expires - created == datetime.timedelta(seconds=900)


def test_pair_asks_tailscale_for_a_one_time_tagged_key(capsys, state, fake, tmp_path, monkeypatch) -> None:
    config(tmp_path, monkeypatch, '[app]\npublic_url = "server.example.ts.net"\ntailscale_tag = "tag:phone"\n')
    assert pair(capsys, state, "--ttl", "300")[0] == 0
    assert fake.calls() == [("POST", "/api/v2/oauth/token"), ("POST", "/api/v2/tailnet/-/keys")]
    token_req, key_req = fake.requests
    assert parse_qs(token_req.content.decode()) == {
        "client_id": ["client-id"], "client_secret": [CLIENT_SECRET],
    }
    assert key_req.headers["authorization"] == "Bearer ts-access"
    assert json.loads(key_req.content) == {
        "capabilities": {
            "devices": {
                "create": {
                    "reusable": False, "ephemeral": False, "preauthorized": True,
                    "tags": ["tag:phone"],
                }
            }
        },
        "expirySeconds": 300,
        "description": "kvali pair",
    }
    assert pairings(state)[0]["ts_key_id"] == "kTEST1CNTRL"


def test_pair_stores_only_the_codes_hash(capsys, state, fake) -> None:
    _, out, _ = pair(capsys, state, "--url", URL)
    plain = params(link_of(out))["code"]
    [row] = pairings(state)
    assert row["code_hash"] == hash_token(plain)
    raw = (state / "state.sqlite3").read_bytes()
    assert plain.encode() not in raw and TS_KEY.encode() not in raw
    assert row["used_at"] is None and row["device_id"] is None and row["name"] == "iPhone"


def test_pair_no_key_skips_tailscale(capsys, state) -> None:
    """No OAuth env needed, no call made (the autouse transport fails on any)."""
    code, out, err = pair(capsys, state, "--url", URL, "--no-key")
    assert code == 0
    p = params(link_of(out))
    assert set(p) == {"v", "url", "code"}
    assert "joins your tailnet" not in err
    assert pairings(state)[0]["ts_key_id"] is None


@pytest.mark.parametrize(
    "given, expected",
    [
        ("server.example.ts.net", URL),
        ("https://Server.Example.ts.net/", URL),
        ("  https://server.example.ts.net  ", URL),
        ("server.example.ts.net:8443", "https://server.example.ts.net:8443"),
    ],
)
def test_public_urls_are_normalised(given, expected) -> None:
    assert public_url(given) == expected


@pytest.mark.parametrize(
    "given",
    ["http://server.example.ts.net", "https://server.example.ts.net/app/v1",
     "https://server.example.ts.net/?x=1", "https://user@server.example.ts.net",
     "https://", "https://server.example.ts.net:99999"],
)
def test_bad_public_urls_are_refused(given) -> None:
    with pytest.raises(Failed):
        public_url(given)


def test_the_url_comes_from_the_config_and_the_flag_wins(capsys, state, tmp_path, monkeypatch) -> None:
    config(tmp_path, monkeypatch, '[app]\npublic_url = "https://cfg.example.ts.net"\n')
    assert params(link_of(pair(capsys, state, "--no-key")[1]))["url"] == "https://cfg.example.ts.net"
    out = pair(capsys, state, "--no-key", "--url", URL)[1]
    assert params(link_of(out))["url"] == URL


def test_pair_without_a_url_fails_clearly(capsys, state) -> None:
    code, out, err = pair(capsys, state, "--no-key")
    assert code == 1 and out == ""
    assert "no public URL" in err and "--url" in err and "public_url" in err
    assert pairings(state) == []


def test_pair_without_an_oauth_client_gives_a_keyless_link_and_says_why(capsys, state) -> None:
    """No OAuth env: no Tailscale call (the autouse transport fails on any), no key."""
    code, out, err = pair(capsys, state, "--url", "https://kvali.example.com")
    assert code == 0
    assert set(params(link_of(out))) == {"v", "url", "code"}
    assert params(link_of(out))["url"] == "https://kvali.example.com"
    assert tailscale.ENV_CLIENT_ID in err and tailscale.ENV_CLIENT_SECRET in err
    assert "reaches https://kvali.example.com by itself" in err
    assert "publicly trusted certificate" in err and "Tailscale app" not in err
    assert "joins your tailnet" not in err
    [row] = pairings(state)
    assert row["ts_key_id"] is None


def test_a_tailnet_url_without_an_oauth_client_fails_as_before(capsys, state) -> None:
    """Most likely a shell without the variables: no link the phone can't use."""
    code, out, err = pair(capsys, state, "--url", URL)
    assert code == 1 and out == ""
    assert tailscale.ENV_CLIENT_ID in err and tailscale.ENV_CLIENT_SECRET in err
    assert "--no-key" in err
    assert pairings(state) == []


def test_no_key_by_choice_says_nothing_about_a_client(capsys, state) -> None:
    code, _, err = pair(capsys, state, "--url", URL, "--no-key")
    assert code == 0 and tailscale.ENV_CLIENT_ID not in err


@pytest.mark.parametrize("which", ["id", "secret"])
def test_half_an_oauth_client_is_an_error(capsys, state, monkeypatch, which) -> None:
    var = tailscale.ENV_CLIENT_ID if which == "id" else tailscale.ENV_CLIENT_SECRET
    monkeypatch.setenv(var, "set")
    code, out, err = pair(capsys, state, "--url", URL)
    assert code == 1 and out == ""
    assert "only one of" in err and "set both" in err
    assert pairings(state) == []
    # --no-key asks for no key at all: the half-set client doesn't matter.
    assert pair(capsys, state, "--url", URL, "--no-key")[0] == 0


@pytest.mark.parametrize(
    "route, answer, expect",
    [
        (("POST", "/api/v2/oauth/token"), httpx.Response(401, json={"message": "invalid client"}),
         ["getting an OAuth token", "HTTP 401", "invalid client", "KVALI_TS_CLIENT_SECRET"]),
        (("POST", "/api/v2/oauth/token"), httpx.Response(200, json={"token_type": "Bearer"}),
         ["no access_token"]),
        (("POST", "/api/v2/tailnet/-/keys"),
         httpx.Response(403, json={"message": "calling actor does not have enough permissions"}),
         ["creating an auth key", "HTTP 403", "enough permissions", "auth_keys", "tag:kvali-app"]),
        (("POST", "/api/v2/tailnet/-/keys"), httpx.Response(200, json={"id": "k1"}), ["has no key"]),
        (("POST", "/api/v2/tailnet/-/keys"), httpx.Response(200, text="<html>"), ["not JSON"]),
        (("POST", "/api/v2/tailnet/-/keys"), httpx.Response(502, text="bad gateway"), ["HTTP 502"]),
    ],
)
def test_tailscale_failures_are_readable_and_store_nothing(
    capsys, state, fake, route, answer, expect
) -> None:
    fake.answers[route] = answer
    code, out, err = pair(capsys, state, "--url", URL)
    assert code == 1 and out == ""
    for text in expect:
        assert text in err
    assert CLIENT_SECRET not in err
    assert pairings(state) == []


def test_an_unreachable_tailscale_is_readable(capsys, state, fake, monkeypatch) -> None:
    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(tailscale, "TRANSPORT", httpx.MockTransport(down))
    code, _, err = pair(capsys, state, "--url", URL)
    assert code == 1 and "cannot reach the Tailscale API" in err


@pytest.mark.parametrize(
    "extra, message",
    [(["--ttl", "59"], "--ttl"), (["--ttl", "3601"], "--ttl"), (["--platform", " "], "platform")],
)
def test_pair_checks_its_arguments_before_calling_tailscale(capsys, state, fake, extra, message) -> None:
    code, out, err = pair(capsys, state, "--url", URL, *extra)
    assert code == 1 and out == "" and message in err
    assert fake.requests == []


def test_pair_refuses_a_missing_state_file(capsys, tmp_path) -> None:
    code, out, err = run(
        capsys, "--state-dir", str(tmp_path / "wrong"), "pair", "--name", "iPhone",
        "--no-key", "--url", URL,
    )
    assert code == 1 and out == "" and "no state file" in err
    assert not (tmp_path / "wrong").exists()


def test_an_invalid_tag_in_the_config_is_refused(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[app]\ntailscale_tag = "kvali-app"\n')
    with pytest.raises(ConfigError):
        load_config(path)
    assert load_config(None).app.tailscale_tag == "tag:kvali-app"


# -- the store ----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)

    def __call__(self) -> datetime.datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> DeviceStore:
    return DeviceStore(tmp_path / "s", clock=clock)


def test_redeeming_makes_an_owner_device_and_marks_the_code_used(store) -> None:
    pairing, code = store.add_pairing("  my  iPhone ", "iOS", ttl=600)
    assert pairing.name == "my iPhone" and pairing.platform == "ios"
    device, token = store.redeem_pairing(code, tailnet_ip="100.64.0.7")
    assert (device.name, device.role, device.platform) == ("my iPhone", "owner", "ios")
    assert store.authenticate(token).id == device.id
    used = store.pairing_for_device(device.id)
    assert used.id == pairing.id and used.used_at and used.tailnet_ip == "100.64.0.7"
    assert store.redeem_pairing(code) is None


def test_add_pairing_checks_name_platform_and_ttl(store) -> None:
    for kwargs in ({"name": ""}, {"name": "x" * 65}, {"name": "a", "platform": ""},
                   {"name": "a", "ttl": 10}, {"name": "a", "ttl": 99999}):
        with pytest.raises(StateError):
            store.add_pairing(**kwargs)


def test_a_code_lost_to_another_exchange_rolls_the_device_back(store, monkeypatch) -> None:
    """The UPDATE … WHERE used_at IS NULL guard: if the row was used between
    the read and the update, no device is left behind."""
    _, code = store.add_pairing("iPhone")
    insert = store._insert_device

    def racing(conn, *args):
        result = insert(conn, *args)
        conn.execute("UPDATE pairings SET used_at = 'someone else'")
        return result

    monkeypatch.setattr(store, "_insert_device", racing)
    assert store.redeem_pairing(code) is None
    assert store.list() == []


def test_concurrent_redeems_of_one_code_make_one_device(store) -> None:
    _, code = store.add_pairing("iPhone")
    barrier = threading.Barrier(8)

    def go(_):
        barrier.wait()
        return store.redeem_pairing(code)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(go, range(8)))
    assert sum(r is not None for r in results) == 1
    assert len(store.list()) == 1


def test_a_state_file_from_step_4_gains_pairings_without_a_version_bump(tmp_path, monkeypatch) -> None:
    """Pairings are additive: the file keeps schema version 1, and a server
    from before pairing (which knows only the `writes` table) still opens it."""
    before = tuple(s for s in devices_mod._ADDITIVE if "pairings" not in s)
    with monkeypatch.context() as m:
        m.setattr(devices_mod, "_ADDITIVE", before)
        old = DeviceStore(tmp_path)
        device, token = old.add("old phone")
    store = DeviceStore(tmp_path)  # this server: adds the table in place
    _, code = store.add_pairing("iPhone")
    paired, paired_token = store.redeem_pairing(code, tailnet_ip="100.64.0.9")
    conn = sqlite3.connect(tmp_path / "state.sqlite3")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1
    conn.close()
    with monkeypatch.context() as m:  # rolled back to the older server
        m.setattr(devices_mod, "_ADDITIVE", before)
        old = DeviceStore(tmp_path)
        assert old.authenticate(token).id == device.id
        assert old.authenticate(paired_token).id == paired.id
        old.record_write(paired.id, "POST /journal", None, 201)
    assert DeviceStore(tmp_path).pairing_for_device(paired.id).tailnet_ip == "100.64.0.9"


# -- POST /app/v1/pair ----------------------------------------------------------


class Ticks:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def ticks() -> Ticks:
    return Ticks()


@pytest.fixture
def api(store, ticks) -> TestClient:
    app = build_app(store, pair_limiter=PairLimiter(clock=ticks))
    return TestClient(app, raise_server_exceptions=False)


INVALID = {"error": {"code": "pair_code_invalid", "message": "pairing code is invalid, expired or already used"}}


def test_a_code_buys_a_token_that_works_on_the_other_routes(api, store) -> None:
    _, code = store.add_pairing("iPhone")
    r = api.post("/app/v1/pair", json={"code": code})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"token", "device"}
    assert body["token"].startswith("kvali_")
    device = body["device"]
    assert set(device) == {"id", "name", "role", "platform"}
    assert (device["name"], device["role"], device["platform"]) == ("iPhone", "owner", "ios")
    meta = api.get("/app/v1/meta", headers={"Authorization": f"Bearer {body['token']}"})
    assert meta.status_code == 200
    assert store.get(device["id"]).last_seen_at is not None


def test_the_app_may_name_its_platform_and_tailnet_address(api, store) -> None:
    _, code = store.add_pairing("iPad")
    r = api.post(
        "/app/v1/pair",
        json={"code": code, "platform": "iPadOS", "tailnet_ip": "FD7A:115C:A1E0:0:0:0:0:1"},
    )
    assert r.status_code == 201 and r.json()["device"]["platform"] == "ipados"
    assert store.pairing_for_device(r.json()["device"]["id"]).tailnet_ip == "fd7a:115c:a1e0::1"


def test_a_used_code_answers_410(api, store) -> None:
    _, code = store.add_pairing("iPhone")
    assert api.post("/app/v1/pair", json={"code": code}).status_code == 201
    r = api.post("/app/v1/pair", json={"code": code})
    assert r.status_code == 410 and r.json() == INVALID
    assert len(store.list()) == 1


def test_an_expired_code_answers_410(api, store, clock) -> None:
    _, code = store.add_pairing("iPhone", ttl=60)
    clock.now += datetime.timedelta(seconds=60)
    r = api.post("/app/v1/pair", json={"code": code})
    assert r.status_code == 410 and r.json() == INVALID
    assert store.list() == []


@pytest.mark.parametrize("code", ["wrong", "", "x" * 1000])
def test_a_wrong_code_answers_410(api, store, code) -> None:
    store.add_pairing("iPhone")
    r = api.post("/app/v1/pair", json={"code": code})
    assert r.status_code == 410 and r.json() == INVALID


def test_two_exchanges_at_once_make_exactly_one_device(api, store) -> None:
    _, code = store.add_pairing("iPhone")
    barrier = threading.Barrier(6)

    def go(_):
        barrier.wait()
        return api.post("/app/v1/pair", json={"code": code}).status_code

    with ThreadPoolExecutor(6) as pool:
        statuses = sorted(pool.map(go, range(6)))
    assert statuses == [201, 410, 410, 410, 410, 410]
    assert len(store.list()) == 1


def test_after_ten_failures_failed_attempts_answer_429_until_the_window_passes(api, ticks) -> None:
    for _ in range(10):
        assert api.post("/app/v1/pair", json={"code": "guess"}).status_code == 410
        ticks.now += 1
    r = api.post("/app/v1/pair", json={"code": "guess"})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert r.headers["retry-after"] == "590"
    for _ in range(50):  # a flood while blocked does not extend the block
        assert api.post("/app/v1/pair", json={"code": "guess"}).status_code == 429
    ticks.now += 589
    r = api.post("/app/v1/pair", json={"code": "guess"})
    assert r.status_code == 429 and r.headers["retry-after"] == "1"
    ticks.now += 1  # the first failure leaves the window
    assert api.post("/app/v1/pair", json={"code": "guess"}).status_code == 410


def test_a_junk_code_flood_cannot_lock_the_owner_out(api, store, ticks) -> None:
    """The code is checked before the limiter: a valid one always works."""
    for _ in range(30):
        api.post("/app/v1/pair", json={"code": "guess"})
    assert api.post("/app/v1/pair", json={"code": "guess"}).status_code == 429
    _, code = store.add_pairing("iPhone")
    r = api.post("/app/v1/pair", json={"code": code})
    assert r.status_code == 201
    # and a used code, while blocked, is just another failure
    assert api.post("/app/v1/pair", json={"code": code}).status_code == 429


def test_a_tailnet_ip_held_by_an_active_device_is_refused_and_the_code_kept(api, store) -> None:
    _, first = store.add_pairing("iPhone")
    holder = api.post("/app/v1/pair", json={"code": first, "tailnet_ip": "fd7a:115c:a1e0::7"})
    assert holder.status_code == 201
    _, code = store.add_pairing("iPad")
    r = api.post(
        "/app/v1/pair", json={"code": code, "tailnet_ip": "FD7A:115C:A1E0:0000:0000:0000:0000:0007"}
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "tailnet_ip_taken"
    assert len(store.list()) == 1
    assert api.app.state.pair_limiter.retry_after() is None and not api.app.state.pair_limiter._failures
    # the code was not used up: it works once the holder is revoked
    store.revoke(holder.json()["device"]["id"])
    r = api.post("/app/v1/pair", json={"code": code, "tailnet_ip": "fd7a:115c:a1e0::7"})
    assert r.status_code == 201


def test_a_free_tailnet_ip_or_none_pairs_fine(api, store) -> None:
    _, first = store.add_pairing("iPhone")
    assert api.post("/app/v1/pair", json={"code": first, "tailnet_ip": "100.64.0.7"}).status_code == 201
    _, code = store.add_pairing("iPad")
    assert api.post("/app/v1/pair", json={"code": code, "tailnet_ip": "100.64.0.8"}).status_code == 201
    _, code = store.add_pairing("Mac")
    assert api.post("/app/v1/pair", json={"code": code}).status_code == 201


def test_a_wrong_code_with_a_taken_ip_is_just_a_wrong_code(api, store) -> None:
    """Who holds an address is only told to a caller with a valid code."""
    _, first = store.add_pairing("iPhone")
    api.post("/app/v1/pair", json={"code": first, "tailnet_ip": "100.64.0.7"})
    r = api.post("/app/v1/pair", json={"code": "guess", "tailnet_ip": "100.64.0.7"})
    assert r.status_code == 410 and r.json() == INVALID


def test_the_pair_body_is_capped_at_1_kib_without_using_the_code(api, store) -> None:
    _, code = store.add_pairing("iPhone")
    body = json.dumps({"code": code}).encode()
    padded = body[:-1] + b" " * (1025 - len(body)) + b"}"
    assert len(padded) == 1025
    r = api.post("/app/v1/pair", content=padded)
    assert r.status_code == 400 and "1024" in r.json()["error"]["message"]
    fits = body[:-1] + b" " * (1024 - len(body)) + b"}"
    assert api.post("/app/v1/pair", content=fits).status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {"code": "c", "tailnet_ip": "not-an-ip"},
        {"code": "c", "tailnet_ip": "100.64.0.300"},
        {"code": "c", "tailnet_ip": 7},
        {"code": "c", "platform": ""},
        {"code": "c", "platform": 1},
        {"code": 123},
        {},
        {"code": "c", "device_name": "x"},
    ],
)
def test_bad_bodies_are_400_and_do_not_use_the_code(api, store, body) -> None:
    _, code = store.add_pairing("iPhone")
    if body.get("code") == "c":
        body = {**body, "code": code}
    r = api.post("/app/v1/pair", json=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    assert api.post("/app/v1/pair", json={"code": code}).status_code == 201


def test_bodies_that_are_not_json_objects_are_400(api) -> None:
    assert api.post("/app/v1/pair", content=b"[1]").status_code == 400
    assert api.post("/app/v1/pair", content=b"nope").status_code == 400
    assert api.post("/app/v1/pair", content=b"x" * 2000).status_code == 400


def test_only_post_pair_skips_the_token_check(api, store) -> None:
    assert api.get("/app/v1/pair").status_code == 401
    assert api.post("/app/v1/pair/").status_code == 401
    _, token = store.add("iPhone")
    assert api.get("/app/v1/pair", headers={"Authorization": f"Bearer {token}"}).status_code == 405


# -- kvali devices revoke --------------------------------------------------------


def paired_device(state, tailnet_ip="100.64.0.7"):
    store = DeviceStore(state)
    _, code = store.add_pairing("iPhone")
    return store, *store.redeem_pairing(code, tailnet_ip=tailnet_ip)


def node(node_id, ip, tags, name=None) -> dict:
    return {
        "id": f"legacy-{node_id}", "nodeId": node_id, "name": name or f"{node_id}.example.ts.net",
        "addresses": [ip, "fd7a:115c:a1e0::99"], **({"tags": tags} if tags is not None else {}),
    }


def test_revoke_removes_only_the_tagged_node_with_that_address(capsys, state, fake) -> None:
    store, device, token = paired_device(state)
    fake.devices = [
        node("nOTHERTAG", "100.64.0.7", ["tag:server"]),
        node("nUNTAGGED", "100.64.0.7", None),
        node("nOTHERIP", "100.64.0.8", ["tag:kvali-app"]),
        node("nPHONE", "100.64.0.7", ["tag:kvali-app"], name="iphone.example.ts.net"),
    ]
    code, out, err = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 0
    assert store.authenticate(token) is None
    assert fake.deleted == ["nPHONE"]
    assert "Revoked" in out and "Removed its tailnet node iphone.example.ts.net" in out
    assert fake.calls()[-1] == ("DELETE", "/api/v2/device/nPHONE")


def test_revoke_uses_the_configured_tag(capsys, state, fake, tmp_path, monkeypatch) -> None:
    config(tmp_path, monkeypatch, '[app]\ntailscale_tag = "tag:phone"\n')
    _, device, _ = paired_device(state)
    fake.devices = [node("nA", "100.64.0.7", ["tag:kvali-app"]), node("nB", "100.64.0.7", ["tag:phone"])]
    assert run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)[0] == 0
    assert fake.deleted == ["nB"]


def test_revoke_when_the_node_is_gone_touches_nothing(capsys, state, fake) -> None:
    _, device, _ = paired_device(state)
    fake.devices = [node("nOTHER", "100.64.0.8", ["tag:kvali-app"])]
    code, out, _ = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 0 and fake.deleted == [] and "already removed" in out


def test_revoke_refuses_to_choose_between_two_matching_nodes(capsys, state, fake) -> None:
    store, device, token = paired_device(state)
    fake.devices = [node("nA", "100.64.0.7", ["tag:kvali-app"]), node("nB", "100.64.0.7", ["tag:kvali-app"])]
    code, out, err = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 1 and fake.deleted == []
    assert store.authenticate(token) is None and "Revoked" in out
    assert "removed none" in err and "admin console" in err


def test_revoke_without_an_oauth_client_prints_the_manual_hint(capsys, state) -> None:
    store, device, token = paired_device(state)
    code, out, _ = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 0 and store.authenticate(token) is None
    assert "admin console" in out and tailscale.ENV_CLIENT_ID in out


def test_revoke_of_a_keyed_pairing_without_an_address_prints_the_manual_hint(
    capsys, state, fake
) -> None:
    """The app joined with a key but did not send its address: a node exists somewhere."""
    store = DeviceStore(state)
    _, code = store.add_pairing("iPhone", ts_key_id="k123")
    device, token = store.redeem_pairing(code, tailnet_ip=None)
    code, out, _ = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 0 and store.authenticate(token) is None
    assert "admin console" in out and "address is unknown" in out
    assert fake.requests == []


@pytest.mark.parametrize("how", ["paired without a key", "added by hand"])
def test_revoke_of_a_device_without_a_node_says_nothing_about_tailscale(
    capsys, state, fake, how
) -> None:
    if how == "added by hand":
        store = DeviceStore(state)
        device, token = store.add("iPhone")
    else:
        store, device, token = paired_device(state, tailnet_ip=None)
    code, out, err = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 0 and store.authenticate(token) is None
    assert "Revoked" in out
    assert "tailnet" not in out + err and "admin console" not in out + err
    assert fake.requests == []


@pytest.mark.parametrize(
    "route, answer",
    [
        (("POST", "/api/v2/oauth/token"), httpx.Response(401, json={"message": "invalid client"})),
        (("GET", "/api/v2/tailnet/-/devices"), httpx.Response(500, json={"message": "oops"})),
        (("GET", "/api/v2/tailnet/-/devices"), httpx.Response(200, json={"nodes": []})),
    ],
)
def test_revoke_still_revokes_when_tailscale_fails(capsys, state, fake, route, answer) -> None:
    store, device, token = paired_device(state)
    fake.devices = [node("nPHONE", "100.64.0.7", ["tag:kvali-app"])]
    fake.answers[route] = answer
    code, out, err = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 1
    assert store.authenticate(token) is None and store.get(device.id).revoked
    assert "Revoked" in out
    assert "the token is revoked, but its tailnet node was not removed" in err
    assert "admin console" in err and CLIENT_SECRET not in err + out
    assert fake.deleted == []


def test_revoke_still_revokes_when_the_delete_fails(capsys, state, fake) -> None:
    store, device, token = paired_device(state)
    fake.devices = [node("nPHONE", "100.64.0.7", ["tag:kvali-app"])]
    fake.answers[("DELETE", "/api/v2/device/nPHONE")] = httpx.Response(
        403, json={"message": "forbidden"}
    )
    code, _, err = run(capsys, "--state-dir", str(state), "devices", "revoke", device.id)
    assert code == 1 and store.authenticate(token) is None
    assert "removing the node" in err and "devices:core" in err


def test_revoke_leaves_a_node_that_another_active_device_was_paired_from(capsys, state, fake) -> None:
    """Re-pairing a phone after a revoke gives a new device on the same
    address; revoking the old one again must not take the new one's node."""
    store, old, _ = paired_device(state)
    store.revoke(old.id)
    _, code = store.add_pairing("iPhone again")
    new, new_token = store.redeem_pairing(code, tailnet_ip="100.64.0.7")
    fake.devices = [node("nPHONE", "100.64.0.7", ["tag:kvali-app"])]
    code, out, _ = run(capsys, "--state-dir", str(state), "devices", "revoke", old.id)
    assert code == 0
    assert "left alone" in out and new.id in out and "iPhone again" in out
    assert fake.requests == [] and store.authenticate(new_token).id == new.id


def test_revoke_leaves_a_node_two_active_devices_share(capsys, state, fake) -> None:
    """Older state files may hold two active devices on one address."""
    store, a, a_token = paired_device(state)
    _, code = store.add_pairing("iPad")
    b, _ = store.redeem_pairing(code)
    conn = sqlite3.connect(state / "state.sqlite3")
    conn.execute("UPDATE pairings SET tailnet_ip = '100.64.0.7' WHERE device_id = ?", (b.id,))
    conn.commit()
    conn.close()
    fake.devices = [node("nPHONE", "100.64.0.7", ["tag:kvali-app"])]
    code, out, _ = run(capsys, "--state-dir", str(state), "devices", "revoke", a.id)
    assert code == 0 and store.authenticate(a_token) is None
    assert "left alone" in out and b.id in out and fake.deleted == []


def test_revoke_removes_the_node_when_the_other_holder_is_revoked(capsys, state, fake) -> None:
    store, old, _ = paired_device(state)
    store.revoke(old.id)
    _, code = store.add_pairing("iPhone again")
    new, _ = store.redeem_pairing(code, tailnet_ip="100.64.0.7")
    fake.devices = [node("nPHONE", "100.64.0.7", ["tag:kvali-app"])]
    assert run(capsys, "--state-dir", str(state), "devices", "revoke", new.id)[0] == 0
    assert fake.deleted == ["nPHONE"]


@pytest.mark.parametrize("delete_answer", [httpx.Response(200), httpx.Response(500)])
def test_a_minted_key_is_deleted_when_the_pairing_cannot_be_stored(
    capsys, state, fake, monkeypatch, delete_answer
) -> None:
    def broken(self, *args, **kwargs):
        raise StateError("disk full")

    monkeypatch.setattr(DeviceStore, "add_pairing", broken)
    fake.answers[("DELETE", "/api/v2/tailnet/-/keys/kTEST1CNTRL")] = delete_answer
    code, out, err = pair(capsys, state, "--url", URL)
    assert code == 1 and out == "" and "disk full" in err
    assert fake.calls()[-1] == ("DELETE", "/api/v2/tailnet/-/keys/kTEST1CNTRL")
    assert TS_KEY not in err
