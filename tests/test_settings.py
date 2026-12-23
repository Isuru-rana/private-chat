"""Custom instructions."""
from test_api import Clock, all_bytes, make_client, unlocked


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
        r = c.put("/api/secret/settings", json={"instructions": "INSTR-CANARY"}, headers=h)
        assert r.json() == {"instructions": "INSTR-CANARY"}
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
