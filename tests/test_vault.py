from conftest import plain
import os
import stat

import pytest

from privatechat.crypto import FAST_KDF, WrongPassword
from privatechat.vault import Vault, VaultLocked

PW = "a strong vault password"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "vault.bin"


def make(path):
    return Vault(path, kdf=FAST_KDF)


def all_bytes(root):
    out = b""
    for dirpath, _, files in os.walk(root):
        for f in files:
            with open(os.path.join(dirpath, f), "rb") as fh:
                out += fh.read()
    return out


def test_create_short_password_rejected(path):
    with pytest.raises(ValueError):
        make(path).create("x" * 11)
    assert not path.exists()


def test_create_twice_rejected(path):
    v = make(path)
    v.create(PW)
    with pytest.raises(ValueError):
        v.create(PW)


def test_create_leaves_unlocked(path):
    v = make(path)
    v.create(PW)
    assert v.exists() and v.is_unlocked and v.list_chats() == []


def test_create_unlock_roundtrip(path):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    v.append_message(chat["id"], "user", "hello there")
    v.lock()
    v2 = make(path)
    v2.unlock(PW)
    got = v2.get_chat(chat["id"])
    assert got["title"] == "t"
    assert plain(got["messages"]) == [{"role": "user", "content": "hello there"}]


def test_locked_ops_raise(path):
    v = make(path)
    v.create(PW)
    v.lock()
    for op in (v.list_chats, lambda: v.get_chat("x"), lambda: v.create_chat("t")):
        with pytest.raises(VaultLocked):
            op()


def test_wrong_password(path):
    v = make(path)
    v.create(PW)
    v.lock()
    with pytest.raises(WrongPassword):
        v.unlock("x" * 12)
    assert not v.is_unlocked


def test_canary_not_on_disk(path, tmp_path):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("TITLE-CANARY")
    v.append_message(chat["id"], "user", "CANARY-XYZ")
    v.lock()
    data = all_bytes(tmp_path)
    assert b"CANARY-XYZ" not in data
    assert b"TITLE-CANARY" not in data
    assert PW.encode() not in data


def test_atomic_write_survives_failed_save(path, tmp_path, monkeypatch):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        raise OSError("disk gone")

    monkeypatch.setattr(os, "replace", flaky)
    with pytest.raises(OSError):
        v.append_message(chat["id"], "user", "lost")
    monkeypatch.setattr(os, "replace", real_replace)
    assert calls["n"] == 1
    assert not list(tmp_path.glob("*.tmp"))
    v2 = make(path)
    v2.unlock(PW)
    assert plain(v2.get_chat(chat["id"])["messages"]) == []


def test_delete_chat(path):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    assert v.delete_chat(chat["id"]) is True
    assert v.get_chat(chat["id"]) is None
    assert v.delete_chat(chat["id"]) is False


def test_list_newest_first(path):
    v = make(path)
    v.create(PW)
    a = v.create_chat("a")
    b = v.create_chat("b")
    v.append_message(a["id"], "user", "bump")
    assert [c["id"] for c in v.list_chats()][0] == a["id"]
    assert {c["id"] for c in v.list_chats()} == {a["id"], b["id"]}


def test_file_mode_600(path):
    make(path).create(PW)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_lock_during_save_waits_and_keeps_vault_readable(path, monkeypatch):
    import threading

    import privatechat.crypto as crypto

    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    real_urandom = crypto.os.urandom
    locker = threading.Thread(target=v.lock)

    def urandom_then_race(n):
        # a Lock click arrives while the save is mid-encryption
        if not locker.is_alive() and locker.ident is None:
            locker.start()
            locker.join(0.2)
        return real_urandom(n)

    monkeypatch.setattr(crypto.os, "urandom", urandom_then_race)
    v.append_message(chat["id"], "user", "TOP SECRET")
    monkeypatch.setattr(crypto.os, "urandom", real_urandom)
    locker.join(2)
    assert not v.is_unlocked
    v2 = make(path)
    v2.unlock(PW)
    assert v2.get_chat(chat["id"])["messages"][-1]["content"] == "TOP SECRET"


def test_commit_refuses_without_key(path):
    v = make(path)
    v.create(PW)
    chats = v._data["chats"]
    v._key = None
    with pytest.raises(VaultLocked):
        v._commit(lambda: chats.append({}), lambda: chats.pop())


def test_attachments_encrypted_on_disk(path, tmp_path):
    import base64

    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    img = base64.b64encode(b"\x89PNG\r\n\x1a\nIMAGE-CANARY").decode()
    atts = [
        {"kind": "image", "name": "photo-canary.png", "mime": "image/png", "data": img},
        {"kind": "text", "name": "f.txt", "text": "FILE-CANARY", "truncated": False},
    ]
    v.append_message(chat["id"], "user", "look", atts)
    v.lock()
    data = all_bytes(tmp_path)
    for secret in (b"IMAGE-CANARY", img.encode(), b"FILE-CANARY", b"photo-canary"):
        assert secret not in data
    v2 = make(path)
    v2.unlock(PW)
    assert v2.get_chat(chat["id"])["messages"][0]["attachments"] == atts


NEW_PW = "another strong password"


def test_change_password_keeps_chats(path):
    v = make(path)
    v.create(PW)
    cid = v.create_chat("keep")["id"]
    v.append_message(cid, "user", "secret text")
    old_blob = path.read_bytes()
    v.change_password(PW, NEW_PW)
    assert path.read_bytes()[:20] != old_blob[:20]  # fresh salt in the header
    v.append_message(cid, "assistant", "after change")  # still unlocked, saves under the new key
    v.lock()
    with pytest.raises(WrongPassword):
        v.unlock(PW)
    v.unlock(NEW_PW)
    assert [m["content"] for m in v.get_chat(cid)["messages"]] == ["secret text", "after change"]


def test_change_password_wrong_old_changes_nothing(path):
    v = make(path)
    v.create(PW)
    before = path.read_bytes()
    with pytest.raises(WrongPassword):
        v.change_password("not the password", NEW_PW)
    assert path.read_bytes() == before and v.is_unlocked


def test_change_password_rules(path):
    v = make(path)
    v.create(PW)
    with pytest.raises(ValueError):
        v.change_password(PW, "short")
    v.lock()
    with pytest.raises(VaultLocked):
        v.change_password(PW, NEW_PW)


def test_change_password_failed_write_keeps_old(path, monkeypatch):
    v = make(path)
    v.create(PW)
    cid = v.create_chat("x")["id"]
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        v.change_password(PW, NEW_PW)
    monkeypatch.undo()
    v.append_message(cid, "user", "still works")  # old key still in use
    v.lock()
    v.unlock(PW)
    assert v.get_chat(cid)["messages"][0]["content"] == "still works"


def test_destroy_removes_vault(path, tmp_path):
    v = make(path)
    v.create(PW)
    (tmp_path / ".vault-stray.tmp").write_bytes(b"leftover")
    v.destroy()
    assert not v.exists() and not v.is_unlocked
    assert list(tmp_path.iterdir()) == []
    v.create(NEW_PW)  # can start over
    assert v.list_chats() == []


def test_destroy_when_locked_or_missing(path):
    v = make(path)
    v.destroy()  # nothing there: no error
    v.create(PW)
    v.lock()
    v.destroy()
    assert not v.exists()


def test_change_password_derives_keys_outside_the_lock(path, monkeypatch):
    # Argon2 takes ~1 s; holding the vault lock that long would freeze streaming replies
    import threading
    from privatechat import vault as vault_module

    v = make(path)
    v.create(PW)
    real = vault_module.derive_key
    free = []

    def spy(*a):
        t = threading.Thread(target=lambda: free.append(v._mutex.acquire(timeout=0) and (v._mutex.release() or True)))
        t.start()
        t.join()
        return real(*a)

    monkeypatch.setattr(vault_module, "derive_key", spy)
    v.change_password(PW, NEW_PW)
    assert free == [True, True]


def test_notes_roundtrip_and_unknown_message(path):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    mid = v.append_message(chat["id"], "user", "hi")
    assert v.notes(chat["id"]) == {}
    v.save_notes(chat["id"], mid, ["n1", "n2"])
    assert v.notes(chat["id"]) == {mid: ["n1", "n2"]}
    with pytest.raises(KeyError):
        v.save_notes(chat["id"], "nope", ["x"])


def test_notes_survive_lock_unlock(path):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    mid = v.append_message(chat["id"], "user", "hi")
    v.save_notes(chat["id"], mid, ["secret note"])
    v.lock()
    v2 = make(path)
    v2.unlock(PW)
    assert v2.notes(chat["id"]) == {mid: ["secret note"]}
    assert b"secret note" not in all_bytes(path.parent)


def test_notes_failed_write_rolls_back(path, monkeypatch):
    v = make(path)
    v.create(PW)
    chat = v.create_chat("t")
    mid = v.append_message(chat["id"], "user", "hi")
    v.save_notes(chat["id"], mid, ["old"])
    real_replace = os.replace

    def flaky(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(os, "replace", flaky)
    with pytest.raises(OSError):
        v.save_notes(chat["id"], mid, ["new"])
    assert v.notes(chat["id"]) == {mid: ["old"]}
    monkeypatch.setattr(os, "replace", real_replace)
    v.save_notes(chat["id"], mid, ["again"])
    assert v.notes(chat["id"]) == {mid: ["again"]}
