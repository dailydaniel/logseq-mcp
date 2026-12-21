"""`kvali init`: the setup wizard, with Logseq, the commands and the clock faked."""

from __future__ import annotations

import io
import json
import plistlib
import stat
import subprocess
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from dotenv import dotenv_values

from mcp_server_logseq.config import load_config
from mcp_server_logseq.rest import tailscale, wizard
from mcp_server_logseq.rest.cli import main

TOKEN = "logseq-secret-token"
TS = "/usr/local/bin/tailscale"
HOST = "mac.example-tailnet.ts.net"
ENV_NAMES = (
    "LOGSEQ_API_URL", "LOGSEQ_API_TOKEN", "LOGSEQ_MCP_HTTP_TOKEN", "LOGSEQ_MCP_TRANSPORT",
    "LOGSEQ_MCP_HOST", "LOGSEQ_MCP_PORT", "LOGSEQ_MCP_APP_HOST", "LOGSEQ_MCP_APP_PORT",
    "LOGSEQ_MCP_CONFIG", "LOGSEQ_MCP_STATE_DIR", "XDG_CONFIG_HOME",
    tailscale.ENV_CLIENT_ID, tailscale.ENV_CLIENT_SECRET,
)


class World:
    """Logseq, the App API and the system's commands, as the wizard sees them."""

    def __init__(self, tmp_path: Path) -> None:
        self.graph_dir = tmp_path / "graph"
        self.graph_dir.mkdir()
        self.graph: object = {
            "url": f"logseq_local_{self.graph_dir}", "name": "graph", "path": str(self.graph_dir),
        }
        self.tokens = {TOKEN}
        self.logseq_down = False
        self.app_api_up = False  # until a service starts it
        self.server_breaks = False
        self.commands: list[list[str]] = []
        # argv prefix → [(returncode, stdout), ...]; the last answer repeats
        self.answers: dict[tuple[str, ...], list[tuple[int, str]]] = {
            ("launchctl", "print"): [(113, "")],
        }
        self.programs = {"rg": "/opt/homebrew/bin/rg"}
        self.config = tmp_path / "cfg" / "config.toml"
        self.env = tmp_path / "cfg" / "env"
        self.state = tmp_path / "state"
        self.home = tmp_path / "home"
        self.program = tmp_path / "tools" / "logseq-mcp" / "bin" / "mcp-server-logseq"

    def http(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api":
            if self.logseq_down:
                raise httpx.ConnectError("refused", request=request)
            auth = request.headers.get("authorization", "")
            if auth.removeprefix("Bearer ") not in self.tokens:
                return httpx.Response(401, text="Unauthorized")
            assert json.loads(request.content)["method"] == "logseq.App.getCurrentGraph"
            return httpx.Response(200, json=self.graph)
        if request.url.path == "/app/v1/meta":
            if not self.app_api_up:
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(401, json={"error": "unauthorized"})
        raise AssertionError(f"unexpected request {request.url}")

    def run(self, argv, **kwargs) -> subprocess.CompletedProcess:
        self.commands.append(list(argv))
        if argv[:2] in (["launchctl", "bootstrap"], ["systemctl", "--user"]) and argv[2:3] != ["is-active"]:
            self.app_api_up = not self.server_breaks
        for prefix, answers in self.answers.items():
            if tuple(argv[: len(prefix)]) == prefix:
                code, out = answers.pop(0) if len(answers) > 1 else answers[0]
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def ran(self, *prefix: str) -> list[list[str]]:
        return [c for c in self.commands if tuple(c[: len(prefix)]) == prefix]

    def tailscale(self, serve: Optional[dict], running: bool = True, https: bool = True) -> None:
        self.programs["tailscale"] = TS
        status = {"BackendState": "Running" if running else "Stopped", "Self": {"DNSName": HOST + "."}}
        if https:
            status["CertDomains"] = [HOST]
        self.answers[(TS, "status", "--json")] = [(0, json.dumps(status))]
        self.answers[(TS, "serve", "status", "--json")] = (
            [(1, "")] if serve is None else [(0, json.dumps(serve))]
        )


def _no_network(request: httpx.Request) -> httpx.Response:  # pragma: no cover
    raise AssertionError(f"unexpected request {request.url}")


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    w = World(tmp_path)
    monkeypatch.setattr(wizard, "TRANSPORT", httpx.MockTransport(w.http))
    monkeypatch.setattr(wizard, "RUN", w.run)
    monkeypatch.setattr(wizard, "WHICH", lambda name: w.programs.get(name))
    monkeypatch.setattr(wizard, "SLEEP", lambda seconds: None)
    monkeypatch.setattr(wizard, "PLATFORM", "darwin")
    monkeypatch.setattr(wizard, "HOME", lambda: w.home)
    monkeypatch.setattr(wizard, "port_busy", lambda port: False)
    monkeypatch.setattr(wizard, "server_program", lambda: w.program)
    monkeypatch.setattr(wizard, "INPUT", lambda q: pytest.fail(f"asked {q!r}"))
    monkeypatch.setattr(wizard, "SECRET", lambda q: pytest.fail(f"asked {q!r}"))
    monkeypatch.setattr(tailscale, "TRANSPORT", httpx.MockTransport(_no_network))
    monkeypatch.setattr("mcp_server_logseq.rest.cli.load_dotenv", lambda: None)
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOGSEQ_API_TOKEN", TOKEN)
    return w


class TTY:
    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch, world):
    """Answers typed at the prompts, in order."""
    monkeypatch.setattr(sys, "stdin", TTY())
    typed: list[str] = []
    secrets: list[str] = []

    def answer(question: str) -> str:
        assert typed, f"unexpected question {question!r}"
        return typed.pop(0)

    def secret(question: str) -> str:
        assert secrets, f"unexpected secret question {question!r}"
        return secrets.pop(0)

    monkeypatch.setattr(wizard, "INPUT", answer)
    monkeypatch.setattr(wizard, "SECRET", secret)
    return typed, secrets


def init(capsys, w: World, *extra: str) -> tuple[int, str, str]:
    code = main(["--state-dir", str(w.state), "init", "--config", str(w.config), *extra])
    out, err = capsys.readouterr()
    return code, out, err


QUIET = ("--yes", "--no-service", "--no-pair")


# -- files ---------------------------------------------------------------------


def test_the_config_loads_with_worklog_memory_and_the_phones_address(capsys, world) -> None:
    code, out, err = init(capsys, world, *QUIET, "--public-url", "kvali.example.com")
    assert code == 0, err
    cfg = load_config(world.config)
    assert cfg.worklog is not None and cfg.worklog.enabled
    assert (cfg.worklog.namespace, cfg.worklog.agent_namespace) == ("_work", "_agents")
    assert cfg.worklog.exclude == ["archive"] and cfg.worklog.archive == ["archive"]
    assert (cfg.memory.max_pins, cfg.memory.context_chars) == (10, 6000)
    assert cfg.memory.shared_page == "byAgent/shared"
    assert cfg.audit_log is not None and cfg.audit_log.enabled
    assert cfg.write.agent_write_prefix == "byAgent" and not cfg.write.allow_agents_write_any
    assert not cfg.tasks.allow_status_change and cfg.tasks.journal_tags == []
    assert cfg.app.public_url == "https://kvali.example.com"
    assert cfg.search.files_path == str(world.graph_dir)
    assert cfg.queries == {}  # no week plan: the app shows the default plan
    assert "graph 'graph'" in out


def test_without_ripgrep_file_search_stays_a_comment(capsys, world) -> None:
    del world.programs["rg"]
    assert init(capsys, world, *QUIET)[0] == 0
    assert load_config(world.config).search.files_path == ""
    assert f'# files_path = "{world.graph_dir}"' in world.config.read_text()


def test_odd_paths_and_values_survive_toml_and_the_env_file(capsys, world, tmp_path) -> None:
    odd = tmp_path / 'my "graph" \\ ü 🧠'
    odd.mkdir()
    world.graph = {"url": f"logseq_local_{odd}", "name": "x", "path": str(odd)}
    assert init(capsys, world, *QUIET)[0] == 0
    assert load_config(world.config).search.files_path == str(odd)


@pytest.mark.parametrize(
    "value", ["p@ss word $HOME", "it's", 'it\'s "quoted"', "a\\b c", "a\\\\b", "end\\", "plain-Token_1.2", "ünïcødé 🧠"]
)
def test_env_values_read_back_unchanged(value) -> None:
    line = f"X={wizard.env_value('X', value)}\n"
    assert dotenv_values(stream=io.StringIO(line))["X"] == value  # with interpolation, as the server reads it


@pytest.mark.parametrize("value", ["a\nb", "x${HOME}y", "p${x}w"])
def test_env_values_that_would_change_are_refused(value) -> None:
    with pytest.raises(wizard.SetupError):
        wizard.env_value("X", value)


def test_a_token_that_cannot_go_into_the_env_file_writes_nothing(capsys, world, monkeypatch) -> None:
    world.tokens = {"p${x}w"}
    monkeypatch.setenv("LOGSEQ_API_TOKEN", "p${x}w")
    code, _, err = init(capsys, world, *QUIET)
    assert code == 1 and "${" in err
    assert not world.config.exists() and not world.env.exists()


def test_the_env_file_is_owner_only_and_holds_what_the_server_needs(capsys, world) -> None:
    code, out, err = init(capsys, world, *QUIET)
    assert code == 0
    assert stat.S_IMODE(world.env.stat().st_mode) == 0o600
    env = dotenv_values(world.env)
    assert env["LOGSEQ_API_TOKEN"] == TOKEN
    assert env["LOGSEQ_API_URL"] == "http://127.0.0.1:12315"
    assert len(env["LOGSEQ_MCP_HTTP_TOKEN"]) >= 40
    assert env["LOGSEQ_MCP_TRANSPORT"] == "streamable-http"
    assert (env["LOGSEQ_MCP_HOST"], env["LOGSEQ_MCP_PORT"]) == ("127.0.0.1", "8000")
    assert (env["LOGSEQ_MCP_APP_HOST"], env["LOGSEQ_MCP_APP_PORT"]) == ("127.0.0.1", "8001")
    assert env["LOGSEQ_MCP_CONFIG"] == str(world.config)
    assert env["LOGSEQ_MCP_STATE_DIR"] == str(world.state)
    assert (world.state / "state.sqlite3").is_file()
    for secret in (TOKEN, env["LOGSEQ_MCP_HTTP_TOKEN"]):
        assert secret not in out and secret not in err


def test_a_second_run_keeps_both_files(capsys, world) -> None:
    assert init(capsys, world, *QUIET, "--public-url", "https://a.example.com")[0] == 0
    config, env = world.config.read_text(), world.env.read_text()
    code, out, _ = init(capsys, world, *QUIET, "--public-url", "https://b.example.com")
    assert code == 0
    assert world.config.read_text() == config and world.env.read_text() == env
    assert "https://a.example.com" in out and "--public-url is not used" in out
    assert not list(world.config.parent.glob("*.bak*"))


def test_force_rewrites_both_files_but_keeps_the_token_ports_and_added_lines(capsys, world) -> None:
    assert init(capsys, world, *QUIET, "--port", "8100", "--app-port", "8101")[0] == 0
    before = dotenv_values(world.env)
    with world.env.open("a") as fh:
        fh.write(f"{tailscale.ENV_CLIENT_ID}=client-id\n{tailscale.ENV_CLIENT_SECRET}=client-secret\n")
    world.config.write_text(world.config.read_text() + "# my note\n")
    code, out, _ = init(capsys, world, *QUIET, "--force")
    assert code == 0
    after = dotenv_values(world.env)
    for name in ("LOGSEQ_MCP_HTTP_TOKEN", "LOGSEQ_MCP_PORT", "LOGSEQ_MCP_APP_PORT", "LOGSEQ_MCP_STATE_DIR"):
        assert after[name] == before[name]
    assert after[tailscale.ENV_CLIENT_ID] == "client-id"
    assert after[tailscale.ENV_CLIENT_SECRET] == "client-secret"
    assert "agents keep working" in out
    assert "# my note" not in world.config.read_text()
    env_backups = sorted(world.env.parent.glob("env.bak-*"))
    assert len(env_backups) == 1 and stat.S_IMODE(env_backups[0].stat().st_mode) == 0o600
    assert dotenv_values(env_backups[0])[tailscale.ENV_CLIENT_ID] == "client-id"
    assert "# my note" in next(world.config.parent.glob("config.toml.bak-*")).read_text()
    assert init(capsys, world, *QUIET, "--force")[0] == 0  # a second --force keeps the first backup
    assert len(list(world.env.parent.glob("env.bak-*"))) == 2


def test_a_refused_token_is_asked_again_and_updated_in_place(capsys, world, terminal, monkeypatch) -> None:
    assert init(capsys, world, *QUIET, "--public-url", "https://kvali.example.com")[0] == 0
    before = dotenv_values(world.env)
    world.tokens = {"new-token"}
    monkeypatch.delenv("LOGSEQ_API_TOKEN")
    typed, secrets = terminal
    secrets.append("new-token")
    code, out, _ = init(capsys, world, "--no-service", "--no-pair")
    assert code == 0
    assert "refused the token" in out
    after = dotenv_values(world.env)
    assert after["LOGSEQ_API_TOKEN"] == "new-token"
    assert {k: v for k, v in after.items() if k != "LOGSEQ_API_TOKEN"} == {
        k: v for k, v in before.items() if k != "LOGSEQ_API_TOKEN"
    }
    assert stat.S_IMODE(world.env.stat().st_mode) == 0o600
    assert world.env.read_text().startswith("# logseq-mcp settings")  # comments kept


# -- Logseq ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setup", "says"),
    [
        (lambda w: setattr(w, "logseq_down", True), "does not answer"),
        (lambda w: setattr(w, "tokens", set()), "refused the token"),
        (lambda w: setattr(w, "graph", None), "no graph open"),
        (lambda w: setattr(w, "graph", {"url": "logseq_db_notes", "name": "notes"}), "file-based"),
        (lambda w: setattr(w, "graph", {"error": "MethodNotExist"}), "MethodNotExist"),
    ],
)
def test_logseq_problems_say_what_to_do_and_write_nothing(capsys, world, setup, says) -> None:
    setup(world)
    code, out, err = init(capsys, world, *QUIET)
    assert code == 1
    assert says in out and "Logseq is not ready" in err
    assert not world.config.exists() and not world.env.exists()


def test_no_token_with_yes_says_where_to_put_it(capsys, world, monkeypatch) -> None:
    monkeypatch.delenv("LOGSEQ_API_TOKEN")
    code, _, err = init(capsys, world, *QUIET)
    assert code == 1 and "LOGSEQ_API_TOKEN" in err


def test_without_a_terminal_it_needs_yes(capsys, world) -> None:
    code, _, err = init(capsys, world, "--no-service")
    assert code == 1 and "--yes" in err
    assert not world.config.exists()


def test_typed_answers_are_used(capsys, world, terminal, monkeypatch) -> None:
    monkeypatch.delenv("LOGSEQ_API_TOKEN")
    typed, secrets = terminal
    typed += ["http://127.0.0.1:12316", "https://kvali.example.com"]
    secrets.append(TOKEN)
    code, out, err = init(capsys, world, "--no-service", "--no-pair")
    assert code == 0, err
    assert dotenv_values(world.env)["LOGSEQ_API_URL"] == "http://127.0.0.1:12316"
    assert load_config(world.config).app.public_url == "https://kvali.example.com"


# -- the phone's way in ---------------------------------------------------------------


def test_tailscale_serve_gives_the_app_api_its_address(capsys, world) -> None:
    world.tailscale(serve={})
    code, out, _ = init(capsys, world, "--yes", "--no-service", "--no-pair")
    assert code == 0
    assert world.ran(TS, "serve", "--bg") == [
        [TS, "serve", "--bg", "--https=443", "http://127.0.0.1:8001"]
    ]
    assert load_config(world.config).app.public_url == f"https://{HOST}"


def test_an_existing_serve_of_the_app_api_is_reused(capsys, world) -> None:
    world.tailscale(serve={
        "TCP": {"443": {"HTTPS": True}},
        "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8001"}}}},
    })
    assert init(capsys, world, *QUIET)[0] == 0
    assert world.ran(TS, "serve", "--bg") == []
    assert load_config(world.config).app.public_url == f"https://{HOST}"


def test_a_port_serving_something_else_is_left_alone(capsys, world) -> None:
    world.tailscale(serve={
        "TCP": {"443": {"HTTPS": True}},
        "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}},
    })
    assert init(capsys, world, *QUIET)[0] == 0
    assert world.ran(TS, "serve", "--bg") == [
        [TS, "serve", "--bg", "--https=8443", "http://127.0.0.1:8001"]
    ]
    assert load_config(world.config).app.public_url == f"https://{HOST}:8443"


def test_a_failed_serve_leaves_the_address_for_later_and_says_how(capsys, world) -> None:
    world.tailscale(serve={})
    world.answers[(TS, "serve", "--bg")] = [(1, "")]
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    assert "tailscale serve --bg --https=443 http://127.0.0.1:8001" in out
    assert load_config(world.config).app.public_url == ""


def test_without_tailscale_it_asks_for_your_own_address(capsys, world, terminal) -> None:
    world.tailscale(serve={}, running=False)
    typed, _ = terminal
    typed += ["", "http://plain.example.com", "kvali.example.com"]
    code, out, _ = init(capsys, world, "--no-service", "--no-pair")
    assert code == 0
    assert "must be https://" in out
    assert load_config(world.config).app.public_url == "https://kvali.example.com"
    assert world.ran(TS, "serve", "--bg") == []


# -- the service ----------------------------------------------------------------------


def test_launchd_runs_the_server_with_the_env_file(capsys, world) -> None:
    code, out, err = init(capsys, world, "--yes", "--no-pair", "--public-url", "https://kvali.example.com")
    assert code == 0, err
    plist = world.home / "Library" / "LaunchAgents" / "dev.kvali.logseq-mcp.plist"
    job = plistlib.loads(plist.read_bytes())
    assert job["Label"] == "dev.kvali.logseq-mcp"
    assert job["ProgramArguments"] == [str(world.program), "--env-file", str(world.env)]
    assert job["RunAtLoad"] and job["KeepAlive"]
    assert "/opt/homebrew/bin" in job["EnvironmentVariables"]["PATH"]
    assert job["StandardErrorPath"].endswith("Library/Logs/logseq-mcp.log")
    assert not any("TOKEN" in k for k in job.get("EnvironmentVariables", {}))
    bootstrap = world.ran("launchctl", "bootstrap")
    assert len(bootstrap) == 1 and bootstrap[0][3] == str(plist)
    assert world.ran("launchctl", "bootout") == []
    assert "the server runs" in out and "kickstart -k" in out


def test_a_loaded_agent_is_reloaded(capsys, world) -> None:
    world.answers[("launchctl", "print")] = [(0, ""), (0, ""), (113, "")]
    assert init(capsys, world, "--yes", "--no-pair")[0] == 0
    names = [c[1] for c in world.commands if c[0] == "launchctl"]
    assert names.index("bootout") < names.index("bootstrap")


def test_a_server_that_does_not_answer_points_at_its_new_log_lines_and_fails(capsys, world) -> None:
    world.server_breaks = True
    log = world.home / "Library" / "Logs" / "logseq-mcp.log"
    log.parent.mkdir(parents=True)
    log.write_text("an old run's line\n")
    real_run = world.run

    def run(argv, **kwargs):
        if argv[:2] == ["launchctl", "bootstrap"]:
            with log.open("a") as fh:
                fh.write("Error: something broke\n")
        return real_run(argv, **kwargs)

    world.run = run
    wizard.RUN = run
    code, out, err = init(capsys, world, "--yes", "--public-url", "https://kvali.example.com")
    assert code == 1 and "did not start" in err
    assert "did not answer" in out and "something broke" in out and "an old run" not in out
    assert "Pair once the server runs" in out
    assert "launchctl bootout" in out  # how to remove it


def test_uvx_is_not_a_place_to_run_a_service_from(capsys, world, monkeypatch) -> None:
    cached = Path("/Users/x/.cache/uv/archive-v0/abc123/bin/mcp-server-logseq")
    monkeypatch.setattr(wizard, "server_program", lambda: cached)
    code, _, err = init(capsys, world, "--yes", "--no-pair")
    assert code == 1 and "uv tool install" in err
    assert world.ran("launchctl", "bootstrap") == []


def test_busy_ports_stop_before_any_service_change(capsys, world, monkeypatch) -> None:
    monkeypatch.setattr(wizard, "port_busy", lambda port: port == 8001)
    code, _, err = init(capsys, world, "--yes", "--no-pair")
    assert code == 1 and "8001" in err and "--app-port" in err
    assert world.ran("launchctl", "bootstrap") == []


def test_no_service_says_how_to_start_it(capsys, world) -> None:
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    assert f"mcp-server-logseq --env-file {world.env}" in out
    assert world.ran("launchctl") == []


def test_systemd_user_unit_on_linux(capsys, world, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(wizard, "PLATFORM", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    world.programs["systemctl"] = "/usr/bin/systemctl"
    world.answers[("systemctl", "--user", "is-active")] = [(3, "")]
    assert init(capsys, world, "--yes", "--no-pair")[0] == 0
    unit = (tmp_path / "xdg" / "systemd" / "user" / "logseq-mcp.service").read_text()
    assert f'ExecStart="{world.program}" --env-file "{world.env}"' in unit
    assert "WantedBy=default.target" in unit
    assert [c[2:] for c in world.ran("systemctl", "--user") if c[2] != "is-active"] == [
        ["daemon-reload"], ["enable", "logseq-mcp.service"], ["restart", "logseq-mcp.service"],
    ]


# -- pairing --------------------------------------------------------------------------


def _link(out: str) -> dict[str, str]:
    line = next(x for x in out.splitlines() if x.startswith("kvali://pair?"))
    return {k: v[0] for k, v in parse_qs(urlsplit(line).query).items()}


def test_it_ends_with_a_pairing_qr(capsys, world) -> None:
    code, out, err = init(capsys, world, "--yes", "--public-url", "https://kvali.example.com")
    assert code == 0, err
    link = _link(out)
    assert link["url"] == "https://kvali.example.com" and "key" not in link
    assert "owner token" in err
    rows = world.state / "state.sqlite3"
    import sqlite3

    with sqlite3.connect(rows) as db:
        assert db.execute("select name from pairings").fetchall() == [("iPhone",)]


def test_a_tailnet_address_pairs_without_a_key_and_says_the_phone_needs_tailscale(capsys, world) -> None:
    world.tailscale(serve={})
    code, out, err = init(capsys, world, "--yes")
    assert code == 0, err
    assert _link(out)["url"] == f"https://{HOST}" and "key" not in _link(out)
    assert "needs the Tailscale app" in out


def test_without_an_address_pairing_waits(capsys, world) -> None:
    code, out, _ = init(capsys, world, "--yes")
    assert code == 0
    assert "kvali://" not in out and "public_url" in out


# -- the env file elsewhere -------------------------------------------------------------


def test_kvali_reads_the_env_file_and_set_variables_win(capsys, tmp_path, monkeypatch) -> None:
    from mcp_server_logseq.rest import DeviceStore

    monkeypatch.setattr("mcp_server_logseq.rest.cli.load_dotenv", lambda: None)
    monkeypatch.delenv("LOGSEQ_MCP_STATE_DIR", raising=False)
    DeviceStore(tmp_path / "from-file")
    DeviceStore(tmp_path / "from-env")
    env = tmp_path / "no-kvali-env"  # the conftest's default env file
    env.write_text(f"LOGSEQ_MCP_STATE_DIR={tmp_path / 'from-file'}\n")
    assert main(["devices"]) == 0
    assert f"state: {tmp_path / 'from-file' / 'state.sqlite3'}" in capsys.readouterr().err
    monkeypatch.setenv("LOGSEQ_MCP_STATE_DIR", str(tmp_path / "from-env"))
    assert main(["devices"]) == 0
    assert "from-env" in capsys.readouterr().err
    assert main(["--env-file", str(tmp_path / "missing"), "devices"]) == 1
    assert "no env file" in capsys.readouterr().err


def test_the_server_reads_its_env_file_and_set_variables_win(tmp_path, monkeypatch) -> None:
    import mcp_server_logseq as pkg
    from mcp_server_logseq import server

    env = tmp_path / "env"
    env.write_text(
        "LOGSEQ_API_TOKEN=from-file\nLOGSEQ_MCP_TRANSPORT=streamable-http\n"
        "LOGSEQ_MCP_PORT=8123\nLOGSEQ_MCP_APP_PORT=8124\nLOGSEQ_MCP_HTTP_TOKEN=mcp-secret\n"
        f"LOGSEQ_MCP_STATE_DIR={tmp_path / 'state'}\nLOGSEQ_MCP_CONFIG={tmp_path / 'none.toml'}\n"
    )
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOGSEQ_MCP_PORT", "8200")
    import dotenv

    # only the explicit file: a developer's own .env stays out of the test
    monkeypatch.setattr(
        pkg, "load_dotenv", lambda path=None, **kw: dotenv.load_dotenv(path, **kw) if path else None
    )
    monkeypatch.setattr(server, "app_config", server.app_config)
    monkeypatch.setattr(server, "register_dynamic_tools", lambda: None)
    monkeypatch.setattr(server, "apply_instructions", lambda: None)
    monkeypatch.setitem(pkg.config, "token", pkg.config.get("token"))
    monkeypatch.setitem(pkg.config, "url", pkg.config.get("url"))
    seen = {}
    monkeypatch.setattr(pkg, "_run_streamable_http", lambda *a: seen.update(args=a))
    monkeypatch.setattr(sys, "argv", ["mcp-server-logseq", "--env-file", str(env)])
    pkg.main()
    host, port, http_token, rest = seen["args"]
    assert (port, http_token) == (8200, "mcp-secret")  # the set variable won
    assert rest[1] == 8124 and rest[2] == tmp_path / "state"
    assert pkg.config["token"] == "from-file"
    monkeypatch.setattr(sys, "argv", ["mcp-server-logseq", "--env-file", str(tmp_path / "missing")])
    with pytest.raises(SystemExit, match="no file"):
        pkg.main()


# -- re-runs (review of the first version) --------------------------------------------


def test_a_rerun_fills_in_the_address_through_tailscale(capsys, world) -> None:
    assert init(capsys, world, *QUIET)[0] == 0  # no Tailscale, no address yet
    assert load_config(world.config).app.public_url == ""
    world.tailscale(serve={})
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    assert world.ran(TS, "serve", "--bg")
    assert load_config(world.config).app.public_url == f"https://{HOST}"


def test_a_rerun_writes_the_flag_into_an_empty_address(capsys, world) -> None:
    assert init(capsys, world, *QUIET)[0] == 0
    assert init(capsys, world, *QUIET, "--public-url", "kvali.example.com")[0] == 0
    assert load_config(world.config).app.public_url == "https://kvali.example.com"
    assert world.config.read_text().count("public_url") == 1


def test_a_hand_written_config_gets_the_line_to_add(capsys, world) -> None:
    world.config.parent.mkdir(parents=True)
    world.config.write_text("[worklog]\nenabled = true\n")
    code, out, _ = init(capsys, world, *QUIET, "--public-url", "https://kvali.example.com")
    assert code == 0
    assert 'public_url = "https://kvali.example.com"' in out
    assert world.config.read_text() == "[worklog]\nenabled = true\n"


def test_a_rerun_uses_the_env_files_state_dir(capsys, world, tmp_path) -> None:
    assert init(capsys, world, *QUIET)[0] == 0
    code, _, err = main(["--state-dir", str(tmp_path / "other"), "init", "--config", str(world.config), *QUIET]), *capsys.readouterr()
    assert code == 1 and "LOGSEQ_MCP_STATE_DIR" in err and "--force" in err
    assert main(["init", "--config", str(world.config), *QUIET]) == 0  # no --state-dir: the env file's
    assert f"state: {world.state / 'state.sqlite3'}" in capsys.readouterr().out
    assert not (tmp_path / "other").exists()


def test_port_flags_that_differ_from_the_env_file_need_force(capsys, world) -> None:
    assert init(capsys, world, *QUIET)[0] == 0
    code, _, err = init(capsys, world, *QUIET, "--app-port", "8101")
    assert code == 1 and "--force --app-port 8101" in err
    assert init(capsys, world, *QUIET, "--force", "--app-port", "8101")[0] == 0
    assert dotenv_values(world.env)["LOGSEQ_MCP_APP_PORT"] == "8101"


@pytest.mark.parametrize("text", ["", "# nothing yet\n", "LOGSEQ_API_TOKEN=logseq-secret-token\n"])
def test_a_partial_env_file_is_completed(capsys, world, text) -> None:
    world.env.parent.mkdir(parents=True)
    world.env.write_text(text)
    world.env.chmod(0o600)
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    env = dotenv_values(world.env)
    for name in wizard.REQUIRED_ENV:
        assert env.get(name), name
    assert env["LOGSEQ_MCP_TRANSPORT"] == "streamable-http"


def test_the_oauth_client_in_the_env_file_and_the_configs_tag_reach_pairing(capsys, world, monkeypatch) -> None:
    assert init(capsys, world, *QUIET, "--public-url", "https://kvali.example.com")[0] == 0
    world.config.write_text(world.config.read_text().replace(
        "[app]\n", '[app]\ntailscale_tag = "tag:phone"\n'))
    with world.env.open("a") as fh:
        fh.write(f"{tailscale.ENV_CLIENT_ID}=client-id\n{tailscale.ENV_CLIENT_SECRET}=client-secret\n")
    world.app_api_up = True
    seen = {}

    def fake_pair(store, args, app=None):
        seen.update(no_key=args.no_key, tag=app.tailscale_tag, url=app.public_url)
        return 0

    monkeypatch.setattr("mcp_server_logseq.rest.cli._pair", fake_pair)
    assert init(capsys, world, "--yes", "--no-service")[0] == 0
    assert seen == {"no_key": False, "tag": "tag:phone", "url": "https://kvali.example.com"}


def test_an_unreadable_serve_status_leaves_tailscale_alone(capsys, world, terminal) -> None:
    world.tailscale(serve=None)
    typed, _ = terminal
    typed += ["", ""]  # Logseq's address (default), the HTTPS address (later)
    code, out, _ = init(capsys, world, "--no-service", "--no-pair")
    assert code == 0
    assert "Could not read" in out and world.ran(TS, "serve", "--bg") == []


def test_https_certificates_off_are_explained_and_not_waited_for_with_yes(capsys, world) -> None:
    world.tailscale(serve={}, https=False)
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    assert "HTTPS certificates are off" in out and world.ran(TS, "serve", "--bg") == []
    assert f"{TS} serve --bg --https=443 http://127.0.0.1:8001" in out


def test_a_funnel_to_the_app_api_is_pointed_out(capsys, world) -> None:
    world.tailscale(serve={
        "TCP": {"443": {"HTTPS": True}},
        "Web": {f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8001"}}}},
        "AllowFunnel": {f"{HOST}:443": True},
    })
    assert "whole internet" in init(capsys, world, *QUIET)[1]


def test_busy_ports_stop_before_tailscale_or_files(capsys, world, monkeypatch) -> None:
    world.tailscale(serve={})
    monkeypatch.setattr(wizard, "port_busy", lambda port: True)
    code, _, err = init(capsys, world, "--yes", "--no-pair")
    assert code == 1 and "in use" in err
    assert world.ran(TS) == [] and not world.config.exists() and not world.env.exists()


def test_a_server_started_with_other_settings_gets_no_pairing_code(capsys, world) -> None:
    world.app_api_up = True  # e.g. logseq-mcp in Docker, with its own state
    code, out, _ = init(capsys, world, "--yes", "--no-service", "--public-url", "https://kvali.example.com")
    assert code == 0
    assert "kvali://" not in out and "already answers" in out and "no pairing here" in out
    code, out, _ = init(capsys, world, "--yes", "--no-service")  # settings unchanged since
    assert code == 0
    assert _link(out)["url"] == "https://kvali.example.com"


def test_a_running_service_with_nothing_changed_is_left_alone(capsys, world) -> None:
    assert init(capsys, world, "--yes", "--no-pair", "--public-url", "https://kvali.example.com")[0] == 0
    world.commands.clear()
    world.answers[("launchctl", "print")] = [(0, "")]
    code, out, _ = init(capsys, world, "--yes", "--no-pair")
    assert code == 0
    assert "nothing changed" in out
    assert world.ran("launchctl", "bootstrap") == [] and world.ran("launchctl", "bootout") == []


def test_init_takes_no_env_file_flag(capsys, world, tmp_path) -> None:
    code = main(["--env-file", str(tmp_path / "x"), "init", *QUIET])
    assert code == 1 and "--config" in capsys.readouterr().err


def test_systemd_unit_escapes_and_has_a_path(monkeypatch, world) -> None:
    world.programs["rg"] = "/home/u/$x/bin/rg"
    unit = wizard.systemd_unit(Path("/opt/a 100%/bin/mcp-server-logseq"), Path("/home/u/$cfg/env"))
    assert 'ExecStart="/opt/a 100%%/bin/mcp-server-logseq" --env-file "/home/u/$$cfg/env"' in unit
    assert 'Environment="PATH=/home/u/$x/bin:' in unit  # Environment= does not expand $

def test_force_keeps_added_lines_as_they_were(capsys, world) -> None:
    assert init(capsys, world, *QUIET)[0] == 0
    with world.env.open("a") as fh:
        fh.write("export MY_PATH=${HOME}/x   # mine\n")
    assert init(capsys, world, *QUIET, "--force")[0] == 0
    assert "export MY_PATH=${HOME}/x   # mine" in world.env.read_text().splitlines()


def test_a_rerun_corrects_the_settings_the_wizard_owns(capsys, world) -> None:
    assert init(capsys, world, *QUIET)[0] == 0
    text = world.env.read_text()
    world.env.write_text(text.replace("LOGSEQ_MCP_TRANSPORT=streamable-http", "LOGSEQ_MCP_TRANSPORT=stdio")
                         .replace(f"LOGSEQ_MCP_CONFIG={world.config}", "LOGSEQ_MCP_CONFIG=/elsewhere.toml"))
    code, out, _ = init(capsys, world, *QUIET)
    assert code == 0
    env = dotenv_values(world.env)
    assert env["LOGSEQ_MCP_TRANSPORT"] == "streamable-http"
    assert env["LOGSEQ_MCP_CONFIG"] == str(world.config)


def test_force_takes_a_new_public_url(capsys, world) -> None:
    assert init(capsys, world, *QUIET, "--public-url", "https://a.example.com")[0] == 0
    code, out, _ = init(capsys, world, *QUIET, "--force", "--public-url", "https://b.example.com")
    assert code == 0 and "is not used" not in out
    assert load_config(world.config).app.public_url == "https://b.example.com"


# -- follow-ups (the coordinator's review) ----------------------------------------------


def test_init_takes_the_config_path_from_logseq_mcp_config(capsys, world, monkeypatch, tmp_path) -> None:
    where = tmp_path / "elsewhere" / "config.toml"
    monkeypatch.setenv("LOGSEQ_MCP_CONFIG", str(where))
    assert main(["--state-dir", str(world.state), "init", *QUIET]) == 0
    assert where.is_file() and where.with_name("env").is_file()
    assert dotenv_values(where.with_name("env"))["LOGSEQ_MCP_CONFIG"] == str(where)


def test_update_env_rewrites_an_export_line_in_place(tmp_path) -> None:
    env = tmp_path / "env"
    env.write_text("# mine\nexport LOGSEQ_API_TOKEN=old\nOTHER=1\n")
    wizard.update_env(env, {"LOGSEQ_API_TOKEN": "new"})
    assert env.read_text() == "# mine\nexport LOGSEQ_API_TOKEN=new\nOTHER=1\n"


def test_pair_hints_name_the_env_file_unless_it_is_the_default(capsys, world, monkeypatch) -> None:
    out = init(capsys, world, *QUIET)[1]
    assert f"kvali --env-file {world.env} pair --name iPhone" in out
    monkeypatch.setattr("mcp_server_logseq.rest.cli.default_env_file", lambda: world.env)
    out = init(capsys, world, *QUIET)[1]
    assert "A phone: kvali pair --name iPhone" in out


def test_a_foreign_server_never_gets_its_own_config_called_unneeded(capsys, world) -> None:
    world.config.parent.mkdir(parents=True)
    world.config.write_text('[app]\npublic_url = "https://kvali.example.com"\n')
    world.app_api_up = True  # its server, started by hand with this config
    code, out, _ = init(capsys, world, "--yes", "--no-service")
    assert code == 0
    line = next(x for x in out.splitlines() if "already answers" in x)
    assert str(world.env) in line and str(world.config) not in line
    assert "kvali://" not in out and "Pair once the server runs" not in out


def test_update_env_sets_every_line_of_the_variable(tmp_path) -> None:
    env = tmp_path / "env"
    env.write_text("export LOGSEQ_API_TOKEN=old\nOTHER=1\nLOGSEQ_API_TOKEN=new1\n")
    wizard.update_env(env, {"LOGSEQ_API_TOKEN": "new2"})
    assert dotenv_values(env)["LOGSEQ_API_TOKEN"] == "new2"
    assert env.read_text() == "export LOGSEQ_API_TOKEN=new2\nOTHER=1\nLOGSEQ_API_TOKEN=new2\n"


def test_a_relative_config_path_becomes_absolute(capsys, world, monkeypatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOGSEQ_MCP_CONFIG", "conf/config.toml")
    assert main(["--state-dir", str(world.state), "init", *QUIET]) == 0
    assert dotenv_values(tmp_path / "conf" / "env")["LOGSEQ_MCP_CONFIG"] == str(tmp_path / "conf" / "config.toml")
