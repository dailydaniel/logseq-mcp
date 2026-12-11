"""Device tokens and roles for the App API, and the technical audit of its
writes, kept in a SQLite state file.

One token per device. The file stores only the token's SHA-256, never the token
itself, plus id, name, platform, role, created, last seen and revoked. A token
is shown once, when the device is added, and cannot be recovered afterwards.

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
)
SCHEMA_VERSION = len(_MIGRATIONS)


@dataclass(frozen=True)
class WriteRecord:
    at: str
    device_id: str
    endpoint: str
    block_uuid: Optional[str]
    status: int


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
        name = " ".join(name.split())
        platform = platform.strip().lower()
        if not name or len(name) > NAME_MAX:
            raise StateError(f"device name must be 1–{NAME_MAX} characters")
        if not platform or len(platform) > PLATFORM_MAX:
            raise StateError(f"platform must be 1–{PLATFORM_MAX} characters")
        if role not in ROLES:
            raise StateError(f"unknown role {role!r}; roles: {', '.join(ROLES)}")

        token = TOKEN_PREFIX + secrets.token_urlsafe(32)  # 256 random bits
        created = _stamp(self._clock())
        for _ in range(5):
            device_id = secrets.token_hex(4)
            try:
                with self._write() as conn:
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
    def recent_writes(self, limit: int = 50) -> list[WriteRecord]:
        """The latest audited writes, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT at, device_id, endpoint, block_uuid, status FROM writes"
                " ORDER BY at DESC, id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [WriteRecord(*r) for r in rows]
