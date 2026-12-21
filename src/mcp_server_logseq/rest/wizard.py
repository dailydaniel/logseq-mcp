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
   settings and secrets, a fresh MCP token among them; the App API's state. On a
   re-run the env file decides (ports, state, tokens); a refused Logseq token or a
   missing setting is fixed in place, an empty `public_url` filled in. --force
   rewrites both files from scratch, keeping the old ones as backups and carrying
   over the MCP token, ports, state dir and lines added by hand.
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
import io
import json
import logging
import os
import plistlib
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time
import tomllib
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


@dataclass
class Tailnet:
    host: str  # this machine's MagicDNS name, mac.tailnet.ts.net
    https: bool  # HTTPS certificates are on for the tailnet


def tailnet(cli: str) -> Optional[Tailnet]:
    """This machine on its tailnet, when Tailscale is up."""
    status = _json_of([cli, "status", "--json"])
    if not status or status.get("BackendState") != "Running":
        return None
    name = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    if not name:
        return None
    return Tailnet(host=name, https=bool(status.get("CertDomains")))


def _proxies_to(target: str, app_port: int) -> bool:
    parts = urlsplit(target if "://" in target else f"http://{target}")
    try:
        port = parts.port
    except ValueError:
        return False
    return parts.hostname in ("127.0.0.1", "localhost") and port == app_port and parts.path in ("", "/")


@dataclass
class Serve:
    port: Optional[int]  # None: all three HTTPS ports serve something else
    there: bool = False  # it already serves the App API
    public: bool = False  # … through Funnel, to the whole internet


def serve_port(status: dict, host: str, app_port: int) -> Serve:
    """Where `tailscale serve` can put the App API, from `tailscale serve status --json`."""
    web = status.get("Web") or {}
    tcp = status.get("TCP") or {}
    funnel = status.get("AllowFunnel") or {}
    for port in SERVE_PORTS:
        handlers = (web.get(f"{host}:{port}") or {}).get("Handlers") or {}
        root = handlers.get("/") or {}
        if _proxies_to(str(root.get("Proxy") or ""), app_port) and len(handlers) == 1:
            return Serve(port, there=True, public=bool(funnel.get(f"{host}:{port}")))
    for port in SERVE_PORTS:
        if str(port) not in tcp and f"{host}:{port}" not in web:
            return Serve(port)
    return Serve(None)


def https_url(host: str, port: int) -> str:
    return f"https://{host}" if port == 443 else f"https://{host}:{port}"


def run_serve(cli: str, port: int, app_port: int) -> bool:
    """`tailscale serve --bg`, its output on the terminal (it may print a link to
    turn HTTPS on for the tailnet and wait for it)."""
    argv = [cli, "serve", "--bg", f"--https={port}", f"http://127.0.0.1:{app_port}"]
    say("$ " + " ".join(shlex.quote(a) for a in argv))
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
    # A JSON string is a TOML basic string, as long as characters outside the BMP
    # stay themselves: TOML has no surrogate-pair escapes.
    return json.dumps(value, ensure_ascii=False)


_BARE = re.compile(r"[A-Za-z0-9_./:@%+,=~-]*")


def env_value(name: str, value: str) -> str:
    """`value` written so that python-dotenv (the server's --env-file) reads it back
    unchanged, or a SetupError."""
    if "\n" in value or "\r" in value:
        raise SetupError(f"{name}: one line only")
    if "${" in value:  # dotenv expands ${VAR} even in single quotes
        raise SetupError(f"{name}: a value with '${{' can't go into the env file; choose another")
    if _BARE.fullmatch(value):
        text = value
    else:  # in single quotes dotenv reads \\ as \ and \' as '
        text = "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"
    back = dotenv_values(stream=io.StringIO(f"X={text}\n"), interpolate=False).get("X")
    if back != value:
        raise SetupError(f"{name}: this value can't be written to the env file unchanged")
    return text


def read_env(path: Path) -> dict[str, str]:
    return {k: v or "" for k, v in dotenv_values(path, interpolate=False).items()}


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


def env_key(line: str) -> Optional[str]:
    """The variable an env file line sets, or None (a comment, a blank line)."""
    text = line.strip()
    if not text or text.startswith("#") or "=" not in text:
        return None
    return text.split("=", 1)[0].strip().removeprefix("export ").strip() or None


def env_text(values: dict[str, str], extra: list[str], today: str) -> str:
    """The env file: the server's settings, then lines kept as they were from an older file."""
    lines = [
        f"# logseq-mcp settings and secrets, written by `kvali init` on {today}.",
        "# Owner-only: never commit or share this file. The server reads it",
        "# (mcp-server-logseq --env-file <this file>); so does `kvali`: by itself at",
        "# ~/.config/logseq-mcp/env, elsewhere with kvali --env-file <this file>.",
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
    if extra:
        lines.append("# Kept from the previous file:")
        lines += extra
    if tailscale.ENV_CLIENT_ID not in {env_key(line) for line in extra}:
        lines += [
            "# Optional: a Tailscale OAuth client (scopes auth_keys, devices:core) puts a",
            "# one-time Tailscale key in the pairing QR, so the phone needs no Tailscale app.",
            f"# {tailscale.ENV_CLIENT_ID}=",
            f"# {tailscale.ENV_CLIENT_SECRET}=",
        ]
    return "\n".join(lines) + "\n"


def update_env(path: Path, values: dict[str, str]) -> None:
    """Set `values` in an existing env file, keeping its other lines (owner-only)."""
    path = path.resolve()  # a symlinked file stays a symlink
    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    for i, line in enumerate(lines):
        name = env_key(line)
        if name in values:  # every line that sets it: dotenv reads the last one
            export = "export " if line.strip().startswith("export ") else ""
            lines[i] = f"{export}{name}={env_value(name, values[name])}"
            seen.add(name)
    lines += [f"{name}={env_value(name, value)}" for name, value in values.items() if name not in seen]
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def backup_name(path: Path) -> Path:
    """`<name>.bak-<time>`, never one that exists: a second --force keeps the first backup."""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{n}")
    return candidate


def write_file(path: Path, text: str, *, mode: int) -> Optional[Path]:
    """Write `text` to `path` with `mode`; an existing file is moved to a backup first
    (returned). The new file never exists with a wider mode."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = None
    if path.exists():
        backup = backup_name(path)
        os.replace(path, backup)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return backup


def restore(path: Path, backup: Optional[Path]) -> None:
    path.unlink(missing_ok=True)
    if backup is not None:
        os.replace(backup, path)


_EMPTY_URL = re.compile(r'^public_url = ""[ \t]*$', re.MULTILINE)


def set_public_url(config: Path, url: str) -> bool:
    """Fill the empty `public_url = ""` line a wizard-written config has; False when
    there is no such single line (a config written by hand)."""
    config = config.resolve()  # a symlinked file stays a symlink
    text = config.read_text(encoding="utf-8")
    if len(_EMPTY_URL.findall(text)) != 1:
        return False
    tmp = config.with_name(config.name + ".tmp")
    tmp.write_text(_EMPTY_URL.sub(lambda _: f"public_url = {toml_str(url)}", text), encoding="utf-8")
    try:
        if load_config(tmp).app.public_url != url:
            raise ConfigError("public_url did not take")
    except ConfigError:
        tmp.unlink(missing_ok=True)
        return False
    os.chmod(tmp, stat.S_IMODE(config.stat().st_mode))
    os.replace(tmp, config)
    return True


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


def service_supported() -> bool:
    return PLATFORM == "darwin" or (PLATFORM.startswith("linux") and WHICH("systemctl") is not None)


def _service_path() -> list[str]:
    path = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    rg = WHICH("rg")
    if rg and str(Path(rg).parent) not in path:
        path.insert(0, str(Path(rg).parent))  # file search runs ripgrep
    return path


def launchd_paths() -> tuple[Path, Path]:
    home = HOME()
    return (
        home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist",
        home / "Library" / "Logs" / "logseq-mcp.log",
    )


def launchd_plist(program: Path, env_file: Path, log: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [str(program), "--env-file", str(env_file)],
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "EnvironmentVariables": {"PATH": ":".join(_service_path())},
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }
    )


def systemd_path() -> Path:
    base = os.getenv("XDG_CONFIG_HOME") or str(HOME() / ".config")
    return Path(base) / "systemd" / "user" / SYSTEMD_UNIT


def _systemd_quote(value: str, *, dollar: bool = True) -> str:
    """A quoted word for a unit file: C escapes, % doubled, and $ doubled where systemd
    expands it (ExecStart=, not Environment=)."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if dollar:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


def systemd_unit(program: Path, env_file: Path) -> str:
    return (
        "[Unit]\n"
        "Description=logseq-mcp: MCP server and the Kvali App API\n\n"
        "[Service]\n"
        f"Environment={_systemd_quote('PATH=' + ':'.join(_service_path()), dollar=False)}\n"
        f"ExecStart={_systemd_quote(str(program))} --env-file {_systemd_quote(str(env_file))}\n"
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _run_quiet(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return RUN(argv, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 1, "", str(exc))


def launchd_loaded() -> bool:
    return _run_quiet(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]).returncode == 0


def install_launchd(program: Path, env_file: Path) -> None:
    """Write the agent and (re)load it."""
    plist, log = launchd_paths()
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    target = f"gui/{os.getuid()}"
    if launchd_loaded():
        _run_quiet(["launchctl", "bootout", f"{target}/{LAUNCHD_LABEL}"])
        for _ in range(40):  # bootout finishes in the background
            if not launchd_loaded():
                break
            SLEEP(0.25)
    tmp = plist.with_name(plist.name + ".tmp")
    tmp.write_bytes(launchd_plist(program, env_file, log))
    os.chmod(tmp, 0o644)
    os.replace(tmp, plist)
    done = _run_quiet(["launchctl", "bootstrap", target, str(plist)])
    if done.returncode != 0:  # once more: a slow bootout fails the first try
        SLEEP(1.0)
        done = _run_quiet(["launchctl", "bootstrap", target, str(plist)])
    if done.returncode != 0:
        raise SetupError(
            f"launchctl bootstrap failed: {(done.stderr or done.stdout).strip()}\n"
            "launchd starts it in your login session: run kvali init in a terminal on the "
            "Mac itself (not over SSH), or pass --no-service and start the server yourself."
        )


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


def log_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def log_since(path: Path, offset: int, lines: int = 15) -> str:
    """The last `lines` lines written to the log after `offset`."""
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def stop_commands() -> str:
    if PLATFORM == "darwin":
        plist = launchd_paths()[0]
        return (
            f"launchctl bootout gui/{os.getuid()}/{LAUNCHD_LABEL} && rm {shlex.quote(str(plist))}"
        )
    return (
        f"systemctl --user disable --now {SYSTEMD_UNIT} && "
        f"rm {shlex.quote(str(systemd_path()))}"
    )


def restart_command() -> str:
    if PLATFORM == "darwin":
        return f"launchctl kickstart -k gui/{os.getuid()}/{LAUNCHD_LABEL}"
    return f"systemctl --user restart {SYSTEMD_UNIT}"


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
            "Asks before every change to the system; run it again any time."
        ),
    )
    init.add_argument("--logseq-url", help=f"Logseq's HTTP API (default: LOGSEQ_API_URL, else {DEFAULT_LOGSEQ_URL})")
    init.add_argument("--public-url", help="the server's HTTPS address for the phone (skips the Tailscale step)")
    init.add_argument("--port", type=int, help=f"MCP port on 127.0.0.1 (default {DEFAULT_PORT})")
    init.add_argument("--app-port", type=int, help=f"App API port on 127.0.0.1 (default {DEFAULT_APP_PORT})")
    init.add_argument(
        "--config",
        help=f"config file (default: LOGSEQ_MCP_CONFIG, else {default_config_path()}); the env file is next to it",
    )
    init.add_argument("--no-service", action="store_true", help="don't start the server at login")
    init.add_argument("--no-pair", action="store_true", help="don't pair a phone now")
    init.add_argument("-y", "--yes", action="store_true", help="yes to every question (no prompts)")
    init.add_argument(
        "--force", action="store_true",
        help=(
            "rewrite the config and env files from scratch (the old ones are kept as backups; "
            "the MCP token, ports, state and lines you added to env are carried over)"
        ),
    )


def _port(value: Optional[int], flag: str) -> Optional[int]:
    if value is not None and not 0 < value < 65536:
        raise SetupError(f"{flag} must be 1–65535")
    return value


def _ports(args: argparse.Namespace, existing: dict[str, str], env_path: Path) -> tuple[int, int]:
    """The flag on a first run or with --force; otherwise what the env file says (a
    different flag is an error rather than silently ignored)."""
    chosen = []
    for flag, given, name, default in (
        ("--port", _port(args.port, "--port"), "LOGSEQ_MCP_PORT", DEFAULT_PORT),
        ("--app-port", _port(args.app_port, "--app-port"), "LOGSEQ_MCP_APP_PORT", DEFAULT_APP_PORT),
    ):
        try:
            old = int(existing[name]) if existing.get(name) else None
        except ValueError:
            raise SetupError(f"{env_path}: {name} is not a number") from None
        if given is not None and old is not None and given != old and not args.force:
            raise SetupError(
                f"{env_path} sets {name}={old}; to change it: kvali init --force {flag} {given}"
            )
        chosen.append(given if given is not None else old if old is not None else default)
    if chosen[0] == chosen[1]:
        raise SetupError("the MCP port and the App API port must differ")
    return chosen[0], chosen[1]


def _state_dir(args: argparse.Namespace, existing: dict[str, str], env_path: Path) -> Path:
    """The env file's state dir on a re-run: the server uses that one, so pairing
    codes must go there too."""
    given = Path(args.state_dir).expanduser() if args.state_dir else None
    old = existing.get("LOGSEQ_MCP_STATE_DIR")
    if old:
        old_path = Path(old).expanduser()
        if given is not None and given != old_path and not args.force:
            raise SetupError(
                f"{env_path} sets LOGSEQ_MCP_STATE_DIR={old}; to change it: "
                f"kvali --state-dir {shlex.quote(str(given))} init --force"
            )
        return given or old_path
    return given or default_state_dir()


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
    net = tailnet(cli) if cli else None
    status = _json_of([cli, "serve", "status", "--json"]) if cli and net else None
    if net and status is not None:
        serve = serve_port(status, net.host, app_port)
        url = https_url(net.host, serve.port) if serve.port is not None else ""
        if serve.there:
            say(f"✓ Tailscale already serves the App API at {url}")
            if serve.public:
                say("  Note: through Funnel, so it is reachable from the whole internet.")
            return url
        if serve.port is None:
            say(f"Tailscale serve already uses ports {', '.join(map(str, SERVE_PORTS))} on {net.host}.")
        else:
            say(
                f"Tailscale is running here ({net.host}). `tailscale serve` can give the App API "
                f"the address {url}: reachable only from your tailnet, with a certificate "
                "Tailscale gets and renews (the name goes into the public certificate log)."
            )
            if not net.https:
                say(
                    "HTTPS certificates are off for your tailnet: turn them on in the admin "
                    "console (DNS → HTTPS Certificates); tailscale serve also prints a link."
                )
            manual = (
                f"  {shlex.quote(cli)} serve --bg --https={serve.port} http://127.0.0.1:{app_port}\n"
                f"then run kvali init again."
            )
            if not net.https and ask.yes:
                say(f"Skipped with --yes (it would wait for that). Once they are on:\n{manual}")
                return ""
            if ask.confirm(f"Serve the App API at {url}?"):
                if run_serve(cli, serve.port, app_port):
                    say(f"✓ {url} → http://127.0.0.1:{app_port}")
                    return url
                hint = (
                    " On Linux it may need root: sudo tailscale set --operator=$USER."
                    if PLATFORM.startswith("linux") else ""
                )
                say(f"✗ tailscale serve did not finish.{hint} Run it yourself:\n{manual}")
                return ""
    elif net:
        say("Could not read `tailscale serve status`; not touching Tailscale.")
    else:
        say(
            "The phone reaches the server over HTTPS. Two ways: Tailscale (install it here "
            "and on the phone, then run kvali init again), or your own address — a reverse "
            f"proxy or tunnel with a trusted certificate forwarding to http://127.0.0.1:{app_port}."
        )
    while True:
        raw = ask.text("The server's HTTPS address (empty: later, run kvali init again)", "")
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


REQUIRED_ENV = (
    "LOGSEQ_API_URL", "LOGSEQ_API_TOKEN", "LOGSEQ_MCP_HTTP_TOKEN", "LOGSEQ_MCP_TRANSPORT",
    "LOGSEQ_MCP_HOST", "LOGSEQ_MCP_PORT", "LOGSEQ_MCP_APP_HOST", "LOGSEQ_MCP_APP_PORT",
    "LOGSEQ_MCP_CONFIG", "LOGSEQ_MCP_STATE_DIR",
)


def _init(args: argparse.Namespace) -> int:
    from .cli import Failed, _pair, public_url

    if not args.yes and not sys.stdin.isatty():
        raise SetupError("not a terminal: run it in a terminal, or pass --yes")
    ask = Asker(args.yes)
    today = datetime.date.today().isoformat()
    config_path = Path(args.config or os.getenv("LOGSEQ_MCP_CONFIG") or default_config_path()).expanduser().absolute()
    env_path = config_path.with_name("env")
    env_exists = env_path.exists()
    config_existed = config_path.exists()
    from .cli import default_env_file

    kvali = "kvali" if env_path == default_env_file() else f"kvali --env-file {shlex.quote(str(env_path))}"
    pair_cmd = f"{kvali} pair --name iPhone"
    existing = read_env(env_path) if env_exists else {}
    port, app_port = _ports(args, existing, env_path)
    state_dir = _state_dir(args, existing, env_path)
    for name in (tailscale.ENV_CLIENT_ID, tailscale.ENV_CLIENT_SECRET):
        if existing.get(name) and not os.getenv(name):
            os.environ[name] = existing[name]  # an OAuth client added to the env file

    # Everything that can stop the service step is checked before anything changes.
    service = not args.no_service and service_supported()
    ours = service and service_running()
    program: Optional[Path] = None
    if service:
        if not ours:
            busy = [p for p in (port, app_port) if port_busy(p)]
            if busy:
                raise SetupError(
                    f"port {', '.join(map(str, busy))} on 127.0.0.1 is in use by another "
                    "program (another logseq-mcp?): stop it, choose other ports (--port, "
                    "--app-port), or pass --no-service"
                )
        program = server_program()
        if ephemeral(program):
            raise SetupError(
                "kvali runs from uvx's cache, which can go away; install it first:\n"
                f"  uv tool install --python 3.12 git+{REPO}\n  kvali init"
            )

    say("Setting up logseq-mcp: the MCP server for your agents and the Kvali app's API.")

    # 1. Logseq ---------------------------------------------------------------
    step("Logseq")
    if env_exists:
        say(f"Using {env_path}" + (" (--force: rewriting it)." if args.force else "."))
    url = (
        args.logseq_url
        or existing.get("LOGSEQ_API_URL")
        or os.getenv("LOGSEQ_API_URL")
        or (DEFAULT_LOGSEQ_URL if ask.yes else ask.text("Logseq HTTP API address", DEFAULT_LOGSEQ_URL))
    )
    token = existing.get("LOGSEQ_API_TOKEN") or ""
    if token:
        say("Logseq token: from the env file.")
    elif os.getenv("LOGSEQ_API_TOKEN"):
        token = os.environ["LOGSEQ_API_TOKEN"]
        say("Logseq token: from LOGSEQ_API_TOKEN.")
    url, token, graph = _ask_logseq(ask, url, token)
    say(f"✓ Logseq answers: graph {graph.name!r}" + (f" at {graph.path}" if graph.path else ""))
    for name, value in (("LOGSEQ_API_URL", url), ("LOGSEQ_API_TOKEN", token)):
        env_value(name, value)  # can it go into the env file? (before any file is written)

    # 2. The phone's way in ---------------------------------------------------
    step("The phone's way in (HTTPS)")
    old_app: Optional[AppCfg] = None
    if config_path.exists():
        try:
            old_app = load_config(config_path).app
        except ConfigError as exc:
            if not args.force:
                raise SetupError(f"{config_path}: {exc}\n(kvali init --force writes a new one)") from None
        if not args.force:
            say(f"Using {config_path}.")
    current = old_app.public_url if old_app else ""
    if args.public_url and (args.force or not current):
        try:
            url_for_phone = public_url(args.public_url)
        except Failed as exc:
            raise SetupError(str(exc)) from None
        say(f"The address for the phone: {url_for_phone}")
    elif current:
        url_for_phone = current
        say(f"The address for the phone: {current}")
        if args.public_url:
            try:
                differs = public_url(args.public_url) != current
            except Failed:
                differs = True
            if differs:
                say(f"--public-url is not used: the config has one; change [app] public_url in {config_path}.")
    else:
        url_for_phone = _ask_public_url(ask, app_port)

    # 3. Files ----------------------------------------------------------------
    step("Files")
    changed = False
    if not config_path.exists() or args.force:
        files_path = graph.path if graph.path and Path(graph.path).is_dir() else None
        if files_path is not None:
            try:
                files_path.encode("utf-8")
            except UnicodeEncodeError:
                files_path = None
        text = config_text(
            public_url=url_for_phone, files_path=files_path, has_rg=WHICH("rg") is not None, today=today
        )
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:  # pragma: no cover - the template is tested
            raise SetupError(f"could not write a valid config: {exc}") from None
        backup = write_file(config_path, text, mode=0o644)
        try:
            load_config(config_path)
        except ConfigError as exc:  # pragma: no cover - the template is tested
            restore(config_path, backup)
            raise SetupError(f"the written config does not load: {exc}") from None
        say(f"✓ config: {config_path}" + (f" (the old one: {backup.name})" if backup else ""))
        changed = True
    elif not current and url_for_phone:
        if set_public_url(config_path, url_for_phone):
            say(f"✓ config: [app] public_url = {url_for_phone}")
            changed = True
        else:
            say(f"Add this line to [app] in {config_path}:\n  public_url = {toml_str(url_for_phone)}")
    app = load_config(config_path).app  # what pairing uses (its tailscale_tag included)

    values = {
        "LOGSEQ_API_URL": url,
        "LOGSEQ_API_TOKEN": token,
        "LOGSEQ_MCP_HTTP_TOKEN": existing.get("LOGSEQ_MCP_HTTP_TOKEN") or secrets.token_urlsafe(32),
        "LOGSEQ_MCP_TRANSPORT": "streamable-http",
        "LOGSEQ_MCP_HOST": existing.get("LOGSEQ_MCP_HOST") or "127.0.0.1",
        "LOGSEQ_MCP_PORT": str(port),
        "LOGSEQ_MCP_APP_HOST": existing.get("LOGSEQ_MCP_APP_HOST") or "127.0.0.1",
        "LOGSEQ_MCP_APP_PORT": str(app_port),
        "LOGSEQ_MCP_CONFIG": str(config_path),
        "LOGSEQ_MCP_STATE_DIR": str(state_dir),
    }
    if not env_exists or args.force:
        old_lines = env_path.read_text(encoding="utf-8").splitlines() if env_exists else []
        extra = [line for line in old_lines if env_key(line) and env_key(line) not in values]
        backup = write_file(env_path, env_text(values, extra, today), mode=0o600)
        say(f"✓ secrets: {env_path} (owner-only)" + (f" (the old one: {backup.name})" if backup else ""))
        if existing.get("LOGSEQ_MCP_HTTP_TOKEN"):
            say("  The MCP token is the same as before: agents keep working.")
        changed = True
    else:
        owned = ("LOGSEQ_API_URL", "LOGSEQ_API_TOKEN", "LOGSEQ_MCP_TRANSPORT", "LOGSEQ_MCP_CONFIG")
        updates = {
            name: values[name]
            for name in REQUIRED_ENV
            if (name in owned and existing.get(name) != values[name]) or not existing.get(name)
        }
        if updates:
            update_env(env_path, updates)
            say(f"✓ set {', '.join(updates)} in {env_path}")
            changed = True
    try:
        store = DeviceStore(state_dir)
    except StateError as exc:
        raise SetupError(str(exc)) from None
    say(f"✓ state: {store.path}")

    # 4. The server -----------------------------------------------------------
    step("The server")
    manual = f"mcp-server-logseq --env-file {shlex.quote(str(env_path))}"
    running = False
    failed = False
    foreign = False
    if not service:
        answers = wait_for_app_api(app_port, tries=1)
        # Pair only with the settings it already had: a server started with other ones (one in
        # Docker, say) may read another state dir, and a code written here would never work.
        running = answers and not changed
        foreign = answers and not env_exists
        if foreign:
            created = [env_path] + ([] if config_existed else [config_path])
            say(
                f"A server already answers on 127.0.0.1:{app_port}, started without the env file "
                "just written (another setup, in Docker say), so no pairing here. If that server "
                "is the one you use, what this run wrote is not needed: "
                + " and ".join(shlex.quote(str(f)) for f in created) + "."
            )
        elif answers and changed:
            say(f"A server answers on 127.0.0.1:{app_port}: restart it with {env_path} "
                f"(the settings changed), then: {pair_cmd}")
        elif answers:
            say(f"✓ a server answers on 127.0.0.1:{app_port}")
        elif args.no_service:
            say(f"Start it yourself: {manual}")
        else:
            say(f"No launchd or systemd here: start it yourself, e.g. at login: {manual}")
    else:
        how = "launchd" if PLATFORM == "darwin" else "a systemd user unit"
        if ours and not changed:
            question = None
            running = wait_for_app_api(app_port, tries=4)
            if running:
                say(f"✓ the server runs ({how}); nothing changed.")
            else:
                question = f"The server ({how}) does not answer. Restart it?"
        elif ours:
            question = f"Restart the server to use the new settings ({env_path})?"
        else:
            question = f"Start the server now and at every login ({how})?"
        if question and ask.confirm(question):
            assert program is not None
            log = launchd_paths()[1] if PLATFORM == "darwin" else None
            offset = log_size(log) if log else 0
            if PLATFORM == "darwin":
                install_launchd(program, env_path)
            else:
                install_systemd(program, env_path)
            say("Waiting for the server…")
            running = wait_for_app_api(app_port)
            if running:
                say(f"✓ the server runs: MCP http://127.0.0.1:{port}/mcp, App API http://127.0.0.1:{app_port}/app/v1")
            else:
                failed = True
                where = f"its log, {log}" if log else f"journalctl --user -u {SYSTEMD_UNIT}"
                say(f"✗ the server did not answer within 20 s; see {where}")
                if log:
                    say(log_since(log, offset))
        elif question:
            say(f"Later: {restart_command() if ours else manual}")

    # 5. A phone --------------------------------------------------------------
    pair_later = args.no_pair  # said in Done; the phone step says it itself otherwise
    if not args.no_pair:
        step("The phone")
        if not url_for_phone:
            say(f"Pair once the phone has an address: run kvali init again, or set [app] public_url and run {pair_cmd}")
        elif foreign:
            say("Pair with the server that runs, from its own setup (kvali pair there).")
        elif not running:
            say(f"Pair once the server runs: {pair_cmd}")
        elif not ask.confirm("Pair a phone now (Kvali app: scan the QR with the camera)?"):
            pair_later = True
        else:
            from .cli import _is_tailnet

            name = ask.text("Device name", "iPhone")
            keyless = tailscale.from_env() is None
            if keyless and _is_tailnet(url_for_phone):
                say("The phone needs the Tailscale app, signed in to the same tailnet.")
            pair_args = argparse.Namespace(
                name=name, platform="ios", ttl=600, url=url_for_phone, no_key=keyless
            )
            try:
                _pair(store, pair_args, app=app.model_copy(update={"public_url": url_for_phone}))
            except (Failed, StateError) as exc:
                raise SetupError(str(exc)) from None

    # Done ----------------------------------------------------------------------
    step("Done" if not failed else "Not done: the server does not run")
    mcp_url = f"http://127.0.0.1:{port}/mcp"
    token_cmd = f"sed -n 's/^LOGSEQ_MCP_HTTP_TOKEN=//p' {shlex.quote(str(env_path))}"
    say("Agents on this computer — Claude Code:")
    say(
        f"  claude mcp add logseq --scope user --transport http {mcp_url} \\\n"
        f"    --header \"Authorization: Bearer $({token_cmd})\""
    )
    say("  (other harnesses: the same URL and bearer token, from the env file)")
    say("New agent: Kvali app → Agents → +, then paste the text it gives into the agent's session.")
    if pair_later:
        say(f"A phone: {pair_cmd}")
    if service:
        say(f"Restart after a config change: {restart_command()}")
        if PLATFORM.startswith("linux"):
            say("To keep it running while you are logged out: loginctl enable-linger")
        say(f"Remove the autostart: {stop_commands()}")
    say("Logseq must stay open with its HTTP API server on: the server works through it.")
    if failed:
        print("kvali init: the server did not start (see above)", file=sys.stderr)
        return 1
    return 0
