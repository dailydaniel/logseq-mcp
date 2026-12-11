"""App API device store: tokens are shown once, stored only as hashes, revocable."""

from __future__ import annotations

import datetime
import os
import sqlite3
import stat

import pytest

from mcp_server_logseq.rest.devices import (
    SCHEMA_VERSION,
    DeviceStore,
    StateError,
    hash_token,
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)

    def __call__(self) -> datetime.datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += datetime.timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> DeviceStore:
    return DeviceStore(tmp_path / "state", clock=clock)


def test_a_new_device_gets_a_strong_token_that_is_stored_only_as_a_hash(store) -> None:
    device, token = store.add("iPhone")

    assert token.startswith("kvali_") and len(token) >= 40
    assert device.role == "owner" and device.platform == "ios" and not device.revoked
    assert device.created_at == "2026-01-02T03:04:05Z" and device.last_seen_at is None
    raw = store.path.read_bytes()
    assert token.encode() not in raw
    assert hash_token(token).encode() in raw


def test_two_devices_get_different_ids_and_tokens(store) -> None:
    a, ta = store.add("iPhone")
    b, tb = store.add("iPad", platform="iPadOS")
    assert a.id != b.id and ta != tb
    assert b.platform == "ipados"
    assert [d.id for d in store.list()] == [a.id, b.id]


def test_the_state_dir_and_file_are_owner_only(store) -> None:
    assert stat.S_IMODE(store.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_a_token_authenticates_its_device_and_nothing_else_does(store) -> None:
    device, token = store.add("iPhone")
    assert store.authenticate(token).id == device.id
    for bad in (None, "", token + "x", token[:-1], "Bearer " + token, "x" * 10_000):
        assert store.authenticate(bad) is None


def test_last_seen_is_written_at_most_once_a_minute(store, clock) -> None:
    device, token = store.add("iPhone")

    first = store.authenticate(token).last_seen_at
    assert first == "2026-01-02T03:04:05Z"
    clock.advance(30)
    assert store.authenticate(token).last_seen_at == first
    assert store.get(device.id).last_seen_at == first
    clock.advance(31)
    assert store.authenticate(token).last_seen_at == "2026-01-02T03:05:06Z"
    assert store.get(device.id).last_seen_at == "2026-01-02T03:05:06Z"


def test_a_revoked_token_stops_working_and_revoking_twice_keeps_the_first_time(store, clock) -> None:
    device, token = store.add("iPhone")
    other, other_token = store.add("iPad")

    revoked = store.revoke(device.id)
    assert revoked.revoked and revoked.revoked_at == "2026-01-02T03:04:05Z"
    assert store.authenticate(token) is None
    assert store.authenticate(other_token).id == other.id  # others unaffected

    clock.advance(3600)
    assert store.revoke(device.id).revoked_at == "2026-01-02T03:04:05Z"
    assert store.revoke("nope") is None


def test_names_platforms_and_roles_are_checked(store) -> None:
    for name in ("", "   ", "x" * 65):
        with pytest.raises(StateError):
            store.add(name)
    with pytest.raises(StateError):
        store.add("iPhone", platform="")
    with pytest.raises(StateError):
        store.add("iPhone", role="agent")
    device, _ = store.add("  my \n  iPhone ")
    assert device.name == "my iPhone"


def test_the_database_refuses_roles_the_code_does_not_know(store) -> None:
    conn = sqlite3.connect(store.path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO devices (id, name, platform, role, token_sha256, created_at)"
            " VALUES ('x', 'n', 'ios', 'admin', 'h', 't')"
        )
    conn.close()


def test_reopening_keeps_devices_and_the_schema_version(tmp_path, clock) -> None:
    first = DeviceStore(tmp_path, clock=clock)
    device, token = first.add("iPhone")

    again = DeviceStore(tmp_path, clock=clock)
    assert again.authenticate(token).id == device.id
    conn = sqlite3.connect(again.path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.close()


def test_a_state_file_from_a_newer_server_is_refused(tmp_path) -> None:
    DeviceStore(tmp_path)
    conn = sqlite3.connect(tmp_path / "state.sqlite3")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(StateError, match="newer"):
        DeviceStore(tmp_path)


def test_an_unusable_state_dir_is_a_clear_error(tmp_path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    with pytest.raises(StateError, match="state directory"):
        DeviceStore(blocker / "state")


def test_a_corrupt_state_file_is_a_clear_error(tmp_path) -> None:
    (tmp_path / "state.sqlite3").write_bytes(b"this is not sqlite" * 100)
    with pytest.raises(StateError):
        DeviceStore(tmp_path)


def test_create_false_refuses_a_missing_file_and_creates_nothing(tmp_path) -> None:
    with pytest.raises(StateError, match="no state file"):
        DeviceStore(tmp_path / "state", create=False)
    assert not (tmp_path / "state").exists()
    DeviceStore(tmp_path / "state")
    assert DeviceStore(tmp_path / "state", create=False).list() == []


def test_an_existing_loose_dir_and_file_are_tightened(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    os.chmod(state, 0o755)
    DeviceStore(state)
    os.chmod(state / "state.sqlite3", 0o644)
    store = DeviceStore(state)
    assert stat.S_IMODE(store.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_sqlite_failures_surface_as_state_errors(store) -> None:
    os.chmod(store.path, 0o400)
    try:
        with pytest.raises(StateError, match="readonly"):
            store.add("iPhone")
    finally:
        os.chmod(store.path, 0o600)


def test_a_state_file_from_step_2_gains_the_write_audit_and_stays_readable(tmp_path, clock) -> None:
    """A step-2 file gets the audit table in place, devices kept, and keeps
    schema version 1: a server rolled back to step 2/3 still opens it."""
    path = tmp_path / "state.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE devices (id TEXT PRIMARY KEY, name TEXT NOT NULL, platform TEXT NOT NULL,"
        " role TEXT NOT NULL CHECK (role IN ('owner')), token_sha256 TEXT NOT NULL UNIQUE,"
        " created_at TEXT NOT NULL, last_seen_at TEXT, revoked_at TEXT)"
    )
    conn.execute(
        "INSERT INTO devices (id, name, platform, role, token_sha256, created_at)"
        " VALUES ('d1', 'old phone', 'ios', 'owner', 'h', '2026-01-01T00:00:00Z')"
    )
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    store = DeviceStore(tmp_path, clock=clock)
    assert [d.name for d in store.list()] == ["old phone"]
    store.record_write("d1", "POST /journal", "u1", 201)
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1
    DeviceStore(tmp_path, clock=clock)  # reopening is a no-op
    assert len(store.recent_writes()) == 1


def test_the_write_audit_keeps_the_newest_first(store, clock) -> None:
    store.record_write("d1", "POST /journal", "u1", 201)
    clock.now += datetime.timedelta(seconds=5)
    store.record_write("d1", "PATCH /tasks", None, 409)
    store.record_write("d1", "PATCH /blocks", "u3", 200)
    rows = store.recent_writes()
    assert [(w.endpoint, w.block_uuid, w.status) for w in rows] == [
        ("PATCH /blocks", "u3", 200), ("PATCH /tasks", None, 409), ("POST /journal", "u1", 201),
    ]
    assert rows[0].at == "2026-01-02T03:04:10Z"
    assert len(store.recent_writes(1)) == 1
