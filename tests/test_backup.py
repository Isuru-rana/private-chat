"""Encrypted vault backup and restore."""
import struct

import pytest

from test_api import PW, Clock, make_client, unlocked


def restore(c, blob, password=PW, replace=False):
    pw = password.encode()
    return c.post("/api/vault/restore" + ("?replace=1" if replace else ""),
                  content=struct.pack(">I", len(pw)) + pw + blob,
                  headers={"Content-Type": "application/octet-stream"})


@pytest.fixture
def backup(tmp_path):
    """A backup holding one chat called 'from backup'."""
    with make_client(tmp_path / "a", Clock()) as c:
        h = {"X-Vault-Token": unlocked(c)}
        c.post("/api/secret/chats", json={"title": "from backup"}, headers=h)
        assert c.get("/api/vault/backup").status_code == 401
        r = c.get("/api/vault/backup", headers=h)
        assert r.status_code == 200 and b"from backup" not in r.content
        return r.content


def titles(c, token):
    return [x["title"] for x in c.get("/api/secret/chats", headers={"X-Vault-Token": token}).json()]


def test_restore_on_a_new_laptop(tmp_path, backup):
    with make_client(tmp_path / "b", Clock()) as c:
        r = restore(c, backup)
        assert r.status_code == 200
        assert titles(c, r.json()["token"]) == ["from backup"]


def test_restore_never_replaces_a_vault_silently(tmp_path, backup):
    with make_client(tmp_path / "b", Clock()) as c:
        token = unlocked(c)
        c.post("/api/secret/chats", json={"title": "current"}, headers={"X-Vault-Token": token})
        assert restore(c, backup).status_code == 409
        assert titles(c, token) == ["current"]
        r = restore(c, backup, replace=True)
        assert titles(c, r.json()["token"]) == ["from backup"]


@pytest.mark.parametrize("change", ["password", "damaged", "not a backup"])
def test_bad_restore_leaves_the_vault_alone(tmp_path, backup, change):
    with make_client(tmp_path / "b", Clock()) as c:
        token = unlocked(c)
        c.post("/api/secret/chats", json={"title": "current"}, headers={"X-Vault-Token": token})
        blob, pw = backup, PW
        if change == "password":
            pw = "some other password"
        elif change == "damaged":
            blob = backup[:-1] + bytes([backup[-1] ^ 1])
        else:
            blob = b"holiday.jpg" * 20
        r = restore(c, blob, pw, replace=True)
        assert r.status_code == (400 if change == "not a backup" else 401)
        assert titles(c, token) == ["current"]


def test_malformed_restore_body(tmp_path):
    with make_client(tmp_path, Clock()) as c:
        for body in (b"", b"\x00", struct.pack(">I", 99) + b"short"):
            assert c.post("/api/vault/restore", content=body).status_code == 400
        assert c.get("/api/vault").json()["exists"] is False


def test_big_backups_can_be_restored(tmp_path, backup):
    """Vaults with photos pass the normal 32 MB request limit; only restore allows it."""
    with make_client(tmp_path / "b", Clock()) as c:
        big = {"Content-Length": str(100 * 1024 * 1024)}
        assert c.post("/api/chats", headers=big).status_code == 413
        assert restore(c, backup + b"\x00" * (33 * 1024 * 1024)).status_code == 401  # read, then refused as damaged
