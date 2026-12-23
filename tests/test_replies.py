"""Stopping a reply, and keeping what was already written when a reply is cut off."""
import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn

from conftest import plain
from privatechat.app import create_app
from privatechat.crypto import FAST_KDF
from privatechat.llm import LLMError
from test_api import APP_TOKEN, Clock, all_bytes, events, make_client, slots_ok, unlocked
from test_api_web import SEARCH, Factory, ScriptLLM, in_thread, wait_pending, web_client


class EndlessLLM:
    """Writes `first`, then waits until it is cancelled."""

    def __init__(self, first="half an answer"):
        self.first = first
        self.waiting = threading.Event()
        self.cancelled = threading.Event()

    async def __call__(self, messages, tools=None):
        if self.first:
            yield "content", self.first
        self.waiting.set()
        try:
            await asyncio.sleep(60)
        except (asyncio.CancelledError, GeneratorExit):
            self.cancelled.set()
            raise


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("secret", [False, True])
def test_stop_keeps_what_was_written(tmp_path, secret):
    llm = EndlessLLM()
    with make_client(tmp_path, Clock(), llm=llm) as c:
        h = {"X-Vault-Token": unlocked(c)} if secret else {}
        base = "/api/secret/chats" if secret else "/api/chats"
        chat = c.post(base, json={"title": "t"}, headers=h).json()
        t, out = in_thread(c, f"{base}/{chat['id']}/messages", {"content": "q"}, h)
        assert llm.waiting.wait(5)
        assert c.post(f"{base}/{chat['id']}/stop", headers=h).json() == {"stopped": True}
        t.join(5)
        assert events(out["r"])[-1] == ("done", True)
        assert llm.cancelled.is_set()  # the model stops working too
        got = c.get(f"{base}/{chat['id']}", headers=h).json()["messages"]
        assert plain(got) == [{"role": "user", "content": "q"}, {"role": "assistant", "content": "half an answer"}]
        assert got[1]["meta"]["partial"] == "stopped"


def test_stop_before_any_text_saves_no_reply(tmp_path):
    llm = EndlessLLM(first="")
    with make_client(tmp_path, Clock(), llm=llm) as c:
        chat = c.post("/api/chats", json={"title": "t"}).json()
        t, out = in_thread(c, f"/api/chats/{chat['id']}/messages", {"content": "q"})
        assert llm.waiting.wait(5)
        c.post(f"/api/chats/{chat['id']}/stop")
        t.join(5)
        assert events(out["r"])[-1] == ("done", True)
        assert plain(c.get(f"/api/chats/{chat['id']}").json()["messages"]) == [{"role": "user", "content": "q"}]


def test_stop_with_nothing_running(tmp_path):
    with make_client(tmp_path, Clock()) as c:
        chat = c.post("/api/chats", json={"title": "t"}).json()
        assert c.post(f"/api/chats/{chat['id']}/stop").json() == {"stopped": False}
        assert c.post(f"/api/secret/chats/{chat['id']}/stop").status_code == 401


def test_stop_while_an_approval_waits(tmp_path):
    with web_client(tmp_path, ScriptLLM(SEARCH), Factory()) as c:
        chat = c.post("/api/chats", json={"title": "t", "web_mode": "ask_each"}).json()
        t, out = in_thread(c, f"/api/chats/{chat['id']}/messages", {"content": "q"})
        wait_pending(c)
        assert c.post(f"/api/chats/{chat['id']}/stop").json() == {"stopped": True}
        t.join(5)
        assert events(out["r"])[-1] == ("done", True)
        assert c.app.state.approvals == {}


def test_stopped_web_answer_still_counts_as_outside_text(tmp_path):
    """The kept text was written after reading the web, so the next turn must ask before searching."""
    rounds = [SEARCH, None, SEARCH]
    waiting = threading.Event()

    async def llm(messages, tools=None):
        step = rounds.pop(0) if rounds else [("content", "ok")]
        if step is None:
            yield "content", "from the web"
            waiting.set()
            await asyncio.sleep(60)
        for e in step:
            yield e

    with web_client(tmp_path, llm, Factory(new_urls=["https://seen.test/"])) as c:
        chat = c.post("/api/chats", json={"title": "t", "web_mode": "auto"}).json()
        url = f"/api/chats/{chat['id']}"
        t, _ = in_thread(c, f"{url}/messages", {"content": "q"})
        assert waiting.wait(5)
        c.post(f"{url}/stop")
        t.join(5)
        meta = c.get(url).json()["messages"][1]["meta"]
        assert meta["partial"] == "stopped" and meta["web"]["steps"][0]["status"] == "done"
        assert meta["urls"] == ["https://seen.test/"]
        t, out = in_thread(c, f"{url}/messages", {"content": "again"})
        aid = wait_pending(c)
        c.post("/api/web/approve", json={"id": aid, "allow": False})
        t.join(5)
        assert "earlier answers" in dict(events(out["r"]))["approval"]["because"]


def test_error_after_some_text_keeps_the_text(tmp_path):
    async def broken(messages):
        yield "content", "partial"
        raise LLMError("cut")

    with make_client(tmp_path, Clock(), llm=broken) as c:
        chat = c.post("/api/chats", json={"title": "t"}).json()
        ev = events(c.post(f"/api/chats/{chat['id']}/messages", json={"content": "q"}))
        assert ev[-1] == ("error", "cut")
        last = c.get(f"/api/chats/{chat['id']}").json()["messages"][-1]
        assert last["content"] == "partial" and last["meta"]["partial"] == "error"


def test_locking_mid_reply_leaves_nothing_readable(tmp_path):
    release = threading.Event()
    started = threading.Event()

    async def llm(messages):
        yield "content", "REPLY-CANARY"
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        yield "content", "more"

    with make_client(tmp_path, Clock(), llm=llm) as c:
        h = {"X-Vault-Token": unlocked(c)}
        chat = c.post("/api/secret/chats", json={"title": "t"}, headers=h).json()
        t, out = in_thread(c, f"/api/secret/chats/{chat['id']}/messages", {"content": "q"}, h)
        assert started.wait(5)
        c.post("/api/vault/lock")
        release.set()
        t.join(5)
        assert events(out["r"])[-1] == ("error", "vault locked")
        assert b"REPLY-CANARY" not in all_bytes(tmp_path)


def test_closing_the_page_keeps_what_was_written(tmp_path):
    llm = EndlessLLM()
    app = create_app(tmp_path, kdf=FAST_KDF, llm=llm, clock=Clock(), slots_check=slots_ok, app_token=APP_TOKEN,
                     tor_check=lambda: asyncio.sleep(0, False), counter=lambda t: asyncio.sleep(0, 1))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    assert wait_for(lambda: srv.started)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"X-App-Token": APP_TOKEN}) as c:
            chat = c.post("/api/chats", json={"title": "t"}).json()
            with c.stream("POST", f"/api/chats/{chat['id']}/messages", json={"content": "q"}) as r:
                next(r.iter_text())
                assert llm.waiting.wait(5)
            assert wait_for(lambda: len(c.get(f"/api/chats/{chat['id']}").json()["messages"]) == 2)
            last = c.get(f"/api/chats/{chat['id']}").json()["messages"][-1]
            assert last["content"] == "half an answer" and last["meta"]["partial"] == "stopped"
            assert llm.cancelled.is_set()
    finally:
        srv.should_exit = True
        t.join(5)


def test_replies_take_turns_on_the_model(tmp_path):
    """llama-server has one slot. A request queued there would run into the read timeout,
    so the next reply starts only when the one before it is finished."""
    now, most = 0, 0

    def llm(messages, tools=None, thinking=True):
        async def gen():
            nonlocal now, most
            now += 1
            most = max(most, now)
            try:
                for part in "abc":
                    await asyncio.sleep(0.03)
                    yield "content", part
            finally:
                now -= 1
        return gen()

    with make_client(tmp_path, Clock(), llm=llm) as c:
        ids = [c.post("/api/chats", json={"title": t, "web_mode": "off"}).json()["id"] for t in "xy"]

        def ask(i):
            return events(c.post(f"/api/chats/{i}/messages", json={"content": "q"}))

        with ThreadPoolExecutor(2) as pool:
            both = list(pool.map(ask, ids))
        assert most == 1
        assert all(ev[-1] == ("done", True) for ev in both)
        assert all(c.get(f"/api/chats/{i}").json()["messages"][-1]["content"] == "abc" for i in ids)


def test_locking_ends_secret_replies_at_once(tmp_path):
    """Also the ones that wait for their turn: nothing of a locked vault may reach the model any more."""
    release, seen = threading.Event(), []

    async def llm(messages, tools=None):
        seen.append(str(messages))
        yield "content", "working"
        while not release.is_set():
            await asyncio.sleep(0.01)

    with make_client(tmp_path, Clock(), llm=llm) as c, ThreadPoolExecutor(3) as pool:
        h = {"X-Vault-Token": unlocked(c)}
        normal = c.post("/api/chats", json={"title": "n", "web_mode": "off"}).json()["id"]
        secret = [c.post("/api/secret/chats", json={"title": t, "web_mode": "off"}, headers=h).json()["id"] for t in "ab"]

        def ask(path, text, headers=None):
            return pool.submit(lambda: events(c.post(f"{path}/messages", json={"content": text}, headers=headers)))

        try:
            first = ask(f"/api/secret/chats/{secret[0]}", "RUNNING", h)
            assert wait_for(lambda: len(seen) == 1)
            queued = ask(f"/api/secret/chats/{secret[1]}", "QUEUED-CANARY", h)
            other = ask(f"/api/chats/{normal}", "normal question")
            assert wait_for(lambda: c.get(f"/api/chats/{normal}").json()["messages"])
            time.sleep(0.2)
            c.post("/api/vault/lock")
            assert first.result(3)[-1] == ("error", "vault locked")  # the model has not said a word since
            assert queued.result(3)[-1] == ("error", "vault locked")
            assert wait_for(lambda: len(seen) == 2)  # the normal reply gets its turn
        finally:
            release.set()
        assert other.result(3)[-1] == ("done", True)
        assert "normal question" in seen[1]
        assert not any("QUEUED-CANARY" in m for m in seen)
