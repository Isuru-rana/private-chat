"""Rename, search and thinking on/off, for normal and secret chats."""
import pytest

from test_api import Clock, all_bytes, make_client, unlocked


class RecordingLLM:
    def __init__(self):
        self.kwargs = []

    async def __call__(self, messages, **kw):
        self.kwargs.append(kw)
        yield "content", "The Zebra answer"


@pytest.fixture(params=[False, True], ids=["normal", "secret"])
def place(request, tmp_path):
    """(client, base url, headers, llm)"""
    llm = RecordingLLM()
    with make_client(tmp_path, Clock(), llm=llm) as c:
        if request.param:
            yield c, "/api/secret/chats", {"X-Vault-Token": unlocked(c)}, llm
        else:
            yield c, "/api/chats", {}, llm


def test_rename(place):
    c, base, h, _ = place
    a = c.post(base, json={"title": "old"}, headers=h).json()
    b = c.post(base, json={"title": "newer"}, headers=h).json()
    r = c.put(f"{base}/{a['id']}/title", json={"title": "  My \n trip  "}, headers=h)
    assert r.status_code == 200 and r.json()["title"] == "My trip"
    # renaming is not activity: the order stays
    assert [(x["id"], x["title"]) for x in c.get(base, headers=h).json()] == [(b["id"], "newer"), (a["id"], "My trip")]


def test_rename_rejects_empty_and_unknown(place):
    c, base, h, _ = place
    a = c.post(base, json={"title": "old"}, headers=h).json()
    assert c.put(f"{base}/{a['id']}/title", json={"title": "  "}, headers=h).status_code == 400
    assert c.put(f"{base}/nope/title", json={"title": "x"}, headers=h).status_code == 404
    long = c.put(f"{base}/{a['id']}/title", json={"title": "x" * 500}, headers=h).json()["title"]
    assert len(long) == 200


def test_search_titles_and_text(place):
    c, base, h, _ = place
    a = c.post(base, json={"title": "Holiday plans"}, headers=h).json()
    b = c.post(base, json={"title": "Work"}, headers=h).json()
    c.post(f"{base}/{b['id']}/messages", json={"content": "Tell me about the ශ්‍රී ලංකා coast"}, headers=h)
    find = lambda q: c.post(f"{base}/search", json={"q": q}, headers=h).json()
    assert [x["id"] for x in find("hOLIday")] == [a["id"]]
    hit = find("zebra")
    assert [x["id"] for x in hit] == [b["id"]] and "Zebra" in hit[0]["snippet"]
    assert [x["id"] for x in find("ලංකා")] == [b["id"]]
    assert find("nothing like this") == [] and find("   ") == []


def test_search_shows_no_snippet_when_the_title_matches(place):
    c, base, h, _ = place
    a = c.post(base, json={"title": "Holiday plans"}, headers=h).json()
    c.post(f"{base}/{a['id']}/messages", json={"content": "Holiday plans for April"}, headers=h)
    find = lambda q: c.post(f"{base}/search", json={"q": q}, headers=h).json()
    assert [x["snippet"] for x in find("holiday")] == [""]
    assert [x["snippet"] for x in find("april")] == ["Holiday plans for April"]


def test_search_only_the_version_on_screen(place):
    c, base, h, _ = place
    a = c.post(base, json={"title": "t"}, headers=h).json()
    c.post(f"{base}/{a['id']}/messages", json={"content": "walrus"}, headers=h)
    first = c.get(f"{base}/{a['id']}", headers=h).json()["messages"][0]["id"]
    c.post(f"{base}/{a['id']}/messages", json={"content": "penguin", "edit_of": first}, headers=h)
    find = lambda q: c.post(f"{base}/search", json={"q": q}, headers=h).json()
    assert find("walrus") == [] and len(find("penguin")) == 1


def test_thinking_switch_reaches_the_model(place):
    c, base, h, llm = place
    a = c.post(base, json={"title": "t"}, headers=h).json()
    assert a["thinking"] is True
    c.post(f"{base}/{a['id']}/messages", json={"content": "q"}, headers=h)
    r = c.put(f"{base}/{a['id']}/thinking", json={"on": False}, headers=h)
    assert r.status_code == 200 and r.json()["thinking"] is False
    c.post(f"{base}/{a['id']}/messages", json={"content": "q"}, headers=h)
    assert [k.get("thinking", True) for k in llm.kwargs] == [True, False]
    assert c.get(f"{base}/{a['id']}", headers=h).json()["thinking"] is False
    b = c.post(base, json={"title": "t", "thinking": False}, headers=h).json()
    assert b["thinking"] is False
    assert c.put(f"{base}/nope/thinking", json={"on": True}, headers=h).status_code == 404


def test_secret_chats_are_never_found_without_the_vault(tmp_path):
    with make_client(tmp_path, Clock()) as c:
        h = {"X-Vault-Token": unlocked(c)}
        c.post("/api/secret/chats", json={"title": "SECRET-TITLE"}, headers=h)
        assert c.post("/api/chats/search", json={"q": "secret"}).json() == []
        assert c.post("/api/secret/chats/search", json={"q": "secret"}).status_code == 401
        assert b"SECRET-TITLE" not in all_bytes(tmp_path)
