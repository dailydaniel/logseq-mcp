"""`kvali init` — set up the server on this computer, from Logseq to a paired phone.

    kvali init [--logseq-url URL] [--public-url URL] [--port N] [--app-port N]
               [--config PATH] [--no-service] [--no-pair] [--yes] [--force]

Steps, each skipped when it is already done:

1. Logseq: its HTTP API address and token (the token from `LOGSEQ_API_TOKEN`, else
   asked without echo); checked by asking Logseq for the open graph.
2. The phone's way in: the App API needs an HTTPS address. With Tailscale running,
   it offers `tailscale serve` for the App API port; otherwise it asks for your own
   address (it can stay empty and go into the config later).
3. Files: `config.toml` with the recommended setup (worklog, agent memory, audit
   lines, the app's address) and, next to it, `env` (owner-only) with the server's
   settings and secrets, a fresh MCP token among them; the App API's state. An
   existing file is left alone unless --force, which keeps the old one as `.bak`.
4. The server at login: a launchd agent on macOS, a systemd user unit on Linux,
   both running `mcp-server-logseq --env-file <env>`; it waits for the App API.
5. A phone: `kvali pair` right here, QR included.

Nothing changes on the system without a yes: --yes answers yes to every
question (and is needed when stdin is not a terminal). The graph itself is never
written to.
"""

from __future__ import annotations

import argparse
import datetime
import getpass
import json
import logging
import os
import plistlib
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from ..config import AppCfg, ConfigError, default_config_path, load_config
from . import tailscale
from .devices import DeviceStore, StateError, default_state_dir

DEFAULT_LOGSEQ_URL = "http://127.0.0.1:12315"
DEFAULT_PORT = 8000
DEFAULT_APP_PORT = 8001
LAUNCHD_LABEL = "dev.kvali.logseq-mcp"
SYSTEMD_UNIT = "logseq-mcp.service"
SERVE_PORTS = (443, 8443, 10000)  # the HTTPS ports `tailscale serve` accepts
MAC_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
REPO = "https://github.com/dailydaniel/logseq-mcp"

# Seams for the tests: no test runs a real command, reaches the network or waits.
RUN: Callable[..., subprocess.CompletedProcess] = subprocess.run
WHICH: Callable[[str], Optional[str]] = shutil.which
TRANSPORT: Optional[httpx.BaseTransport] = None
SLEEP: Callable[[float], None] = time.sleep
INPUT: Callable[[str], str] = input
SECRET: Callable[[str], str] = getpass.getpass
PLATFORM = sys.platform
HOME: Callable[[], Path] = Path.home


class SetupError(Exception):
    """A step failed; the message says what to do."""


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------


class Asker:
    """Questions on the terminal; with `yes`, every question takes its default
    and every yes/no question is a yes."""

    def __init__(self, yes: bool) -> None:
        self.yes = yes

    def confirm(self, question: str) -> bool:
        if self.yes:
            print(f"{question} [Y/n] y")
            return True
        while True:
            answer = INPUT(f"{question} [Y/n] ").strip().lower()
            if answer in ("", "y", "yes"):
                return True
            if answer in ("n", "no"):
                return False

    def text(self, question: str, default: str = "") -> str:
        shown = f" [{default}]" if default else ""
        if self.yes:
            print(f"{question}{shown}: {default}")
            return default
        return INPUT(f"{question}{shown}: ").strip() or default

    def secret(self, question: str) -> str:
        if self.yes:
            raise SetupError(
                "no Logseq token: set LOGSEQ_API_TOKEN, or run kvali init in a terminal "
                "without --yes to type it"
            )
        return SECRET(f"{question}: ").strip()


def say(text: str = "") -> None:
    print(text)


def step(title: str) -> None:
    print(f"\n== {title}")


# ---------------------------------------------------------------------------
# Logseq
# ---------------------------------------------------------------------------


@dataclass
class Graph:
    name: str
    path: Optional[str]


LOGSEQ_OFF = (
    "Logseq's HTTP API does not answer at {url}. In Logseq (the desktop app, file-based "
    "graph): Settings → Features → HTTP APIs server on; then in the 🔌 menu start the "
    "server and tick its auto start."
)
TOKEN_REFUSED = (
    "Logseq refused the token. In Logseq's 🔌 menu → Authorization tokens, add one "
    "(any name and value) and use its value."
)


def check_logseq(url: str, token: str) -> Graph:
    """The graph Logseq has open, or a SetupError that says how to fix it."""
    try:
        with httpx.Client(timeout=5.0, transport=TRANSPORT) as http:
            resp = http.post(
                f"{url.rstrip('/')}/api",
                headers={"Authorization": f"Bearer {token}"},
                json={"method": "logseq.App.getCurrentGraph", "args": []},
            )
    except httpx.RequestError:
        raise SetupError(LOGSEQ_OFF.format(url=url)) from None
    if resp.status_code == 401:
        raise SetupError(TOKEN_REFUSED)
    if resp.status_code >= 400:
        raise SetupError(f"{url} answered {resp.status_code}: is this Logseq's HTTP API?")
    try:
        graph = resp.json() if resp.content else None
    except ValueError:
        raise SetupError(f"{url} did not answer as Logseq's HTTP API") from None
    if isinstance(graph, dict) and "error" in graph:
        raise SetupError(f"Logseq answered with an error: {graph['error']}")
    if not isinstance(graph, dict) or not (graph.get("url") or graph.get("path")):
        raise SetupError("Logseq has no graph open: open yours and run kvali init again.")
    if str(graph.get("url") or "").startswith("logseq_db_"):
        raise SetupError(
            "This graph is a Logseq DB (database) graph; the server works with file-based "
            "(Markdown) graphs only."
        )
    path = graph.get("path")
    name = graph.get("name") or graph.get("url") or path
    return Graph(name=str(name), path=path if isinstance(path, str) else None)


# ---------------------------------------------------------------------------
# Tailscale
# ---------------------------------------------------------------------------


def tailscale_cli() -> Optional[str]:
    found = WHICH("tailscale")
    if found:
        return found
    if PLATFORM == "darwin" and Path(MAC_TAILSCALE).is_file():
        return MAC_TAILSCALE
    return None


def _json_of(argv: list[str]) -> Optional[dict]:
    try:
        done = RUN(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def tailnet_name(cli: str) -> Optional[str]:
    """This machine's MagicDNS name (`mac.tailnet.ts.net`) when Tailscale is up."""
    status = _json_of([cli, "status", "--json"])
    if not status or status.get("BackendState") != "Running":
        return None
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    return name or None


def _proxies_to(target: str, app_port: int) -> bool:
    parts = urlsplit(target if "://" in target else f"http://{target}")
    try:
        port = parts.port
    except ValueError:
        return False
    return parts.hostname in ("127.0.0.1", "localhost") and port == app_port and parts.path in ("", "/")


def serve_port(cli: str, host: str, app_port: int) -> tuple[Optional[int], bool]:
    """Where `tailscale serve` can put the App API: (port, already there?).
    (None, False) when all three HTTPS ports serve something else."""
    status = _json_of([cli, "serve", "status", "--json"]) or {}
    web = status.get("Web") or {}
    tcp = status.get("TCP") or {}
    for port in SERVE_PORTS:
        handlers = (web.get(f"{host}:{port}") or {}).get("Handlers") or {}
        root = handlers.get("/") or {}
        if _proxies_to(str(root.get("Proxy") or ""), app_port) and len(handlers) == 1:
            return port, True
    for port in SERVE_PORTS:
        if str(port) not in tcp and f"{host}:{port}" not in web:
            return port, False
    return None, False


def https_url(host: str, port: int) -> str:
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


def run_serve(cli: str, port: int, app_port: int) -> bool:
    """`tailscale serve --bg`, its output on the terminal (it may print a link to
    turn HTTPS on for the tailnet and wait for it)."""
    argv = [cli, "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{app_port}"]
    say("$ tailscale " + " ".join(argv[1:]))
    try:
        done = RUN(argv, timeout=300)
    except subprocess.TimeoutExpired:
        return False
    except OSError as exc:
        say(f"Could not run tailscale: {exc}")
        return False
    return done.returncode == 0


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def toml_str(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


_BARE = re.compile(r"[A-Za-z0-9_./:@%+,=~-]*")


def env_value(name: str, value: str) -> str:
    """A value as python-dotenv reads it back unchanged."""
    if "\n" in value or "\r" in value:
        raise SetupError(f"{name}: one line only")
    if _BARE.fullmatch(value):
        return value
    if "'" not in value:
        return f"'{value}'"  # literal: no escapes, no ${VAR}
    if not any(c in value for c in '"\\$'):
        return f'"{value}"'  # nothing in it that double quotes would change
    raise SetupError(f"{name}: a value with a ' and one of \" \\ $ is not supported")


def config_text(*, public_url: str, files_path: Optional[str], has_rg: bool, today: str) -> str:
    if files_path and has_rg:
        search = f"files_path = {toml_str(files_path)}"
    elif files_path:
        search = (
            f"# files_path = {toml_str(files_path)}   # needs ripgrep (rg): "
            "brew install ripgrep / apt install ripgrep"
        )
    else:
        search = '# files_path = "/path/to/your/graph"   # needs ripgrep (rg)'
    return f"""\
# logseq-mcp config, written by `kvali init` on {today}.
# Every key is optional; the example with every option and its default:
# {REPO}/blob/main/examples/config.toml
# Secrets are in the `env` file next to this one, never here. After a change,
# restart the server (`kvali init` prints how).

[write]
# Agents write only under this namespace (and through the journal channels below).
agent_write_prefix = "byAgent"

[search]
# Your graph folder, for full-text search over its files.
{search}

[blacklist]
# Pages (and their subpages) that agents and the app never see; mentions are redacted.
pages = []

[tasks]
# Let agents change a task's TODO/DOING/DONE (set_task_status).
allow_status_change = false
# Tag roots under which agents may add the tasks you approved to your journal,
# e.g. ["_work", "_study"]. Empty: off.
journal_tags = []

[audit_log]
# A line in today's journal for every write an agent makes.
enabled = true

[worklog]
# Agents log their work in today's journal ("HH:MM text" under #_worklog), filed
# by project: the pages directly under _work/ (_work/acme). An agent signs as
# <runtime>/<name> and must have its page under _agents/ (_agents/claude/scout);
# the Kvali app creates one with Agents → +. The app's Agents tab and agent memory
# are built on this.
enabled = true
namespace = "_work"
root_block = "#_worklog"
exclude = ["archive"]
archive = ["archive"]
agent_namespace = "_agents"

[memory]
# Agent memory ({REPO}/blob/main/docs/memory.md): how many pages an agent may pin
# for itself, and the size of the context a session starts with, in characters.
max_pins = 10
context_chars = 6000
# Notes for every agent; agents add to this page only after you say yes.
shared_page = "byAgent/shared"

[app]
# The server's HTTPS address as the phone reaches it; `kvali pair` puts it in the QR.
public_url = {toml_str(public_url)}
# The app's sections that are on (default: all):
# tabs = ["today", "tasks", "cards", "agents", "search"]

# Week plan: without a [queries.week_plan] the app shows a default plan instead —
# DOING/NOW and what is coming up within soon_days. A week plan of your own: see
# [plans] and [queries.week_plan] in the example config.
# [plans]
# soon_days = 7
"""


def env_text(values: dict[str, str], today: str) -> str:
    lines = [
        f"# logseq-mcp settings and secrets, written by `kvali init` on {today}.",
        "# Owner-only: never commit or share this file. The server reads it",
        "# (mcp-server-logseq --env-file <this file>); so does `kvali`, by itself.",
    ]
    notes = {
        "LOGSEQ_API_TOKEN": "# Logseq's HTTP API token (the server → Logseq).",
        "LOGSEQ_MCP_HTTP_TOKEN": (
            "# Agents send this as `Authorization: Bearer <token>` to the MCP endpoint."
        ),
        "LOGSEQ_MCP_HOST": "# 127.0.0.1: only this computer reaches the MCP endpoint.",
        "LOGSEQ_MCP_APP_HOST": "# The App API; the phone reaches it through the HTTPS address.",
    }
    for name, value in values.items():
        if name in notes:
            lines.append(notes[name])
        lines.append(f"{name}={env_value(name, value)}")
    lines += [
        "# Optional: a Tailscale OAuth client (scopes auth_keys, devices:core) puts a",
        "# one-time Tailscale key in the pairing QR, so the phone needs no Tailscale app.",
        f"# {tailscale.ENV_CLIENT_ID}=",
        f"# {tailscale.ENV_CLIENT_SECRET}=",
    ]
    return "\n".join(lines) + "\n"


def update_env(path: Path, values: dict[str, str]) -> None:
    """Set `values` in an existing env file, keeping its other lines (owner-only)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    left = dict(values)
    for i, line in enumerate(lines):
        name = line.split("=", 1)[0].strip()
        if "=" in line and name in left:
            lines[i] = f"{name}={env_value(name, left.pop(name))}"
    lines += [f"{name}={env_value(name, value)}" for name, value in left.items()]
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def write_file(path: Path, text: str, *, mode: int, force: bool) -> Optional[Path]:
    """Write `text` to a new file with `mode`; with `force` an existing one is moved
    to `<name>.bak` first (returned). The file never exists with a wider mode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = None
    if path.exists():
        if not force:
            raise SetupError(f"{path} exists")
        backup = path.with_name(path.name + ".bak")
        os.replace(path, backup)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return backup


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


def server_program() -> Path:
    """`mcp-server-logseq` next to this interpreter (the same install as `kvali`)."""
    here = Path(sys.executable).parent / "mcp-server-logseq"
    if here.exists():
        return here
    found = WHICH("mcp-server-logseq")
    if found:
        return Path(found)
    raise SetupError("mcp-server-logseq is not installed next to kvali")


def ephemeral(program: Path) -> bool:
    """Run through `uvx`: its environment lives in uv's cache and may go away."""
    return any(part.startswith("archive-v") for part in program.parts)


def launchd_paths() -> tuple[Path, Path]:
    home = HOME()
    return (
        home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist",
        home / "Library" / "Logs" / "logseq-mcp.log",
    )


def launchd_plist(program: Path, env_file: Path, log: Path) -> bytes:
    path = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    rg = WHICH("rg")
    if rg and str(Path(rg).parent) not in path:
        path.insert(0, str(Path(rg).parent))  # file search runs ripgrep
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [str(program), "--env-file", str(env_file)],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "EnvironmentVariables": {"PATH": ":".join(path)},
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }
    )


def systemd_path() -> Path:
    base = os.getenv("XDG_CONFIG_HOME") or str(HOME() / ".config")
    return Path(base) / "systemd" / "user" / SYSTEMD_UNIT


def _quote_systemd(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def systemd_unit(program: Path, env_file: Path) -> str:
    return (
        "[Unit]\n"
        "Description=logseq-mcp: MCP server and the Kvali App API\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"ExecStart={_quote_systemd(str(program))} --env-file {_quote_systemd(str(env_file))}\n"
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _run_quiet(argv: list[str]) -> subprocess.CompletedProcess:
    return RUN(argv, capture_output=True, text=True, timeout=30)


def launchd_loaded() -> bool:
    return _run_quiet(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]).returncode == 0


def install_launchd(program: Path, env_file: Path) -> Path:
    """Write the agent and (re)load it; returns the log file."""
    plist, log = launchd_paths()
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    target = f"gui/{os.getuid()}"
    if launchd_loaded():
        _run_quiet(["launchctl", "bootout", f"{target}/{LAUNCHD_LABEL}"])
        for _ in range(20):  # bootout finishes in the background
            if not launchd_loaded():
                break
            SLEEP(0.25)
    tmp = plist.with_name(plist.name + ".tmp")
    tmp.write_bytes(launchd_plist(program, env_file, log))
    os.chmod(tmp, 0o644)
    os.replace(tmp, plist)
    done = _run_quiet(["launchctl", "bootstrap", target, str(plist)])
    if done.returncode != 0:
        raise SetupError(f"launchctl bootstrap failed: {(done.stderr or done.stdout).strip()}")
    return log


def install_systemd(program: Path, env_file: Path) -> None:
    unit = systemd_path()
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(systemd_unit(program, env_file), encoding="utf-8")
    for argv in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", SYSTEMD_UNIT],
        ["systemctl", "--user", "restart", SYSTEMD_UNIT],
    ):
        done = _run_quiet(argv)
        if done.returncode != 0:
            raise SetupError(f"{' '.join(argv)} failed: {(done.stderr or done.stdout).strip()}")


def service_running() -> bool:
    if PLATFORM == "darwin":
        return launchd_loaded()
    if PLATFORM.startswith("linux") and WHICH("systemctl"):
        return _run_quiet(["systemctl", "--user", "is-active", "--quiet", SYSTEMD_UNIT]).returncode == 0
    return False


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_for_app_api(app_port: int, tries: int = 40) -> bool:
    """The App API answers within `tries` half-seconds (401 without a token is an answer)."""
    url = f"http://127.0.0.1:{app_port}/app/v1/meta"
    for attempt in range(tries):
        try:
            with httpx.Client(timeout=2.0, transport=TRANSPORT) as http:
                if http.get(url).status_code in (200, 401):
                    return True
        except httpx.RequestError:
            pass
        if attempt + 1 < tries:
            SLEEP(0.5)
    return False


def tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def add_parser(commands: argparse._SubParsersAction) -> None:
    init = commands.add_parser(
        "init",
        help="set up the server on this computer: Logseq, config, autostart, a phone",
        description=(
            "Set up logseq-mcp on this computer: check Logseq's HTTP API, write the "
            "config and an owner-only env file, start the server at login, give the "
            "App API an HTTPS address (Tailscale or your own) and pair a phone. "
            "Asks before every change to the system."
        ),
    )
    init.add_argument("--logseq-url", help=f"Logseq's HTTP API (default: LOGSEQ_API_URL, else {DEFAULT_LOGSEQ_URL})")
    init.add_argument("--public-url", help="the server's HTTPS address for the phone (skips the Tailscale step)")
    init.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"MCP port on 127.0.0.1 (default {DEFAULT_PORT})")
    init.add_argument("--app-port", type=int, default=DEFAULT_APP_PORT, help=f"App API port on 127.0.0.1 (default {DEFAULT_APP_PORT})")
    init.add_argument("--config", help=f"config file to write (default {default_config_path()}); the env file goes next to it")
    init.add_argument("--no-service", action="store_true", help="don't start the server at login")
    init.add_argument("--no-pair", action="store_true", help="don't pair a phone now")
    init.add_argument("-y", "--yes", action="store_true", help="yes to every question (no prompts)")
    init.add_argument("--force", action="store_true", help="rewrite existing config and env files (old ones kept as .bak)")


def _check_port(value: int, flag: str) -> None:
    if not 0 < value < 65536:
        raise SetupError(f"{flag} must be 1–65535")


def _ask_logseq(ask: Asker, url: str, token: str) -> tuple[str, str, Graph]:
    """Ask until Logseq answers (or the user gives up with Ctrl+C)."""
    while True:
        if not token:
            token = ask.secret("Logseq HTTP API token")
            if not token:
                continue
        try:
            return url, token, check_logseq(url, token)
        except SetupError as exc:
            say(f"✗ {exc}")
            if ask.yes:
                raise SetupError("Logseq is not ready (see above)") from None
            if str(exc) == TOKEN_REFUSED:
                token = ""
            else:  # fix it in Logseq, then Enter (or a corrected address)
                url = ask.text("Logseq HTTP API address (Enter: check again, Ctrl+C: stop)", url)


def _ask_public_url(ask: Asker, app_port: int) -> str:
    """The App API's HTTPS address: `tailscale serve` when Tailscale is up, else asked."""
    from .cli import Failed, public_url

    cli = tailscale_cli()
    host = tailnet_name(cli) if cli else None
    if host:
        port, there = serve_port(cli, host, app_port)
        if port is not None and there:
            url = https_url(host, port)
            say(f"✓ Tailscale already serves the App API at {url}")
            return url
        if port is not None:
            url = https_url(host, port)
            say(
                f"Tailscale is running here ({host}). `tailscale serve` can give the App API "
                f"the address {url}: reachable only from your tailnet, with a certificate "
                "Tailscale gets and renews (the name goes into the public certificate log)."
            )
            if ask.confirm(f"Serve the App API at {url}?"):
                if run_serve(cli, port, app_port):
                    say(f"✓ {url} → http://127.0.0.1:{app_port}")
                    return url
                say(
                    "✗ tailscale serve did not finish. Turn on HTTPS for your tailnet (the "
                    "link above, or admin console → DNS → HTTPS certificates) and run:\n"
                    f"  tailscale serve --bg --https={port} http://127.0.0.1:{app_port}\n"
                    f"then set [app] public_url = \"{url}\" in the config."
                )
                return ""
        else:
            say(f"Tailscale serve already uses ports {', '.join(map(str, SERVE_PORTS))} on {host}.")
    else:
        say(
            "The phone reaches the server over HTTPS. Two ways: Tailscale (install it here "
            "and on the phone, then run kvali init again), or your own address — a reverse "
            f"proxy or tunnel with a trusted certificate forwarding to http://127.0.0.1:{app_port}."
        )
    while True:
        raw = ask.text("The server's HTTPS address (empty: later, in the config)", "")
        if not raw:
            return ""
        try:
            return public_url(raw)
        except Failed as exc:
            say(f"✗ {exc}")
            if ask.yes:
                return ""


def run_init(args: argparse.Namespace) -> int:
    for name in ("httpx", "httpcore"):  # their request lines are noise here
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        return _init(args)
    except SetupError as exc:
        print(f"kvali init: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nkvali init: stopped; what was done so far stays.", file=sys.stderr)
        return 130


def _init(args: argparse.Namespace) -> int:
    if not args.yes and not sys.stdin.isatty():
        raise SetupError("not a terminal: run it in a terminal, or pass --yes")
    _check_port(args.port, "--port")
    _check_port(args.app_port, "--app-port")
    if args.port == args.app_port:
        raise SetupError("--port and --app-port must differ")
    ask = Asker(args.yes)
    today = datetime.date.today().isoformat()
    config_path = Path(args.config).expanduser() if args.config else default_config_path()
    env_path = config_path.with_name("env")
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else default_state_dir()
    from .cli import Failed, public_url

    say("Setting up logseq-mcp: the MCP server for your agents and the Kvali app's API.")

    # 1. Logseq ---------------------------------------------------------------
    step("Logseq")
    existing = {}
    if env_path.exists() and not args.force:
        existing = {k: v or "" for k, v in dotenv_values(env_path).items()}
        say(f"Using {env_path} (exists; --force writes a new one).")
    url = (
        args.logseq_url
        or existing.get("LOGSEQ_API_URL")
        or os.getenv("LOGSEQ_API_URL")
        or (DEFAULT_LOGSEQ_URL if (existing or ask.yes) else ask.text("Logseq HTTP API address", DEFAULT_LOGSEQ_URL))
    )
    token = existing.get("LOGSEQ_API_TOKEN") or os.getenv("LOGSEQ_API_TOKEN", "")
    if token and not existing:
        say("Logseq token: from LOGSEQ_API_TOKEN.")
    url, token, graph = _ask_logseq(ask, url, token)
    say(f"✓ Logseq answers: graph {graph.name!r}" + (f" at {graph.path}" if graph.path else ""))
    if existing:
        changed = {
            name: value
            for name, value in (("LOGSEQ_API_URL", url), ("LOGSEQ_API_TOKEN", token))
            if existing.get(name) != value
        }
        if changed:
            update_env(env_path, changed)
            say(f"✓ updated {', '.join(changed)} in {env_path}")
        try:
            port = int(existing.get("LOGSEQ_MCP_PORT") or args.port)
            app_port = int(existing.get("LOGSEQ_MCP_APP_PORT") or args.app_port)
        except ValueError:
            raise SetupError(f"{env_path}: a port is not a number") from None
    else:
        port, app_port = args.port, args.app_port

    # 2. The phone's way in ---------------------------------------------------
    step("The phone's way in (HTTPS)")
    if config_path.exists() and not args.force:
        try:
            app = load_config(config_path).app
        except ConfigError as exc:
            raise SetupError(f"{config_path}: {exc}") from None
        url_for_phone = app.public_url
        say(f"Using {config_path} (exists; --force writes a new one).")
        if url_for_phone:
            say(f"Its address for the phone: {url_for_phone}")
        else:
            say("It has no [app] public_url yet: add the server's HTTPS address there.")
            if args.public_url:
                try:
                    url_for_phone = public_url(args.public_url)
                except Failed as exc:
                    raise SetupError(str(exc)) from None
    elif args.public_url:
        try:
            url_for_phone = public_url(args.public_url)
        except Failed as exc:
            raise SetupError(str(exc)) from None
        say(f"Address for the phone: {url_for_phone}")
    else:
        url_for_phone = _ask_public_url(ask, app_port)

    # 3. Files ----------------------------------------------------------------
    step("Files")
    if not (config_path.exists() and not args.force):
        has_rg = WHICH("rg") is not None
        files_path = graph.path if graph.path and Path(graph.path).is_dir() else None
        text = config_text(public_url=url_for_phone, files_path=files_path, has_rg=has_rg, today=today)
        backup = write_file(config_path, text, mode=0o644, force=args.force)
        try:
            load_config(config_path)
        except ConfigError as exc:  # pragma: no cover - the template is tested
            raise SetupError(f"the written config does not load: {exc}") from None
        say(f"✓ config: {config_path}" + (f" (old one: {backup})" if backup else ""))
    if not existing:
        values = {
            "LOGSEQ_API_URL": url,
            "LOGSEQ_API_TOKEN": token,
            "LOGSEQ_MCP_HTTP_TOKEN": secrets.token_urlsafe(32),
            "LOGSEQ_MCP_TRANSPORT": "streamable-http",
            "LOGSEQ_MCP_HOST": "127.0.0.1",
            "LOGSEQ_MCP_PORT": str(port),
            "LOGSEQ_MCP_APP_HOST": "127.0.0.1",
            "LOGSEQ_MCP_APP_PORT": str(app_port),
            "LOGSEQ_MCP_CONFIG": str(config_path),
            "LOGSEQ_MCP_STATE_DIR": str(state_dir),
        }
        backup = write_file(env_path, env_text(values, today), mode=0o600, force=args.force)
        say(f"✓ secrets: {env_path} (owner-only)" + (f" (old one: {backup})" if backup else ""))
    try:
        store = DeviceStore(state_dir)
    except StateError as exc:
        raise SetupError(str(exc)) from None
    say(f"✓ state: {store.path}")

    # 4. The server -----------------------------------------------------------
    step("The server")
    running = False
    log: Optional[Path] = None
    service = PLATFORM == "darwin" or (PLATFORM.startswith("linux") and WHICH("systemctl"))
    manual = f"mcp-server-logseq --env-file {env_path}"
    if args.no_service:
        say(f"Start it yourself: {manual}")
    elif not service:
        say(f"No launchd or systemd here: start it yourself, e.g. at login: {manual}")
    else:
        ours = service_running()
        busy = [p for p in (port, app_port) if port_busy(p)] if not ours else []
        if busy:
            raise SetupError(
                f"port {', '.join(map(str, busy))} on 127.0.0.1 is in use by another program: "
                "stop it, or run kvali init --force --port N --app-port M"
            )
        program = server_program()
        if ephemeral(program):
            raise SetupError(
                "kvali runs from uvx's cache, which can go away; install it first:\n"
                f"  uv tool install git+{REPO}\n  kvali init"
            )
        how = "launchd" if PLATFORM == "darwin" else "a systemd user unit"
        if ask.confirm(f"Start the server now and at every login ({how})?"):
            if PLATFORM == "darwin":
                log = install_launchd(program, env_path)
            else:
                install_systemd(program, env_path)
            say("Waiting for the server…")
            running = wait_for_app_api(app_port)
            if running:
                say(f"✓ the server runs: MCP http://127.0.0.1:{port}/mcp, App API http://127.0.0.1:{app_port}/app/v1")
            else:
                where = f"its log, {log}" if log else f"journalctl --user -u {SYSTEMD_UNIT}"
                say(f"✗ the server did not answer within 20 s; see {where}")
                if log:
                    say(tail(log))
        else:
            say(f"Start it yourself: {manual}")

    # 5. A phone --------------------------------------------------------------
    pair_later = args.no_pair  # said in Done; the phone step says it itself otherwise
    if not args.no_pair:
        step("The phone")
        if not url_for_phone:
            say("Pair later, once the config has [app] public_url: kvali pair --name iPhone")
        elif not running:
            say("Pair once the server runs: kvali pair --name iPhone")
        elif not ask.confirm("Pair a phone now (Kvali app: scan the QR with the camera)?"):
            pair_later = True
        else:
            name = ask.text("Device name", "iPhone")
            from .cli import _is_tailnet, _pair

            keyless = tailscale.from_env() is None
            pair_args = argparse.Namespace(
                name=name, platform="ios", ttl=600, url=url_for_phone, no_key=keyless
            )
            if keyless and _is_tailnet(url_for_phone):
                say("The phone needs the Tailscale app, signed in to the same tailnet.")

            try:
                _pair(store, pair_args, app=AppCfg(public_url=url_for_phone))
            except (Failed, StateError) as exc:
                raise SetupError(str(exc)) from None

    # Done ----------------------------------------------------------------------
    step("Done")
    mcp_url = f"http://127.0.0.1:{port}/mcp"
    say("Agents on this computer — Claude Code:")
    say(
        f"  claude mcp add logseq --scope user --transport http {mcp_url} \\\n"
        f"    --header \"Authorization: Bearer $(sed -n 's/^LOGSEQ_MCP_HTTP_TOKEN=//p' {env_path})\""
    )
    say("  (other harnesses: the same URL and bearer token, from the env file)")
    say("New agent: Kvali app → Agents → +, then paste the text it gives into the agent's session.")
    if pair_later:
        say("A phone: kvali pair --name iPhone")
    if PLATFORM == "darwin" and log:
        say(
            f"Restart after a config change: launchctl kickstart -k gui/{os.getuid()}/{LAUNCHD_LABEL}"
            f"\nStop for good: launchctl bootout gui/{os.getuid()}/{LAUNCHD_LABEL} && rm {launchd_paths()[0]}"
        )
    elif running:
        say(
            f"Restart after a config change: systemctl --user restart {SYSTEMD_UNIT}\n"
            "To keep it running while you are logged out: loginctl enable-linger"
        )
    say("Logseq must stay open with its HTTP API server on: the server works through it.")
    return 0
