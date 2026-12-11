"""The real process: MCP and the App API side by side, each with its own token.

Starts `mcp-server-logseq` as a subprocess (no Logseq needed: neither /mcp's
401 nor /app/v1/meta touches the backend), then stops it with SIGTERM.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest

from mcp_server_logseq.rest import DeviceStore

# Run main() with .env loading switched off, so a developer's .env never leaks
# into the test process.
LAUNCH = (
    "import sys, mcp_server_logseq as m; "
    "m.load_dotenv = lambda *a, **k: None; "
    "sys.argv = ['mcp-server-logseq'] + sys.argv[1:]; m.main()"
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def clean_env(tmp_path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOGSEQ_")}
    env.update(
        LOGSEQ_API_TOKEN="logseq-token-unused",
        LOGSEQ_API_URL="http://127.0.0.1:9",
        LOGSEQ_MCP_CONFIG=str(tmp_path / "no-config.toml"),
        LOGSEQ_MCP_HTTP_TOKEN="agent-secret",
        TZ="Europe/Berlin",
    )
    return env


def launch(tmp_path, *args: str, env: dict | None = None) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", LAUNCH, *args],
        env={**clean_env(tmp_path), **(env or {})},
        stdin=subprocess.DEVNULL,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def wait_up(url: str, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited early:\n{proc.stdout.read()}")
        try:
            httpx.get(url, timeout=1.0)
            return
        except httpx.TransportError:
            time.sleep(0.1)
    pytest.fail(f"{url} did not come up")


def test_mcp_and_the_app_api_run_side_by_side_with_separate_tokens(tmp_path) -> None:
    state = tmp_path / "state"
    _, device_token = DeviceStore(state).add("iPhone")
    mcp_port, app_port = free_port(), free_port()
    proc = launch(
        tmp_path,
        "--transport", "streamable-http", "--port", str(mcp_port),
        "--app-port", str(app_port), "--state-dir", str(state),
    )
    try:
        meta = f"http://127.0.0.1:{app_port}/app/v1/meta"
        mcp = f"http://127.0.0.1:{mcp_port}/mcp"
        wait_up(meta, proc)
        wait_up(mcp, proc)

        ok = httpx.get(meta, headers={"Authorization": f"Bearer {device_token}"})
        assert ok.status_code == 200
        assert ok.json()["timezone"] == "Europe/Berlin"
        # Each listener accepts only its own kind of token.
        assert httpx.get(meta, headers={"Authorization": "Bearer agent-secret"}).status_code == 401
        assert httpx.post(mcp, headers={"Authorization": f"Bearer {device_token}"}).status_code == 401
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail("server did not stop on SIGTERM")
    output = proc.stdout.read()
    assert "App API: http://127.0.0.1:" in output and "1 active device(s)" in output
    assert device_token not in output


def test_without_app_port_there_is_no_second_listener(tmp_path) -> None:
    """Nothing changes for existing deployments: no flag, no REST."""
    mcp_port = free_port()
    proc = launch(tmp_path, "--transport", "streamable-http", "--port", str(mcp_port))
    try:
        wait_up(f"http://127.0.0.1:{mcp_port}/mcp", proc)
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
    assert "App API" not in proc.stdout.read()
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(
    "args, message",
    [
        (["--app-port", "8001"], "needs --transport streamable-http"),
        (["--transport", "streamable-http", "--port", "8001", "--app-port", "8001"], "must differ"),
    ],
)
def test_bad_app_port_combinations_are_refused(tmp_path, args, message) -> None:
    proc = launch(tmp_path, *args)
    out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 2
    assert message in out


def test_sigint_stops_both_listeners_without_a_traceback(tmp_path) -> None:
    mcp_port, app_port = free_port(), free_port()
    proc = launch(
        tmp_path,
        "--transport", "streamable-http", "--port", str(mcp_port),
        "--app-port", str(app_port), "--state-dir", str(tmp_path / "state"),
    )
    wait_up(f"http://127.0.0.1:{app_port}/app/v1/meta", proc)
    wait_up(f"http://127.0.0.1:{mcp_port}/mcp", proc)
    proc.send_signal(signal.SIGINT)
    out, _ = proc.communicate(timeout=15)
    assert proc.returncode == 0
    assert "Traceback" not in out
    assert out.count("Application shutdown complete") == 2


@pytest.mark.parametrize("busy", ["mcp", "app"])
def test_a_port_in_use_stops_the_process_cleanly(tmp_path, busy) -> None:
    """One listener failing to bind takes the other down, exit 1, no traceback."""
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        taken = blocker.getsockname()[1]
        mcp_port = taken if busy == "mcp" else free_port()
        app_port = taken if busy == "app" else free_port()
        proc = launch(
            tmp_path,
            "--transport", "streamable-http", "--port", str(mcp_port),
            "--app-port", str(app_port), "--state-dir", str(tmp_path / "state"),
        )
        try:
            out, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail("server kept running with one listener down")
    assert proc.returncode == 1
    assert "address already in use" in out.lower()
    assert "Traceback" not in out


def test_a_bad_app_port_in_the_environment_is_a_clear_error(tmp_path) -> None:
    proc = launch(
        tmp_path, "--transport", "streamable-http", env={"LOGSEQ_MCP_APP_PORT": "eighty"}
    )
    out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 2
    assert "LOGSEQ_MCP_APP_PORT must be a port number" in out
