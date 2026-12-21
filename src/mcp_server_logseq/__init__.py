"""Logseq MCP server package."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

from . import server
from .config import ConfigError, default_config_path, load_config
from .server import config, mcp


async def _serve_one(server) -> int:
    """Run one uvicorn server; return its exit code.

    uvicorn reports a failed bind (or a failed startup) with `sys.exit(1)` from
    inside `serve()`. A SystemExit escaping a task skips asyncio's bookkeeping
    and cancels the other listener mid-flight, so catch it here instead.
    """
    try:
        await server.serve()
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    return 0


async def _serve_all(servers: list) -> int:
    """Run uvicorn servers side by side in one event loop; when one stops (a
    signal, a failed bind), stop the others gracefully too, so the process
    never limps on with half its listeners. Returns the worst exit code."""
    tasks = [asyncio.create_task(_serve_one(s)) for s in servers]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for s in servers:
            s.should_exit = True
        codes = await asyncio.gather(*tasks)
    return max(codes)


def _rest_server(app_host: str, app_port: int, state_dir: Path):
    """The App API (REST, per-device tokens) as a uvicorn server on its own port."""
    import uvicorn

    from .rest import DeviceStore, StateError, build_app

    try:
        store = DeviceStore(state_dir)
    except StateError as exc:
        raise SystemExit(f"App API: {exc}")
    active = sum(1 for d in store.list() if not d.revoked)
    print(
        f"App API: http://{app_host}:{app_port}/app/v1 "
        f"(state {store.path}, {active} active device(s))",
        file=sys.stderr,
    )
    return uvicorn.Server(uvicorn.Config(build_app(store), host=app_host, port=app_port))


def _run_streamable_http(
    host: str,
    port: int,
    http_token: str | None,
    rest: Optional[tuple[str, int, Path]] = None,
) -> None:
    """Serve over Streamable HTTP, gated by a bearer token; with `rest`
    (host, port, state dir), also serve the App API in the same process."""
    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    from .auth import BearerAuthMiddleware

    if not http_token:
        raise SystemExit(
            "Streamable HTTP transport requires an auth token: pass --http-token "
            "or set LOGSEQ_MCP_HTTP_TOKEN. (Refusing to expose an unauthenticated "
            "endpoint.)"
        )

    mcp.settings.host = host
    mcp.settings.port = port
    # The SDK auto-enables a localhost-only DNS-rebinding guard (it assumes a
    # local server) which 421s remote clients. We sit behind a bearer token (and
    # typically a VPN like Tailscale), so disable it for the HTTP transport.
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )

    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware, token=http_token)

    if rest is None:
        uvicorn.run(app, host=host, port=port)
        return
    # One process, two listeners: both will share one write lock (contract §1).
    servers = [
        uvicorn.Server(uvicorn.Config(app, host=host, port=port)),
        _rest_server(*rest),
    ]
    try:
        code = asyncio.run(_serve_all(servers))
    except KeyboardInterrupt:
        # After a graceful Ctrl+C uvicorn re-raises SIGINT; uvicorn.run
        # swallows the resulting KeyboardInterrupt, and so do we.
        code = 0
    if code:
        raise SystemExit(code)


def _env_file(argv: list[str]) -> Optional[str]:
    """`--env-file`, read before the real parser: its defaults come from the environment."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    known, _ = pre.parse_known_args(argv)
    return known.env_file


def main() -> None:
    """CLI entry point for the Logseq MCP server."""
    env_file = _env_file(sys.argv[1:])
    if env_file is not None:
        path = Path(env_file).expanduser()
        if not path.is_file():
            raise SystemExit(f"--env-file: no file {path}")
        load_dotenv(path, override=False)  # variables already set win
    load_dotenv()

    parser = argparse.ArgumentParser(
        description=(
            "MCP server for the Logseq local HTTP API "
            "(https://docs.logseq.com/#/page/local%20http%20server)"
        )
    )
    parser.add_argument(
        "--env-file",
        help=(
            "read settings and secrets from this env file first (`kvali init` writes "
            "~/.config/logseq-mcp/env); variables already set win"
        ),
    )
    parser.add_argument("--api-key", help="Logseq API token")
    parser.add_argument("--url", help="Logseq API base URL")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.getenv("LOGSEQ_MCP_TRANSPORT", "stdio"),
        help="MCP transport (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("LOGSEQ_MCP_HOST", "127.0.0.1"),
        help="Host for streamable-http transport",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("LOGSEQ_MCP_PORT", "8000")),
        help="Port for streamable-http transport",
    )
    parser.add_argument(
        "--http-token",
        default=os.getenv("LOGSEQ_MCP_HTTP_TOKEN"),
        help="Bearer token required from clients on the streamable-http endpoint",
    )
    parser.add_argument(
        "--app-port",
        type=int,
        default=None,
        help=(
            "Also serve the App API (REST for the Kvali app, docs/app-api-v1.md) "
            "on this port; env LOGSEQ_MCP_APP_PORT; off when unset. Needs "
            "--transport streamable-http (the env var is ignored under stdio)"
        ),
    )
    parser.add_argument(
        "--app-host",
        default=os.getenv("LOGSEQ_MCP_APP_HOST", "127.0.0.1"),
        help=(
            "Host for the App API (default 127.0.0.1: put an HTTPS front before it — "
            "`tailscale serve`, or a reverse proxy or tunnel)"
        ),
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help=(
            "Writable directory for server state (App API devices); default "
            "LOGSEQ_MCP_STATE_DIR, else ~/.local/state/logseq-mcp"
        ),
    )
    args = parser.parse_args()

    rest = None
    if args.app_port is not None and args.transport != "streamable-http":
        parser.error("--app-port needs --transport streamable-http")
    if args.app_port is None and args.transport == "streamable-http":
        env_port = os.getenv("LOGSEQ_MCP_APP_PORT", "").strip()
        if env_port:
            try:
                args.app_port = int(env_port)
            except ValueError:
                parser.error(f"LOGSEQ_MCP_APP_PORT must be a port number, got {env_port!r}")
    if args.app_port is not None:
        if not 0 < args.app_port < 65536:
            parser.error(f"--app-port must be 1–65535, got {args.app_port}")
        if args.app_port == args.port:
            parser.error("--app-port must differ from --port")
        from .rest import default_state_dir

        state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()
        rest = (args.app_host, args.app_port, state_dir)

    token = args.api_key or os.getenv("LOGSEQ_API_TOKEN")
    if not token:
        parser.error(
            "Logseq API token required: pass --api-key or set LOGSEQ_API_TOKEN"
        )

    config["token"] = token
    config["url"] = args.url or os.getenv("LOGSEQ_API_URL") or "http://localhost:12315"

    cfg_path = Path(os.getenv("LOGSEQ_MCP_CONFIG") or default_config_path()).expanduser()
    try:
        server.app_config = load_config(cfg_path)
    except ConfigError as exc:
        parser.error(str(exc))
    server.register_dynamic_tools()
    server.apply_instructions()

    if args.transport == "streamable-http":
        _run_streamable_http(args.host, args.port, args.http_token, rest)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
