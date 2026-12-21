"""Device tokens and roles for the App API, pairing codes, and the technical
audit of its writes, kept in a SQLite state file.

One token per device. The file stores only the token's SHA-256, never the token
itself, plus id, name, platform, role, created, last seen and revoked. A token
is shown once, when the device is added (or paired), and cannot be recovered
afterwards. Pairing codes are stored the same way: only their SHA-256.

The state file lives in its own writable directory (`LOGSEQ_MCP_STATE_DIR`),
apart from the read-only config: the server and the `kvali` CLI both open it.
Each operation opens a short-lived connection, so the two never hold it for
long; a plain rollback journal (not WAL) keeps it safe on bind-mounted volumes.
"""

from __future__ import annotations

import contextlib
import datetime
import functools
import hashlib
import json
import os
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional, TypeVar

STATE_FILE = "state.sqlite3"
TOKEN_PREFIX = "kvali_"
ROLES = ("owner",)
NAME_MAX = 64
PLATFORM_MAX = 32
# A device's last-seen time is written at most this often, not on every call.
LAST_SEEN_EVERY = datetime.timedelta(seconds=60)
# Longer bearer values are rejected before hashing.
_TOKEN_MAX = 256
# How long a call waits for another writer (the CLI, another request) to
# finish. The last-seen write gives up sooner: it is not worth delaying a call.
BUSY_TIMEOUT = 5.0
LAST_SEEN_TIMEOUT = 1.0

# Migration N (1-based) brings the schema from version N-1 to N; each is a
# tuple of single statements. The current version is kept in
# `PRAGMA user_version`. Later steps append, never edit. A version bump makes
# older servers refuse the file, so it is only for changes they cannot live with.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE devices (
            id           TEXT PRIMARY KEY,
            name         TEXT NOT NULL,
            platform     TEXT NOT NULL,
            role         TEXT NOT NULL CHECK (role IN ('owner')),
            token_sha256 TEXT NOT NULL UNIQUE,
            created_at   TEXT NOT NULL,
            last_seen_at TEXT,
            revoked_at   TEXT
        )
        """,
    ),
)
# New tables an older server simply never touches: created on every open, with
# no version bump, so rolling the server back keeps working on the same file.
_ADDITIVE: tuple[str, ...] = (
    # The technical audit of App API writes (contract §3): who, when, which
    # call, which block, how it ended. Never the content.
    """
    CREATE TABLE IF NOT EXISTS writes (
        id         INTEGER PRIMARY KEY,
        at         TEXT NOT NULL,
        device_id  TEXT NOT NULL,
        endpoint   TEXT NOT NULL,
        block_uuid TEXT,
        status     INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS writes_at ON writes (at)",
    # One-time pairing codes (`kvali pair`): the code's hash, the device it is
    # for, its expiry, and once used, the device it made and the phone's
    # tailnet address (so revoke can remove that node). Never the code itself.
    """
    CREATE TABLE IF NOT EXISTS pairings (
        id         TEXT PRIMARY KEY,
        code_hash  TEXT NOT NULL UNIQUE,
        name       TEXT NOT NULL,
        platform   TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        used_at    TEXT,
        device_id  TEXT,
        ts_key_id  TEXT,
        tailnet_ip TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS pairings_device ON pairings (device_id)",
    # Blocks deleted from the app (0.30), with everything that was nested in them, so a
    # wrong tap can be undone by hand: `kvali trash` lists them and prints one back as
    # Logseq text. The owner's own content, like the graph itself: the state file is 0600.
    """
    CREATE TABLE IF NOT EXISTS deleted (
        id         INTEGER PRIMARY KEY,
        at         TEXT NOT NULL,
        device_id  TEXT NOT NULL,
        block_uuid TEXT NOT NULL,
        page       TEXT NOT NULL,
        snapshot   TEXT NOT NULL
    )
    """,
)
SCHEMA_VERSION = len(_MIGRATIONS)


@dataclass(frozen=True)
class WriteRecord:
    at: str
    device_id: str
    endpoint: str
    block_uuid: Optional[str]
    status: int


@dataclass(frozen=True)
class DeletedRecord:
    id: int
    at: str
    device_id: str
    block_uuid: str
    page: str
    snapshot: dict  # {uuid, page, parent, tree: {uuid, content, children: [...]}}


@dataclass(frozen=True)
class Pairing:
    id: str
    name: str
    platform: str
    created_at: str
    expires_at: str
    used_at: Optional[str]
    device_id: Optional[str]
    ts_key_id: Optional[str]
    tailnet_ip: Optional[str]


_PAIRING_COLUMNS = (
    "id, name, platform, created_at, expires_at, used_at, device_id, ts_key_id, tailnet_ip"
)
# A pairing code is valid for this long at most (and at least this short).
PAIR_TTL_MIN = 60
PAIR_TTL_MAX = 3600
# Longer codes are rejected before hashing.
_CODE_MAX = 128


class StateError(Exception):
    """The state directory or file cannot be used, or an argument is invalid."""


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    platform: str
    role: str
    created_at: str
    last_seen_at: Optional[str]
    revoked_at: Optional[str]

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def public(self) -> dict:
        """The device as the API shows it: no token, no hash."""
        return {
            "id": self.id,
            "name": self.name,
            "platform": self.platform,
            "role": self.role,
            "created": self.created_at,
            "last_seen": self.last_seen_at,
        }


def default_state_dir() -> Path:
    """`LOGSEQ_MCP_STATE_DIR`, else `$XDG_STATE_HOME/logseq-mcp`, else `~/.local/state/logseq-mcp`."""
    explicit = os.getenv("LOGSEQ_MCP_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    base = os.getenv("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base).expanduser() / "logseq-mcp"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _stamp(moment: datetime.datetime) -> str:
    # Fixed width, UTC, second precision: these strings sort as times do.
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_COLUMNS = "id, name, platform, role, created_at, last_seen_at, revoked_at"


def _device(row: tuple) -> Device:
    return Device(*row)


def check_platform(platform: str) -> str:
    """A platform as stored (lower case); StateError if it is not allowed."""
    platform = platform.strip().lower()
    if not platform or len(platform) > PLATFORM_MAX:
        raise StateError(f"platform must be 1–{PLATFORM_MAX} characters")
    return platform


def check_device(name: str, platform: str, role: str = "owner") -> tuple[str, str]:
    """A device's name and platform as stored (spaces folded, platform lower
    case); StateError if either, or the role, is not allowed."""
    name = " ".join(name.split())
    if not name or len(name) > NAME_MAX:
        raise StateError(f"device name must be 1–{NAME_MAX} characters")
    platform = check_platform(platform)
    if role not in ROLES:
        raise StateError(f"unknown role {role!r}; roles: {', '.join(ROLES)}")
    return name, platform


class _Lost(Exception):
    """Another exchange used the pairing code first."""


class TailnetIpTaken(Exception):
    """A valid pairing code came with a tailnet address that an active device
    already holds. Nothing was written; the code is still unused."""


_T = TypeVar("_T")


def _state_errors(method: Callable[..., _T]) -> Callable[..., _T]:
    """Turn SQLite failures (locked, read-only, corrupt) into StateError."""

    @functools.wraps(method)
    def wrapper(self: "DeviceStore", *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except sqlite3.Error as exc:
            raise StateError(f"{self.path}: {exc}") from exc

    return wrapper


class DeviceStore:
    """Devices and their token hashes in `<state_dir>/state.sqlite3`."""

    def __init__(
        self,
        state_dir: Path | str,
        clock: Callable[[], datetime.datetime] = _utc_now,
        create: bool = True,
    ) -> None:
        """Open the state file, creating it (and the directory) when `create`.

        `create=False` is for the CLI: if the server was started with another
        state dir, a fresh empty file here would hand out tokens that never work.
        """
        self.state_dir = Path(state_dir).expanduser()
        self.path = self.state_dir / STATE_FILE
        self._clock = clock
        if not create and not self.path.is_file():
            raise StateError(
                f"no state file at {self.path}. Start the server with the App API on "
                "(--app-port) once, or point at its state dir (--state-dir or "
                "LOGSEQ_MCP_STATE_DIR)"
            )
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                # Create it owner-only before SQLite touches it.
                fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
                os.close(fd)
        except OSError as exc:
            raise StateError(f"cannot use state directory {self.state_dir}: {exc}") from exc
        # An existing (e.g. bind-mounted) directory or file keeps whatever mode
        # it had; tighten it, best-effort (some mounts refuse chmod).
        with contextlib.suppress(OSError):
            os.chmod(self.state_dir, 0o700)
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        self._migrate()

    # -- plumbing ---------------------------------------------------------

    @contextlib.contextmanager
    def _connect(self, timeout: float = BUSY_TIMEOUT) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _write(self, timeout: float = BUSY_TIMEOUT) -> Iterator[sqlite3.Connection]:
        """One write transaction, taken up front so two writers queue, not fail."""
        with self._connect(timeout) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                # Never let a failed rollback hide the error that caused it.
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _migrate(self) -> None:
        try:
            with self._write() as conn:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version > SCHEMA_VERSION:
                    raise StateError(
                        f"{self.path} has schema version {version}, newer than this "
                        f"server's {SCHEMA_VERSION}: upgrade the server, or restore "
                        "the state file from before the newer version ran"
                    )
                for migration in _MIGRATIONS[version:]:
                    for statement in migration:
                        conn.execute(statement)
                if version < SCHEMA_VERSION:
                    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                for statement in _ADDITIVE:
                    conn.execute(statement)
        except sqlite3.Error as exc:
            raise StateError(f"cannot use {self.path}: {exc}") from exc

    # -- devices ----------------------------------------------------------

    @_state_errors
    def add(self, name: str, platform: str = "ios", role: str = "owner") -> tuple[Device, str]:
        """Add a device; return it and its token. The token is not stored and is
        never shown again."""
        name, platform = check_device(name, platform, role)
        with self._write() as conn:
            return self._insert_device(conn, name, platform, role)

    def _insert_device(
        self, conn: sqlite3.Connection, name: str, platform: str, role: str
    ) -> tuple[Device, str]:
        """Insert a checked device inside the caller's transaction."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)  # 256 random bits
        created = _stamp(self._clock())
        for _ in range(5):
            device_id = secrets.token_hex(4)
            try:
                # A constraint failure undoes this statement only, not the
                # transaction around it.
                conn.execute(
                    "INSERT INTO devices (id, name, platform, role, token_sha256, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (device_id, name, platform, role, hash_token(token), created),
                )
            except sqlite3.IntegrityError:
                continue  # an id collision; try another
            return Device(device_id, name, platform, role, created, None, None), token
        raise StateError("could not allocate a device id")  # pragma: no cover

    @_state_errors
    def authenticate(self, token: Optional[str]) -> Optional[Device]:
        """The active device holding this token, or None. Updates last seen."""
        if not token or len(token) > _TOKEN_MAX:
            return None
        digest = hash_token(token)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM devices WHERE token_sha256 = ? AND revoked_at IS NULL",
                (digest,),
            ).fetchone()
        if row is None:
            return None
        device = _device(row)
        now = self._clock()
        if device.last_seen_at is None or device.last_seen_at < _stamp(now - LAST_SEEN_EVERY):
            seen = _stamp(now)
            # Best-effort: a busy state file must not turn a valid token into a 401.
            with contextlib.suppress(sqlite3.OperationalError):
                with self._write(LAST_SEEN_TIMEOUT) as conn:
                    conn.execute(
                        "UPDATE devices SET last_seen_at = ? WHERE id = ? AND revoked_at IS NULL",
                        (seen, device.id),
                    )
                device = Device(**{**device.__dict__, "last_seen_at": seen})
        return device

    @_state_errors
    def get(self, device_id: str) -> Optional[Device]:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM devices WHERE id = ?", (device_id,)
            ).fetchone()
        return _device(row) if row else None

    @_state_errors
    def list(self) -> list[Device]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM devices ORDER BY created_at, rowid"
            ).fetchall()
        return [_device(r) for r in rows]

    @_state_errors
    def revoke(self, device_id: str) -> Optional[Device]:
        """Revoke a device's token. None if there is no such device; revoking
        twice keeps the first revocation time."""
        with self._write() as conn:
            conn.execute(
                "UPDATE devices SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (_stamp(self._clock()), device_id),
            )
        return self.get(device_id)

    # -- pairing ------------------------------------------------------------

    @_state_errors
    def add_pairing(
        self, name: str, platform: str = "ios", ttl: int = 600, ts_key_id: Optional[str] = None
    ) -> tuple[Pairing, str]:
        """Create a one-time pairing code for a device to be named `name`;
        return the pairing and the code. Only the code's hash is stored."""
        name, platform = check_device(name, platform)
        if not PAIR_TTL_MIN <= ttl <= PAIR_TTL_MAX:
            raise StateError(f"ttl must be {PAIR_TTL_MIN}–{PAIR_TTL_MAX} seconds")
        code = secrets.token_urlsafe(16)  # 128 random bits
        now = self._clock()
        created, expires = _stamp(now), _stamp(now + datetime.timedelta(seconds=ttl))
        pairing_id = secrets.token_hex(8)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO pairings"
                " (id, code_hash, name, platform, created_at, expires_at, ts_key_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (pairing_id, hash_token(code), name, platform, created, expires, ts_key_id),
            )
        pairing = Pairing(
            pairing_id, name, platform, created, expires, None, None, ts_key_id, None
        )
        return pairing, code

    @_state_errors
    def redeem_pairing(
        self, code: str, platform: Optional[str] = None, tailnet_ip: Optional[str] = None
    ) -> Optional[tuple[Device, str]]:
        """Exchange a pairing code for a new owner device and its token, in one
        transaction. None if the code is unknown, expired or already used (the
        caller cannot tell which). `platform` overrides the pairing's.

        `tailnet_ip` (canonical form) is refused with TailnetIpTaken, the code
        left unused, if an active device was paired from that address: revoke
        would otherwise take one node for two devices."""
        if not code or len(code) > _CODE_MAX:
            return None
        if platform is not None:
            platform = check_platform(platform)
        now = _stamp(self._clock())
        try:
            with self._write() as conn:
                row = conn.execute(
                    "SELECT id, name, platform FROM pairings"
                    " WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                    (hash_token(code), now),
                ).fetchone()
                if row is None:
                    return None
                pairing_id, name, paired_platform = row
                if tailnet_ip and self._ip_holders(conn, tailnet_ip):
                    raise TailnetIpTaken(tailnet_ip)
                device, token = self._insert_device(
                    conn, name, platform or paired_platform, "owner"
                )
                used = conn.execute(
                    "UPDATE pairings SET used_at = ?, device_id = ?, tailnet_ip = ?"
                    " WHERE id = ? AND used_at IS NULL",
                    (now, device.id, tailnet_ip, pairing_id),
                )
                if used.rowcount != 1:
                    raise _Lost  # rolls the new device back too
        except _Lost:
            return None
        return device, token

    @staticmethod
    def _ip_holders(conn: sqlite3.Connection, tailnet_ip: str) -> list[Device]:
        rows = conn.execute(
            "SELECT DISTINCT d.id, d.name, d.platform, d.role, d.created_at, d.last_seen_at,"
            " d.revoked_at FROM devices d JOIN pairings p ON p.device_id = d.id"
            " WHERE p.tailnet_ip = ? AND d.revoked_at IS NULL ORDER BY d.created_at, d.id",
            (tailnet_ip,),
        ).fetchall()
        return [_device(r) for r in rows]

    @_state_errors
    def active_devices_with_ip(self, tailnet_ip: str) -> list[Device]:
        """Active (not revoked) devices paired from this tailnet address."""
        with self._connect() as conn:
            return self._ip_holders(conn, tailnet_ip)

    @_state_errors
    def pairing_for_device(self, device_id: str) -> Optional[Pairing]:
        """The pairing that created this device, if it was paired."""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_PAIRING_COLUMNS} FROM pairings WHERE device_id = ?"
                " ORDER BY used_at DESC LIMIT 1",
                (device_id,),
            ).fetchone()
        return Pairing(*row) if row else None

    # -- write audit --------------------------------------------------------

    @_state_errors
    def record_write(
        self, device_id: str, endpoint: str, block_uuid: Optional[str], status: int
    ) -> None:
        """Note one App API write: device, time, call, block uuid, HTTP status."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO writes (at, device_id, endpoint, block_uuid, status)"
                " VALUES (?, ?, ?, ?, ?)",
                (_stamp(self._clock()), device_id, endpoint, block_uuid, status),
            )

    @_state_errors
    def keep_deleted(self, device_id: str, snapshot: dict) -> None:
        """Keep what a delete is about to remove (`Writer.delete`'s `keep`)."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO deleted (at, device_id, block_uuid, page, snapshot) VALUES (?, ?, ?, ?, ?)",
                (_stamp(self._clock()), device_id, snapshot["uuid"], snapshot["page"],
                 json.dumps(snapshot, ensure_ascii=False)),
            )

    @_state_errors
    def deleted(self, limit: int = 20, record_id: Optional[int] = None) -> list[DeletedRecord]:
        """Deleted blocks, newest first; or the one with `record_id`."""
        with self._connect() as conn:
            if record_id is not None:
                rows = conn.execute(
                    "SELECT id, at, device_id, block_uuid, page, snapshot FROM deleted WHERE id = ?",
                    (record_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, at, device_id, block_uuid, page, snapshot FROM deleted"
                    " ORDER BY id DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
        return [DeletedRecord(r[0], r[1], r[2], r[3], r[4], json.loads(r[5])) for r in rows]

    @_state_errors
    def recent_writes(self, limit: int = 50) -> list[WriteRecord]:
        """The latest audited writes, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT at, device_id, endpoint, block_uuid, status FROM writes"
                " ORDER BY at DESC, id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [WriteRecord(*r) for r in rows]
