from conftest import plain
import sqlite3

from privatechat.store import NormalStore


def test_crud(tmp_path):
    s = NormalStore(tmp_path / "chats.db")
    a = s.create_chat("first")
    b = s.create_chat("second")
    s.append_message(a["id"], "user", "hi")
    s.append_message(a["id"], "assistant", "hello")
    got = s.get_chat(a["id"])
    assert got["title"] == "first"
    assert plain(got["messages"]) == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]
    assert [c["id"] for c in s.list_chats()] == [a["id"], b["id"]]
    assert s.delete_chat(a["id"]) is True
    assert s.get_chat(a["id"]) is None
    assert s.delete_chat(a["id"]) is False
    with sqlite3.connect(tmp_path / "chats.db") as db:
        assert db.execute("select count(*) from messages").fetchone()[0] == 0


def test_persists_across_instances(tmp_path):
    s = NormalStore(tmp_path / "chats.db")
    c = s.create_chat("t")
    s.append_message(c["id"], "user", "x")
    assert NormalStore(tmp_path / "chats.db").get_chat(c["id"])["messages"][0]["content"] == "x"


ATT = [{"kind": "text", "name": "a.txt", "text": "hi", "truncated": False}]


def test_attachments_roundtrip(tmp_path):
    s = NormalStore(tmp_path / "chats.db")
    c = s.create_chat("t")
    s.append_message(c["id"], "user", "see file", ATT)
    s.append_message(c["id"], "assistant", "ok")
    assert plain(s.get_chat(c["id"])["messages"]) == [
        {"role": "user", "content": "see file", "attachments": ATT},
        {"role": "assistant", "content": "ok"},
    ]


def test_migrates_old_db_without_attachments_column(tmp_path):
    path = tmp_path / "chats.db"
    with sqlite3.connect(path) as db:
        db.executescript(
            "create table chats(id text primary key, title text not null, updated real not null);"
            "create table messages(chat_id text not null references chats(id) on delete cascade,"
            " idx integer not null, role text not null, content text not null, primary key(chat_id, idx));"
            "insert into chats values ('c1', 'old', 1.0);"
            "insert into messages values ('c1', 0, 'user', 'old msg');"
        )
    s = NormalStore(path)
    assert plain(s.get_chat("c1")["messages"]) == [{"role": "user", "content": "old msg"}]
    s.append_message("c1", "user", "new", ATT)
    assert s.get_chat("c1")["messages"][1]["attachments"] == ATT


def test_notes_roundtrip(tmp_path):
    s = NormalStore(tmp_path / "chats.db")
    c = s.create_chat("t")
    mid = s.append_message(c["id"], "user", "hi")
    assert s.notes(c["id"]) == {}
    s.save_notes(c["id"], mid, ["n1", "n2"])
    assert s.notes(c["id"]) == {mid: ["n1", "n2"]}
    s.save_notes(c["id"], mid, ["n3"])
    assert s.notes(c["id"]) == {mid: ["n3"]}


def test_notes_unknown_message_raises(tmp_path):
    import pytest
    s = NormalStore(tmp_path / "chats.db")
    c = s.create_chat("t")
    with pytest.raises(KeyError):
        s.save_notes(c["id"], "nope", ["x"])


def test_deleted_chats_are_erased_from_the_file(tmp_path):
    s = NormalStore(tmp_path / "chats.db")
    c = s.create_chat("TITLE-GONE")
    s.append_message(c["id"], "user", "TEXT-GONE " * 2000)
    s.delete_chat(c["id"])
    data = (tmp_path / "chats.db").read_bytes()
    assert b"TITLE-GONE" not in data and b"TEXT-GONE" not in data


def test_chats_deleted_by_an_older_version_are_erased_once(tmp_path):
    path = tmp_path / "chats.db"
    s = NormalStore(path)
    keep = s.create_chat("KEEP")
    old = s.create_chat("old")
    s.append_message(old["id"], "user", "LEFTOVER " * 2000)
    with sqlite3.connect(path) as db:  # what the older version did
        db.execute("pragma secure_delete = off")
        db.execute("pragma foreign_keys = on")
        db.execute("delete from chats where id = ?", (old["id"],))
        db.execute("pragma user_version = 0")
    assert b"LEFTOVER" in path.read_bytes()
    assert [c["id"] for c in NormalStore(path).list_chats()] == [keep["id"]]
    assert b"LEFTOVER" not in path.read_bytes()


def test_database_readable_only_by_owner(tmp_path):
    path = tmp_path / "chats.db"
    NormalStore(path)
    path.chmod(0o644)  # made by an older version
    NormalStore(path)
    assert path.stat().st_mode & 0o777 == 0o600
