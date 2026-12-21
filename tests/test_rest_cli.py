"""The `kvali devices` command."""

from __future__ import annotations

import pytest

from mcp_server_logseq.rest import DeviceStore
from mcp_server_logseq.rest.cli import main


@pytest.fixture(autouse=True)
def no_dotenv(monkeypatch) -> None:
    # A developer's .env must not point the tests at a real state dir.
    monkeypatch.setattr("mcp_server_logseq.rest.cli.load_dotenv", lambda: None)


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_add_prints_only_the_token_on_stdout(tmp_path, capsys) -> None:
    DeviceStore(tmp_path)  # the server created it
    code, out, err = run(capsys, "--state-dir", str(tmp_path), "devices", "add", "iPhone")
    assert code == 0
    token = out.strip()
    assert token.startswith("kvali_") and "\n" not in token
    assert "shown only now" in err and token not in err
    assert f"state: {tmp_path / 'state.sqlite3'}" in err
    assert DeviceStore(tmp_path).authenticate(token).name == "iPhone"


def test_list_shows_devices_but_never_tokens(tmp_path, capsys) -> None:
    store = DeviceStore(tmp_path)
    device, token = store.add("iPhone")
    code, out, _ = run(capsys, "--state-dir", str(tmp_path), "devices")
    assert code == 0
    assert device.id in out and "iPhone" in out and "active" in out
    assert token not in out and "kvali_" not in out
    assert run(capsys, "--state-dir", str(tmp_path), "devices", "list")[1] == out


def test_list_with_no_devices(tmp_path, capsys) -> None:
    DeviceStore(tmp_path)
    assert run(capsys, "--state-dir", str(tmp_path), "devices")[1] == "no devices\n"


def test_revoke_kills_the_token_and_shows_in_the_list(tmp_path, capsys) -> None:
    store = DeviceStore(tmp_path)
    device, token = store.add("iPhone")
    code, out, _ = run(capsys, "--state-dir", str(tmp_path), "devices", "revoke", device.id)
    assert code == 0 and "Revoked" in out
    assert store.authenticate(token) is None
    assert "revoked" in run(capsys, "--state-dir", str(tmp_path), "devices")[1]


def test_revoking_an_unknown_id_fails(tmp_path, capsys) -> None:
    DeviceStore(tmp_path)
    code, _, err = run(capsys, "--state-dir", str(tmp_path), "devices", "revoke", "nope")
    assert code == 1 and "no device" in err


def test_a_bad_name_fails_cleanly(tmp_path, capsys) -> None:
    DeviceStore(tmp_path)
    code, out, err = run(capsys, "--state-dir", str(tmp_path), "devices", "add", "   ")
    assert code == 1 and out == "" and "device name" in err


def test_the_state_dir_comes_from_the_environment(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("LOGSEQ_MCP_STATE_DIR", str(tmp_path / "env-state"))
    DeviceStore(tmp_path / "env-state")
    assert run(capsys, "devices", "add", "iPhone")[0] == 0
    assert len(DeviceStore(tmp_path / "env-state").list()) == 1


@pytest.mark.parametrize("action", [[], ["add", "iPhone"], ["revoke", "x"]])
def test_no_state_file_means_no_tokens_and_no_new_file(tmp_path, capsys, action) -> None:
    """A wrong state dir must not quietly mint tokens the server never sees."""
    code, out, err = run(capsys, "--state-dir", str(tmp_path / "wrong"), "devices", *action)
    assert code == 1 and out == ""
    assert "no state file" in err and "--state-dir" in err
    assert not (tmp_path / "wrong").exists()


def test_audit_lists_the_latest_writes(tmp_path, capsys) -> None:
    store = DeviceStore(tmp_path)
    assert run(capsys, "--state-dir", str(tmp_path), "audit")[1] == "no writes\n"
    store.record_write("d1", "POST /journal", "u1", 201)
    store.record_write("d1", "PATCH /tasks", None, 409)
    code, out, _ = run(capsys, "--state-dir", str(tmp_path), "audit", "-n", "1")
    assert code == 0
    lines = out.splitlines()
    assert lines[0].split() == ["TIME", "DEVICE", "CALL", "BLOCK", "STATUS"]
    assert len(lines) == 2 and "PATCH /tasks" in lines[1] and lines[1].rstrip().endswith("409")


def test_trash_lists_and_prints_a_deleted_block_back_as_logseq_text(tmp_path, capsys) -> None:
    store = DeviceStore(tmp_path)
    assert run(capsys, "--state-dir", str(tmp_path), "trash")[1] == "no deleted blocks\n"
    store.keep_deleted("dev1", {
        "uuid": "u-1", "page": "Jan 2nd, 2026", "parent": None,
        "tree": {"uuid": "u-1", "content": "09:30 a note\nsecond line",
                 "children": [{"uuid": "u-2", "content": "TODO child\nid:: u-2", "children": []}]},
    })
    code, out, _ = run(capsys, "--state-dir", str(tmp_path), "trash")
    assert code == 0 and "Jan 2nd, 2026" in out and "09:30 a note" in out and "second line" not in out
    code, out, err = run(capsys, "--state-dir", str(tmp_path), "trash", "show", "1")
    assert code == 0 and "Paste" in err
    assert out.splitlines() == [
        "- 09:30 a note", "  second line", "  id:: u-1",
        "\t- TODO child", "\t  id:: u-2",
    ]
    assert run(capsys, "--state-dir", str(tmp_path), "trash", "show", "9")[0] == 1
