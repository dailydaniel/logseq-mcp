"""`kvali` — set up the server, pair and manage the App API's devices.

    kvali init                       set up the server on this computer (wizard.py)
    kvali pair --name NAME [--platform P] [--ttl S] [--url URL] [--no-key]
                                     print a one-time pairing link and its QR
    kvali devices                    list devices
    kvali devices add NAME           add a device; prints its token once
    kvali devices revoke ID          revoke a device's token (and its tailnet node)
    kvali audit [-n N]               the last N writes from the app (default 50)
    kvali trash [-n N]               blocks deleted from the app, newest first
    kvali trash show ID              one of them as Logseq text, to paste back

Run it where the server runs, with the same `LOGSEQ_MCP_STATE_DIR` (in Docker:
`docker exec <container> uv run --no-dev kvali devices`). `kvali` reads the env
file `kvali init` writes (`~/.config/logseq-mcp/env`, or `--env-file`) when it
exists; variables already set win. There is no revoke
endpoint on purpose: a stolen phone must not be able to revoke the other devices.

`pair` prints `kvali://pair?v=1&url=…&code=…&key=…` and a QR of it on stdout:
a one-time code the app exchanges for a token (`POST /app/v1/pair`) and, when a
Tailscale OAuth client is set (`KVALI_TS_CLIENT_ID` and
`KVALI_TS_CLIENT_SECRET`), a one-time Tailscale auth key for the phone's node
with the tag from `[app] tailscale_tag`. Without the client the link has no
key and the phone reaches the URL by itself (an HTTPS address with a publicly
trusted certificate); a `*.ts.net` URL then needs `--no-key` (the Tailscale app
on the phone), since there the missing client is more likely a mistake. The URL is `--url` or `[app] public_url` from the config
(`LOGSEQ_MCP_CONFIG`). `revoke` also removes the phone's node when it can: an
OAuth client is set, the phone sent its tailnet address when it paired, and no
other active device was paired from that address.

`add` is for development and manual setups; phones normally get their token by
pairing. It prints the token alone on stdout and everything else on stderr, so
`kvali devices add NAME > token.txt` captures just the token.

The state file must already exist (the server creates it when started with the
App API on): a fresh file at a wrong path would hand out tokens the running
server never sees. Every command names the file it used, on stderr.
"""

from __future__ import annotations

import argparse
import datetime
import os
import sys
from pathlib import Path
from typing import Optional, Sequence
from urllib.parse import quote, urlsplit

import dotenv
import segno
from dotenv import load_dotenv

from ..config import AppCfg, ConfigError, default_config_path, load_config
from . import tailscale, wizard
from .devices import (
    PAIR_TTL_MAX,
    PAIR_TTL_MIN,
    Device,
    DeviceStore,
    StateError,
    WriteRecord,
    check_device,
    default_state_dir,
)
from .tailscale import TailscaleError

PAIR_SCHEME = "kvali://pair"
PAIR_VERSION = 1
MANUAL_NODE_HINT = (
    "The phone stays a node of your tailnet until you remove it (admin console → Machines)."
)


class Failed(Exception):
    """A command failed; the message is for the owner."""


def _local(stamp: Optional[str]) -> str:
    if not stamp:
        return "-"
    moment = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc
    )
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _print_table(devices: list[Device]) -> None:
    if not devices:
        print("no devices")
        return
    header = ("ID", "NAME", "PLATFORM", "ROLE", "CREATED", "LAST SEEN", "STATUS")
    rows = [
        (
            d.id, d.name, d.platform, d.role, _local(d.created_at), _local(d.last_seen_at),
            f"revoked {_local(d.revoked_at)}" if d.revoked else "active",
        )
        for d in devices
    ]
    widths = [max(len(str(r[i])) for r in (header, *rows)) for i in range(len(header))]
    for row in (header, *rows):
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())


def _print_writes(writes: list[WriteRecord]) -> None:
    if not writes:
        print("no writes")
        return
    header = ("TIME", "DEVICE", "CALL", "BLOCK", "STATUS")
    rows = [(_local(w.at), w.device_id, w.endpoint, w.block_uuid or "-", w.status) for w in writes]
    widths = [max(len(str(r[i])) for r in (header, *rows)) for i in range(len(header))]
    for row in (header, *rows):
        print("  ".join(str(c).ljust(w) for c, w in zip(row, widths)).rstrip())


def _outline(node: dict, depth: int = 0) -> list[str]:
    """A deleted block as Logseq writes it: `- text`, continuation lines under it, an
    `id::` so references to it work again once it is pasted back."""
    content = node.get("content") or ""
    lines = content.split("\n")
    if node.get("uuid") and not any(ln.strip().lower().startswith("id::") for ln in lines):
        lines.append(f"id:: {node['uuid']}")
    pad = "\t" * depth
    out = [f"{pad}- {lines[0]}"] + [f"{pad}  {ln}" for ln in lines[1:]]
    for child in node.get("children") or []:
        out.extend(_outline(child, depth + 1))
    return out


def _count(node: dict) -> int:
    return sum(1 + _count(c) for c in node.get("children") or [])


def _trash(store: DeviceStore, args: argparse.Namespace) -> int:
    if args.trash_action == "show":
        records = store.deleted(record_id=args.id)
        if not records:
            raise Failed(f"no deleted block {args.id} (see `kvali trash`)")
        r = records[0]
        parent = r.snapshot.get("parent")
        print(
            f"Deleted {_local(r.at)} from {r.page!r}" + (f", under block {parent}" if parent else "")
            + ". Paste the lines below into that page in Logseq:", file=sys.stderr,
        )
        print("\n".join(_outline(r.snapshot["tree"])))
        return 0
    records = store.deleted(limit=args.limit)
    if not records:
        print("no deleted blocks")
        return 0
    header = ("ID", "DELETED", "PAGE", "NESTED", "TEXT")
    rows = [
        (str(r.id), _local(r.at), r.page, str(_count(r.snapshot["tree"])),
         (r.snapshot["tree"].get("content") or "").split("\n")[0][:60])
        for r in records
    ]
    widths = [max(len(row[i]) for row in (header, *rows)) for i in range(len(header))]
    for row in (header, *rows):
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())
    return 0


def _app_config() -> AppCfg:
    path = Path(os.getenv("LOGSEQ_MCP_CONFIG") or default_config_path()).expanduser()
    try:
        return load_config(path).app
    except ConfigError as exc:
        raise Failed(str(exc)) from exc


def public_url(value: str) -> str:
    """The server's public address as `https://host[:port]`: a bare host gets
    `https://`, a trailing slash goes; a path, query or other scheme is an error."""
    raw = value.strip()
    if not raw:
        raise Failed(
            "no public URL: pass --url with the server's HTTPS address (e.g. "
            "https://<server>.<tailnet>.ts.net or https://kvali.example.com) or set "
            "[app] public_url in the config (LOGSEQ_MCP_CONFIG)"
        )
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    try:
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        raise Failed(f"public URL {value!r} has a bad port") from None
    if parts.scheme.lower() != "https":
        raise Failed(
            f"public URL {value!r} must be https:// (the app talks to the server "
            "over HTTPS only)"
        )
    if not parts.hostname or "@" in parts.netloc:
        raise Failed(f"public URL {value!r} has no host")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise Failed(
            f"public URL {value!r} must be the server's address alone, e.g. "
            "https://kvali.example.com (the app adds /app/v1)"
        )
    return f"https://{parts.netloc.lower()}"


def pair_link(url: str, code: str, key: Optional[str]) -> str:
    link = f"{PAIR_SCHEME}?v={PAIR_VERSION}&url={quote(url, safe='')}&code={quote(code, safe='')}"
    if key is not None:
        link += f"&key={quote(key, safe='')}"
    return link


def _is_tailnet(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "ts.net" or host.endswith(".ts.net")


def _keyless_note(url: str) -> str:
    """Why a link has no key though `--no-key` wasn't given, and what the phone needs."""
    return (
        f"No Tailscale OAuth client ({tailscale.ENV_CLIENT_ID}, {tailscale.ENV_CLIENT_SECRET}): "
        f"the link has no Tailscale key, so the phone reaches {url} by itself (HTTPS with a "
        "publicly trusted certificate)."
    )


def _pair(store: DeviceStore, args: argparse.Namespace, app: Optional[AppCfg] = None) -> int:
    try:
        name, platform = check_device(args.name, args.platform)
    except StateError as exc:
        raise Failed(str(exc)) from exc
    if not PAIR_TTL_MIN <= args.ttl <= PAIR_TTL_MAX:
        raise Failed(f"--ttl must be {PAIR_TTL_MIN}–{PAIR_TTL_MAX} seconds")
    app = app or _app_config()
    url = public_url(args.url if args.url is not None else app.public_url)

    client = None if args.no_key else tailscale.from_env()
    if client is None and not args.no_key:
        if tailscale.env_half_set():
            raise Failed(
                f"only one of {tailscale.ENV_CLIENT_ID} and {tailscale.ENV_CLIENT_SECRET} "
                "is set: set both to put a one-time Tailscale key in the link, or neither "
                "(the phone then reaches the server by itself)"
            )
        if _is_tailnet(url):
            # A tailnet address without the client is most likely a shell without the
            # variables: refuse, as before, rather than hand out a link the phone can't use.
            raise Failed(
                f"no Tailscale OAuth client: set {tailscale.ENV_CLIENT_ID} and "
                f"{tailscale.ENV_CLIENT_SECRET} (scope auth_keys, allowed {app.tailscale_tag}) "
                "to put a one-time auth key in the QR, or pass --no-key if the phone "
                "is already in your tailnet (the Tailscale app)"
            )
    if client is None:
        pairing, code = store.add_pairing(name, platform, ttl=args.ttl)
        key = None
        if not args.no_key:
            print(_keyless_note(url), file=sys.stderr)
    else:
        with client:
            try:
                key, key_id = client.create_auth_key(app.tailscale_tag, args.ttl)
            except TailscaleError as exc:
                raise Failed(str(exc)) from exc
            try:
                pairing, code = store.add_pairing(name, platform, ttl=args.ttl, ts_key_id=key_id)
            except StateError:
                # The key was never shown; don't leave it valid. Best-effort.
                client.delete_auth_key(key_id)
                raise
    link = pair_link(url, code, key)
    joins = " and joins your tailnet" if key is not None else ""
    print(
        f"Pairing {pairing.name!r} ({pairing.platform}) with {url}, valid until "
        f"{_local(pairing.expires_at)} local time.\n"
        f"The link and QR below are a secret, valid once until then: whoever scans "
        f"them first gets an owner token{joins}.",
        file=sys.stderr,
    )
    print(link)
    segno.make(link, error="m").terminal(out=sys.stdout, compact=True)
    return 0


def _revoke(store: DeviceStore, device_id: str) -> int:
    """Revoke the token first; then, if possible, remove the phone's node.
    A Tailscale failure leaves the token revoked and says so."""
    device = store.revoke(device_id)
    if device is None:
        raise Failed(f"no device {device_id!r} (see `kvali devices`)")
    print(
        f"Revoked {device.id} {device.name!r} at {_local(device.revoked_at)}: its token "
        "no longer works."
    )
    pairing = store.pairing_for_device(device.id)
    ip = pairing.tailnet_ip if pairing else None
    if ip is None and (pairing is None or pairing.ts_key_id is None):
        return 0  # no key from `kvali pair`: the app made no tailnet node of its own
    others = [d for d in store.active_devices_with_ip(ip) if d.id != device.id] if ip else []
    if others:
        names = ", ".join(f"{d.id} {d.name!r}" for d in others)
        print(
            f"Its tailnet node ({ip}) was left alone: active device {names} was paired "
            "from the same address. Revoke that one too to remove the node."
        )
        return 0
    client = tailscale.from_env() if ip else None
    if client is None:
        why = (
            "(its tailnet address is unknown: the app did not send it)"
            if not ip
            else f"(set {tailscale.ENV_CLIENT_ID} and {tailscale.ENV_CLIENT_SECRET} to have "
            "revoke remove it)"
        )
        print(f"{MANUAL_NODE_HINT} {why}")
        return 0
    with client:
        try:
            tag = _app_config().tailscale_tag
            name = client.remove_node(ip, tag)
        except (Failed, TailscaleError) as exc:
            print(
                f"kvali: the token is revoked, but its tailnet node was not removed: {exc}\n"
                f"{MANUAL_NODE_HINT}",
                file=sys.stderr,
            )
            return 1
    if name is None:
        print(
            f"No node with {ip} and {tag} in the tailnet (already removed?); "
            "nothing else was touched."
        )
    else:
        print(f"Removed its tailnet node {name} ({ip}, {tag}).")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kvali", description="Set up the server, pair and manage App API devices (logseq-mcp)."
    )
    parser.add_argument(
        "--state-dir",
        help="server state directory (default: LOGSEQ_MCP_STATE_DIR, else ~/.local/state/logseq-mcp)",
    )
    parser.add_argument(
        "--env-file",
        help=f"env file to read first (default: {default_env_file()}, when it exists)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    wizard.add_parser(commands)

    pair = commands.add_parser("pair", help="print a one-time pairing link and QR for a phone")
    pair.add_argument("--name", required=True, help='the device name, e.g. "iPhone"')
    pair.add_argument("--platform", default="ios", help="default: ios")
    pair.add_argument(
        "--ttl", type=int, default=600,
        help=f"seconds the link stays valid, {PAIR_TTL_MIN}–{PAIR_TTL_MAX} (default 600)",
    )
    pair.add_argument(
        "--url", help="the server's public URL (default: [app] public_url in the config)"
    )
    pair.add_argument(
        "--no-key", action="store_true",
        help=(
            "no Tailscale auth key in the link even with an OAuth client set: the phone "
            "reaches the server by itself (the Tailscale app, or a public HTTPS address)"
        ),
    )

    devices = commands.add_parser("devices", help="list, add or revoke devices")
    actions = devices.add_subparsers(dest="action")
    actions.add_parser("list", help="list devices (the default)")
    add = actions.add_parser("add", help="add a device and print its token once")
    add.add_argument("name", help='a name you will recognise, e.g. "iPhone"')
    add.add_argument("--platform", default="ios", help="default: ios")
    revoke = actions.add_parser("revoke", help="revoke a device's token")
    revoke.add_argument("id", help="device id from `kvali devices`")

    audit = commands.add_parser("audit", help="the latest writes from the app (no content)")
    audit.add_argument("-n", "--limit", type=int, default=50, help="how many, newest first (default 50)")

    trash = commands.add_parser("trash", help="blocks deleted from the app, to put back by hand")
    trash.add_argument("-n", "--limit", type=int, default=20, help="how many, newest first (default 20)")
    trash_actions = trash.add_subparsers(dest="trash_action")
    show = trash_actions.add_parser("show", help="one deleted block as Logseq text")
    show.add_argument("id", type=int, help="its ID from `kvali trash`")
    return parser


def default_env_file() -> Path:
    """Where `kvali init` writes the server's env file."""
    return default_config_path().with_name("env")


def _load_env_file(explicit: Optional[str]) -> Optional[str]:
    """Read the env file into the environment, variables already set winning.
    An explicit file must exist; the default one is read only when it does."""
    path = Path(explicit).expanduser() if explicit else default_env_file()
    if not path.is_file():
        return f"no env file {path}" if explicit else None
    dotenv.load_dotenv(path, override=False)
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "init":  # its own sources only: flags, the environment, the env file
        if args.env_file:       # next to its config
            print("kvali: init reads and writes the env file next to its config (--config)",
                  file=sys.stderr)
            return 1
        return wizard.run_init(args)
    problem = _load_env_file(args.env_file)
    if problem:
        print(f"kvali: {problem}", file=sys.stderr)
        return 1
    load_dotenv()
    try:
        store = DeviceStore(args.state_dir or default_state_dir(), create=False)
    except StateError as exc:
        print(f"kvali: {exc}", file=sys.stderr)
        return 1
    print(f"state: {store.path}", file=sys.stderr)

    action = args.command if args.command in ("audit", "pair", "trash") else (args.action or "list")
    try:
        if action == "pair":
            return _pair(store, args)
        if action == "trash":
            return _trash(store, args)
        if action == "audit":
            _print_writes(store.recent_writes(args.limit))
            return 0
        if action == "list":
            _print_table(store.list())
            return 0
        if action == "add":
            device, token = store.add(args.name, platform=args.platform)
            print(
                f"Added device {device.id} {device.name!r} ({device.role}, {device.platform}).\n"
                "Its token follows on stdout. It is shown only now and cannot be "
                "recovered; if lost, revoke the device and add a new one.",
                file=sys.stderr,
            )
            print(token)
            return 0
        return _revoke(store, args.id)
    except (StateError, Failed) as exc:
        print(f"kvali: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
