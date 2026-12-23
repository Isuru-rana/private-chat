"""Custom instructions and the auto-lock time."""
import pytest

from test_api import PW, Clock, all_bytes, make_client, unlocked


def recorder(seen):
    async def llm(messages, tools=None):
        seen.append(messages)
        yield "content", "ok"
    return llm


def test_instructions_reach_every_chat(tmp_path):
    seen = []
    with make_client(tmp_path, Clock(), llm=recorder(seen)) as c:
        assert c.get("/api/settings").json() == {"instructions": ""}
        assert c.put("/api/settings", json={"instructions": " Answer in Sinhala. "}).json() == {"instructions": "Answer in Sinhala."}
        chat = c.post("/api/chats", json={"title": "t"}).json()
        c.post(f"/api/chats/{chat['id']}/messages", json={"content": "q"})
        h = {"X-Vault-Token": unlocked(c)}
        s = c.post("/api/secret/chats", json={"title": "t"}, headers=h).json()
        c.post(f"/api/secret/chats/{s['id']}/messages", json={"content": "q"}, headers=h)
    for msgs in seen:
        assert msgs[0]["role"] == "system" and "Answer in Sinhala." in msgs[0]["content"]
        assert msgs[-1] == {"role": "user", "content": "q"}


def test_no_instructions_no_system_message(tmp_path):
    seen = []
    with make_client(tmp_path, Clock(), llm=recorder(seen)) as c:
        chat = c.post("/api/chats", json={"title": "t"}).json()
        c.post(f"/api/chats/{chat['id']}/messages", json={"content": "q"})
    assert seen == [[{"role": "user", "content": "q"}]]


def test_secret_instructions_stay_in_the_vault(tmp_path):
    seen = []
    with make_client(tmp_path, Clock(), llm=recorder(seen)) as c:
        h = {"X-Vault-Token": unlocked(c)}
        r = c.put("/api/secret/settings", json={"instructions": "INSTR-CANARY", "idle_minutes": 30}, headers=h)
        assert r.json() == {"instructions": "INSTR-CANARY", "idle_minutes": 30}
        s = c.post("/api/secret/chats", json={"title": "t"}, headers=h).json()
        c.post(f"/api/secret/chats/{s['id']}/messages", json={"content": "q"}, headers=h)
        n = c.post("/api/chats", json={"title": "t"}).json()
        c.post(f"/api/chats/{n['id']}/messages", json={"content": "q"})
        c.post("/api/vault/lock")
        assert c.get("/api/secret/settings", headers=h).status_code == 401
    assert "INSTR-CANARY" in seen[0][0]["content"]
    assert "INSTR-CANARY" not in str(seen[1])
    assert b"INSTR-CANARY" not in all_bytes(tmp_path)


def test_instructions_too_long(tmp_path):
    with make_client(tmp_path, Clock()) as c:
        assert c.put("/api/settings", json={"instructions": "x" * 2001}).status_code == 400
        assert c.put("/api/settings", json={"instructions": "x" * 2000}).status_code == 200


def test_auto_lock_time_is_kept_with_the_vault(tmp_path):
    clock = Clock()
    with make_client(tmp_path, clock) as c:
        h = {"X-Vault-Token": unlocked(c)}
        assert c.get("/api/secret/settings", headers=h).json()["idle_minutes"] == 10
        c.put("/api/secret/settings", json={"instructions": "", "idle_minutes": 30}, headers=h)
        clock.t += 29 * 60
        assert c.get("/api/secret/chats", headers=h).status_code == 200
        c.post("/api/vault/lock")
    with make_client(tmp_path, clock) as c:  # a new start reads it from the vault
        h = {"X-Vault-Token": c.post("/api/vault/unlock", json={"password": PW}).json()["token"]}
        clock.t += 29 * 60
        assert c.get("/api/secret/chats", headers=h).status_code == 200
        clock.t += 31 * 60
        assert c.get("/api/secret/chats", headers=h).status_code == 401


@pytest.mark.parametrize("minutes", [0, -5, 7, 100000])
def test_auto_lock_time_only_from_the_list(tmp_path, minutes):
    with make_client(tmp_path, Clock()) as c:
        h = {"X-Vault-Token": unlocked(c)}
        r = c.put("/api/secret/settings", json={"instructions": "", "idle_minutes": minutes}, headers=h)
        assert r.status_code == 400
        assert c.get("/api/secret/settings", headers=h).json()["idle_minutes"] == 10


def test_typing_keeps_the_vault_open_but_never_reopens_it(tmp_path):
    clock = Clock()
    with make_client(tmp_path, clock) as c:
        h = {"X-Vault-Token": unlocked(c)}
        for _ in range(3):
            clock.t += 500
            assert c.post("/api/vault/touch", headers=h).status_code == 200
        clock.t += 601
        assert c.post("/api/vault/touch", headers=h).status_code == 401
        assert c.get("/api/vault").json()["unlocked"] is False
