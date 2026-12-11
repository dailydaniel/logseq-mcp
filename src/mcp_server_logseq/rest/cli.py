"""`kvali` — manage the App API's devices on the server.

    kvali devices                    list devices
    kvali devices add NAME           add a device; prints its token once
    kvali devices revoke ID          revoke a device's token

Run it where the server runs, with the same `LOGSEQ_MCP_STATE_DIR` (in Docker:
`docker exec <container> uv run --no-dev kvali devices`). There is no revoke
endpoint on purpose: a stolen phone must not be able to revoke the other devices.

`add` is for development and manual setups; phones normally get their token by
pairing (`kvali pair`, a later step). It prints the token alone on stdout and
everything else on stderr, so `kvali devices add NAME > token.txt` captures
just the token.

The state file must already exist (the server creates it when started with the
App API on): a fresh file at a wrong path would hand out tokens the running
server never sees. Every command names the file it used, on stderr.
"""

from __future__ import annotations

import argparse
import datetime
import sys
from typing import Optional, Sequence

from dotenv import load_dotenv

from .devices import Device, DeviceStore, StateError, default_state_dir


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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kvali", description="Manage App API devices (logseq-mcp)."
    )
    parser.add_argument(
        "--state-dir",
        help="server state directory (default: LOGSEQ_MCP_STATE_DIR, else ~/.local/state/logseq-mcp)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    devices = commands.add_parser("devices", help="list, add or revoke devices")
    actions = devices.add_subparsers(dest="action")
    actions.add_parser("list", help="list devices (the default)")
    add = actions.add_parser("add", help="add a device and print its token once")
    add.add_argument("name", help='a name you will recognise, e.g. "iPhone"')
    add.add_argument("--platform", default="ios", help="default: ios")
    revoke = actions.add_parser("revoke", help="revoke a device's token")
    revoke.add_argument("id", help="device id from `kvali devices`")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    load_dotenv()
    args = _parser().parse_args(argv)
    try:
        store = DeviceStore(args.state_dir or default_state_dir(), create=False)
    except StateError as exc:
        print(f"kvali: {exc}", file=sys.stderr)
        return 1
    print(f"state: {store.path}", file=sys.stderr)

    action = args.action or "list"
    try:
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
        # revoke
        device = store.revoke(args.id)
        if device is None:
            print(f"kvali: no device {args.id!r} (see `kvali devices`)", file=sys.stderr)
            return 1
        print(
            f"Revoked {device.id} {device.name!r} at {_local(device.revoked_at)}: its token "
            "no longer works.\nThe phone stays a node of your tailnet until you remove it "
            "(admin console → Machines); once pairing lands, revoke will do that too.",
        )
        return 0
    except StateError as exc:
        print(f"kvali: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
