"""The page itself, in a real browser (skipped unless Python Playwright is installed; see test_browser_lock.py)."""
import asyncio
import os
import socket
import threading
import time

import pytest
import uvicorn

from privatechat.app import create_app
from privatechat.crypto import FAST_KDF
from privatechat.llm import LLMError
from test_api import APP_TOKEN, PW, Clock, all_bytes, slots_ok
from test_api_web import Factory, call

sync_api = pytest.importorskip("playwright.sync_api")
expect = sync_api.expect


class ScriptedLLM:
    """Answers depend on a word in the newest message. HOLD waits for `release`."""

    def __init__(self):
        self.release = threading.Event()
        self.replies = {}
        self.thinking = []

    async def __call__(self, messages, tools=None, thinking=True):
        self.thinking.append(thinking)
        last = messages[-1]["content"]
        last = last if isinstance(last, str) else last[0]["text"]
        if "WEB" in last or messages[-1]["role"] == "tool":
            if tools and messages[-1]["role"] != "tool":
                while "LATE" in last and not self.release.is_set():
                    await asyncio.sleep(0.02)
                yield "tool_calls", [call("c1", "web_search", query="q1")]
            else:
                yield "content", f"answer from {last}"
        elif "HOLD" in last:
            yield "content", "\n\n".join(f"line {i}" for i in range(60))
            while not self.release.is_set():
                await asyncio.sleep(0.02)
            yield "content", "\n\nTHE-END"
        elif "BREAK" in last:
            yield "content", "half an answer"
            raise LLMError("reply stream ended early")
        else:
            yield "content", next((v for k, v in self.replies.items() if k in last), "Hi")


class App:
    def __init__(self, data, port, api, llm, clock):
        self.data, self.api, self.llm, self.clock = data, api, llm, clock
        self.url = f"http://127.0.0.1:{port}/?k={APP_TOKEN}"
        self.tor = False

    def on_disk(self, text):
        return text.encode() in all_bytes(self.data)


@pytest.fixture
def app(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    llm, clock = ScriptedLLM(), Clock()

    async def tor():
        return running.tor

    async def counter(text):
        return len(text) // 3 + 1

    api = create_app(tmp_path, kdf=FAST_KDF, llm=llm, clock=clock, slots_check=slots_ok, tor_check=tor,
                     counter=counter, app_token=APP_TOKEN, web_session_factory=Factory())
    running = App(tmp_path, port, api, llm, clock)
    srv = uvicorn.Server(uvicorn.Config(api, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:
        time.sleep(0.02)
    yield running
    llm.release.set()
    srv.should_exit = True
    t.join(5)


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        exe = os.environ.get("PC_CHROMIUM")
        b = p.chromium.launch(**({"executable_path": exe} if exe else {"channel": "chromium"}))
        yield b
        b.close()


@pytest.fixture
def page(app, browser):
    ctx = browser.new_context(viewport={"width": 1200, "height": 700}, permissions=["clipboard-read", "clipboard-write"])
    pg = ctx.new_page()
    pg.set_default_timeout(5000)
    problems = []
    pg.on("pageerror", lambda e: problems.append(str(e)))
    pg.on("console", lambda m: problems.append(m.text) if "Content Security Policy" in m.text else None)
    pg.goto(app.url)
    expect(pg.locator("#empty")).to_be_visible()
    yield pg
    ctx.close()
    assert problems == []


def wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.03)
    return cond()


def send(page, text):
    page.fill("#input", text)
    page.press("#input", "Enter")


def idle(page):
    expect(page.locator("#send")).to_be_visible()


def open_vault(page, create=True):
    page.click("#secret-entry")
    page.fill("#pw1", PW)
    if create:
        page.fill("#pw2", PW)
    page.click("#pw-ok")
    expect(page.locator("#new-secret")).to_be_visible()


FILE = {"name": "private.txt", "mimeType": "text/plain", "buffer": b"private file"}


# ---------- drafts ----------

def test_locking_clears_a_secret_draft(app, page):
    open_vault(page)
    page.click("#new-secret")
    page.type("#input", "DRAFT-CANARY")
    page.set_input_files("#file-input", [FILE])
    expect(page.locator("#chips .chip")).to_have_count(1)
    page.click("#lock-btn")
    expect(page.locator("#secret-entry")).to_be_visible()
    expect(page.locator("#input")).to_have_value("")
    expect(page.locator("#chips .chip")).to_have_count(0)
    page.focus("#input")
    page.keyboard.press("Control+z")  # undo must not bring it back
    expect(page.locator("#input")).to_have_value("")
    page.press("#input", "Enter")
    assert not app.on_disk("DRAFT-CANARY")


def test_a_lock_from_elsewhere_clears_a_secret_draft(app, page):
    open_vault(page)
    page.click("#new-secret")
    page.fill("#input", "DRAFT-CANARY")
    app.api.state.vault.lock()  # e.g. a second window was opened: a new page always locks
    page.evaluate("refreshLists()")  # any request notices the lock
    expect(page.locator("#secret-entry")).to_be_visible()
    expect(page.locator("#input")).to_have_value("")


def test_undo_never_brings_a_secret_draft_into_a_normal_chat(app, page):
    send(page, "normal")
    idle(page)
    open_vault(page)
    for leave in ("#new-chat", "#normal-list .open"):
        page.click("#new-secret")
        page.type("#input", "DRAFT-CANARY")
        page.click(leave)
        expect(page.locator("#input")).to_have_value("")
        page.focus("#input")
        page.keyboard.press("Control+z")
        expect(page.locator("#input")).to_have_value("")
    page.click("#lock-btn")
    page.focus("#input")
    page.keyboard.press("Control+z")
    expect(page.locator("#input")).to_have_value("")


def test_drafts_stay_with_their_chat(app, page):
    open_vault(page)
    page.click("#new-secret")
    page.fill("#input", "secret draft")
    page.set_input_files("#file-input", [FILE])
    expect(page.locator("#chips .chip")).to_have_count(1)
    page.click("#new-chat")
    expect(page.locator("#input")).to_have_value("")
    expect(page.locator("#chips .chip")).to_have_count(0)
    page.fill("#input", "normal draft")
    page.click("#new-secret")
    expect(page.locator("#input")).to_have_value("secret draft")
    expect(page.locator("#chips .chip")).to_have_count(1)
    page.click("#lock-btn")
    expect(page.locator("#input")).to_have_value("normal draft")  # only secret drafts are dropped


# ---------- while a reply is written ----------

def test_text_typed_during_a_reply_is_kept(app, page):
    send(page, "HOLD on")
    expect(page.locator("#input")).to_have_value("")  # sent text leaves the box at once
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    page.fill("#input", "my next question")
    app.llm.release.set()
    expect(page.locator(".msg.assistant")).to_contain_text("THE-END")
    idle(page)
    expect(page.locator("#input")).to_have_value("my next question")


def test_a_message_that_could_not_be_sent_comes_back(app, page):
    page.route("**/messages", lambda r: r.abort())
    send(page, "do not lose me")
    expect(page.locator("#attach-error")).not_to_be_empty()
    expect(page.locator("#input")).to_have_value("do not lose me")


def test_scrolling_up_during_a_reply_stays_up(app, page):
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    top = "document.getElementById('messages').scrollTop"
    assert wait(lambda: page.evaluate(top) > 200)  # follows the text by default
    page.evaluate(f"{top} = 0")
    app.llm.release.set()
    expect(page.locator(".msg.assistant")).to_contain_text("THE-END")
    idle(page)
    assert page.evaluate(top) < 50


def test_stop_button(app, page):
    expect(page.locator("#stop")).to_be_hidden()
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    expect(page.locator("#send")).to_be_hidden()
    page.click("#stop")
    idle(page)
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    expect(page.locator(".partial-note")).to_contain_text("Stopped")
    send(page, "hello")  # the chat goes on
    expect(page.locator(".msg.assistant").last).to_contain_text("Hi")


def test_a_failed_reply_keeps_its_text_and_offers_retry(app, page):
    send(page, "BREAK it")
    expect(page.locator(".msg.assistant")).to_contain_text("half an answer")
    expect(page.locator(".msg.error")).to_contain_text("reply stream ended early")
    expect(page.locator(".msg.error button")).to_contain_text("Retry")


def test_coming_back_to_a_chat_shows_the_reply_being_written(app, page):
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    page.click("#new-chat")
    expect(page.locator(".msg.assistant")).to_have_count(0)
    page.click(".chat-item .open")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    expect(page.locator(".msg.error")).to_have_count(0)


def open_chat(page, title):
    page.locator(".chat-item", has_text=title).locator(".open").click()


def test_a_web_request_waits_while_another_chat_is_open(app, page):
    app.tor = True
    send(page, "WEB question")
    expect(page.locator(".approval")).to_be_visible()
    page.click("#new-chat")
    expect(page.locator(".approval")).to_have_count(0)
    expect(page.locator(".chat-item .mark")).to_have_text("needs your OK")
    open_chat(page, "WEB question")
    page.locator(".approval button", has_text="Allow").click()
    expect(page.locator(".msg.assistant")).to_contain_text("answer from result for q1")
    expect(page.locator(".chat-item .mark")).to_be_empty()


def test_a_web_request_that_comes_while_away_can_still_be_allowed(app, page):
    app.tor = True
    send(page, "WEB LATE question")
    expect(page.locator(".msg.user")).to_be_visible()
    page.click("#new-chat")
    expect(page.locator(".chat-item .mark")).to_have_text("writing…")
    app.llm.release.set()
    expect(page.locator(".chat-item .mark")).to_have_text("needs your OK")
    open_chat(page, "WEB LATE")
    page.locator(".approval button", has_text="Allow").click()
    expect(page.locator(".msg.assistant")).to_contain_text("answer from result for q1")


def test_a_second_chat_can_be_asked_during_a_reply(app, page):
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    page.click("#new-chat")
    expect(page.locator("#stop")).to_be_hidden()
    send(page, "hello")  # Gemma writes one reply at a time: this one waits its turn
    expect(page.locator(".msg.assistant")).to_contain_text("Waiting for the reply in another chat")
    open_chat(page, "HOLD on")
    expect(page.locator("#stop")).to_be_visible()
    app.llm.release.set()
    expect(page.locator(".msg.assistant")).to_contain_text("THE-END")
    idle(page)
    open_chat(page, "hello")
    expect(page.locator(".msg.user")).to_have_text("hello")
    expect(page.locator(".msg.assistant")).to_contain_text("Hi")
    expect(page.locator("#messages")).not_to_contain_text("line")


@pytest.mark.parametrize("title", ["question", "first"])
def test_coming_back_before_the_message_is_saved(app, page, title):
    if title == "first":
        send(page, "first")
        idle(page)
    else:
        send(page, "other")
        idle(page)
        page.click("#new-chat")
    held = []
    page.route("**/messages", lambda route: held.append(route))
    send(page, "HOLD question")
    assert wait(lambda: page.wait_for_timeout(20) or held)
    page.click("#new-chat")
    open_chat(page, "HOLD question" if title == "question" else "first")
    expect(page.locator("#stop")).to_be_visible()
    held[0].continue_()
    expect(page.locator(".msg.user").last).to_have_text("HOLD question")
    expect(page.locator(".msg.assistant").last).to_contain_text("line 59")
    expect(page.locator(".msg.error")).to_have_count(0)
    app.llm.release.set()
    expect(page.locator(".msg.assistant").last).to_contain_text("THE-END")


def test_a_reply_that_ends_while_its_chat_is_opening_is_shown(app, page):
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    page.click("#new-chat")
    held = []

    def hold_first(route):
        if route.request.method != "GET" or held:
            return route.continue_()
        held.append((route, route.fetch()))  # the chat as it was before the reply was saved

    page.route("**/api/chats/*", hold_first)
    open_chat(page, "HOLD on")
    assert wait(lambda: page.wait_for_timeout(20) or held)
    app.llm.release.set()
    expect(page.locator(".chat-item .mark")).to_be_empty()
    held[0][0].fulfill(response=held[0][1])
    expect(page.locator(".msg.assistant")).to_contain_text("THE-END")
    expect(page.locator(".msg.error")).to_have_count(0)


def test_a_failed_message_goes_back_to_its_own_chat(app, page):
    send(page, "first")
    idle(page)
    held = []
    page.route("**/messages", lambda route: held.append(route))
    send(page, "lost words")
    assert wait(lambda: page.wait_for_timeout(20) or held)
    page.click("#new-chat")
    open_chat(page, "first")
    expect(page.locator(".msg.user")).to_have_text("first")
    page.fill("#input", "next words")
    held[0].abort()
    expect(page.locator("#input")).to_have_value("lost words\nnext words")


def test_only_a_few_chats_can_wait_for_replies(app, page):
    # a browser keeps at most 6 connections open to the app: replies must never use them all up,
    # or the Lock button would have to wait for them
    open_vault(page)
    for i in range(4):
        page.click("#new-chat")
        send(page, f"HOLD {i}")
        expect(page.locator(".msg.assistant")).to_contain_text("line 59" if i == 0 else "Waiting")
    page.click("#new-chat")
    send(page, "one more")
    expect(page.locator("#attach-error")).to_contain_text("4 chats")
    expect(page.locator("#input")).to_have_value("one more")
    page.click("#lock-btn")
    expect(page.locator("#secret-entry")).to_be_visible()


def test_locking_closes_the_connections_of_secret_replies(app, page):
    # even before the server has answered: the lock must never wait behind them
    ended, held = [], []
    page.on("requestfailed", lambda r: ended.append(r.url))
    page.on("requestfinished", lambda r: ended.append(r.url))
    open_vault(page)
    page.click("#new-secret")
    send(page, "HOLD on")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")
    page.route("**/api/vault/lock", lambda route: held.append(route))
    page.click("#lock-btn")
    assert wait(lambda: page.wait_for_timeout(20) or (held and any(u.endswith("/messages") for u in ended)))
    held[0].continue_()
    expect(page.locator("#secret-entry")).to_be_visible()
    expect(page.locator("#attach-error")).to_be_empty()
    expect(page.locator("#input")).to_have_value("")


def test_locking_leaves_a_normal_reply_alone(app, page):
    app.tor = True
    send(page, "WEB question")
    expect(page.locator(".approval")).to_be_visible()
    open_vault(page)
    page.click("#lock-btn")
    expect(page.locator("#secret-entry")).to_be_visible()
    page.locator(".approval button", has_text="Allow").click()
    expect(page.locator(".msg.assistant")).to_contain_text("answer from result for q1")


def test_a_secret_reply_never_shows_in_another_chat(app, page):
    open_vault(page)
    page.click("#new-secret")
    held = []
    page.route("**/api/secret/chats/*/messages", lambda route: held.append(route))
    send(page, "HOLD on")
    while not held:
        page.wait_for_timeout(20)
    page.click("#new-chat")  # left before the server answered
    held[0].continue_()
    page.wait_for_timeout(500)
    expect(page.locator("#messages")).not_to_contain_text("line")
    page.click("#secret-list .open")
    expect(page.locator(".msg.assistant")).to_contain_text("line 59")  # and it is there on return
    page.click("#lock-btn")
    expect(page.locator("#secret-entry")).to_be_visible()
    app.llm.release.set()
    page.wait_for_timeout(300)
    expect(page.locator("#messages")).not_to_contain_text("line")


# ---------- how replies look ----------

MARKDOWN = """# Title

Some *italic*, **bold**, ~~gone~~, `a*b*c` and 2 * 3 * 4.

- one
- two
  - nested

3. third
4. fourth

| Name | Price |
|:-----|------:|
| Tea  | **5** |

> quoted

```python
x = "<b>" * 2
```

See [the docs](https://example.org/a_(b)) or https://example.org/x.
"""


def test_markdown(app, page):
    app.llm.replies["FORMAT"] = MARKDOWN
    send(page, "FORMAT")
    msg = page.locator(".msg.assistant")
    expect(msg.locator("h3")).to_have_text("Title")
    expect(msg.locator("em")).to_have_text("italic")
    expect(msg.locator("strong")).to_have_text(["bold", "5"])
    expect(msg.locator("p code")).to_have_text("a*b*c")
    expect(msg.locator("p").first).to_contain_text("2 * 3 * 4.")
    expect(msg.locator("ul > li")).to_have_count(3)
    expect(msg.locator("ul ul > li")).to_have_text("nested")
    assert msg.locator("ol").get_attribute("start") == "3"
    expect(msg.locator("th")).to_have_text(["Name", "Price"])
    expect(msg.locator("td")).to_have_text(["Tea", "5"])
    expect(msg.locator("blockquote")).to_have_text("quoted")
    expect(msg.locator("pre code")).to_have_text('x = "<b>" * 2')
    expect(msg.locator(".md-link")).to_have_text(["the docs", "https://example.org/x"])
    msg.locator(".code-copy").click()
    assert wait(lambda: page.evaluate("navigator.clipboard.readText()") == 'x = "<b>" * 2')


def test_links_copy_and_never_open(app, page):
    """Opening a link would load the site without Tor, and its address could carry chat text."""
    app.llm.replies["LINK"] = "[the docs](https://example.org/a_(b)) ![pic](https://example.org/p.png)"
    requests = []
    page.on("request", lambda r: requests.append(r.url))
    send(page, "LINK")
    page.locator(".md-link").first.click()
    assert wait(lambda: page.evaluate("navigator.clipboard.readText()") == "https://example.org/a_(b)")
    expect(page.locator(".msg.assistant a, .msg.assistant img")).to_have_count(0)
    assert not [u for u in requests if "example.org" in u]


@pytest.mark.parametrize("bad", [
    "<img src=x onerror=alert(1)>",
    "[x](javascript:alert(1))",
    '[x](https://e.org/"onclick="alert(1))',
    "```\"><script>alert(1)</script>\n<script>alert(1)</script>",
    "| <b>a</b> |\n|---|\n| <img src=x> |",
    "- <iframe src=//e.org>\n  > <svg onload=alert(1)>",
    "**<i onmouseover=alert(1)>x</i>**",
])
def test_markdown_never_makes_html_from_the_reply(page, bad):
    tags = page.evaluate("""(src) => {
        const d = document.createElement('div');
        d.innerHTML = renderMarkdown(src);
        const ok = new Set(['P','DIV','SPAN','BUTTON','PRE','CODE','TABLE','THEAD','TBODY','TR','TH','TD','UL','LI','BLOCKQUOTE','STRONG','BR']);
        const attrs = new Set(['class','type','title','data-url']);
        return [...d.querySelectorAll('*')].filter((e) => !ok.has(e.tagName) || [...e.attributes].some((a) => !attrs.has(a.name)))
            .map((e) => e.outerHTML);
    }""", bad)
    assert tags == []


def test_markdown_is_fast_on_hostile_text(page):
    ms = page.evaluate("""() => {
        const t = performance.now();
        for (const s of ['*a ', '[', '> ', '- ', '`', '**', '_a ', '| ', ' ', '[a](', '  - x\\n  ']) renderMarkdown(s.repeat(16000 / s.length));
        return performance.now() - t;
    }""")
    assert ms < 3000


def test_web_panel_says_when_the_web_was_not_used(app, page):
    send(page, "news?")  # new chats ask once; Tor is down in this test
    panel = page.locator(".web-panel summary")
    expect(panel).to_have_text("🌐 Web not used: Tor isn't running")
    panel.click()
    expect(page.locator(".web-step")).to_have_text("Web search (failed) - Tor isn't running")
    texts = page.evaluate("""() => [
        [{ kind: 'search', query: 'a', status: 'done' }],
        [{ kind: 'search', query: 'a', status: 'done' }, { kind: 'search', query: 'b', status: 'done' }, { kind: 'page', url: 'https://e.org', status: 'done' }, { kind: 'page', url: 'https://f.org', status: 'error' }],
        [{ kind: 'search', query: 'a', status: 'denied' }],
        [{ kind: 'file', name: 'a', status: 'done' }],
    ].map((s) => webPanel(s).querySelector('summary').textContent)""")
    assert texts == ["🌐 Used the web: 1 search", "🌐 Used the web: 2 searches, 1 page", "🌐 Web not used: denied", "📄 Opened 1 file"]


# ---------- chat list ----------

def test_rename_and_search(app, page):
    app.llm.replies["fruit"] = "Try a durian."
    send(page, "fruit ideas")
    idle(page)
    page.click("#new-chat")
    send(page, "other")
    idle(page)
    item = page.locator(".chat-item", has_text="fruit ideas")
    item.hover()
    item.locator(".ren").click()
    page.fill(".rename-input", "Snacks")
    page.press(".rename-input", "Enter")
    expect(page.locator(".chat-item .title")).to_have_text(["other", "Snacks"])
    page.fill("#search", "DURIAN")
    expect(page.locator(".chat-item .title")).to_have_text(["Snacks"])
    expect(page.locator(".chat-item .snippet")).to_contain_text("durian")
    page.fill("#search", "zzz")
    expect(page.locator("#normal-list")).to_contain_text("No chats found")
    page.fill("#search", "")
    expect(page.locator(".chat-item")).to_have_count(2)


def test_locking_clears_the_search_box(page):
    open_vault(page)
    page.fill("#search", "secret words")
    page.click("#lock-btn")
    expect(page.locator("#search")).to_have_value("")


def test_chat_list_with_the_keyboard(page):
    send(page, "first chat")
    idle(page)
    page.click("#new-chat")
    page.focus(".chat-item .open")
    page.keyboard.press("Enter")
    expect(page.locator(".msg.user")).to_have_text("first chat")
    expect(page.locator(".chat-item .open")).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator(".chat-item .ren")).to_be_focused()
    expect(page.locator(".chat-item .ren")).to_be_visible()


def test_narrow_window(page):
    page.set_viewport_size({"width": 390, "height": 780})
    expect(page.locator("#sidebar")).to_be_hidden()
    assert page.locator("#input").bounding_box()["width"] > 140
    page.click("#side-toggle")
    expect(page.locator("#sidebar")).to_be_visible()
    page.click("#new-chat")
    expect(page.locator("#sidebar")).to_be_hidden()
    page.set_viewport_size({"width": 1200, "height": 700})
    expect(page.locator("#sidebar")).to_be_visible()
    page.click("#side-toggle")
    expect(page.locator("#sidebar")).to_be_hidden()


def test_narrow_chat_list_closes_without_picking_a_chat(page):
    page.set_viewport_size({"width": 390, "height": 780})
    page.click("#side-toggle")
    page.mouse.click(370, 400)  # beside the list
    expect(page.locator("#sidebar")).to_be_hidden()
    page.click("#side-toggle")
    page.keyboard.press("Escape")
    expect(page.locator("#sidebar")).to_be_hidden()


# ---------- settings ----------

def test_thinking_button(app, page):
    page.click("#think-btn")
    send(page, "quick one")
    idle(page)
    expect(page.locator("#think-btn")).to_have_attribute("aria-pressed", "false")
    page.click("#think-btn")
    expect(page.locator("#think-btn")).to_have_attribute("aria-pressed", "true")
    send(page, "hard one")
    idle(page)
    assert app.llm.thinking == [False, True]
    page.click("#new-chat")
    expect(page.locator("#think-btn")).to_have_attribute("aria-pressed", "true")


def test_settings(app, page):
    page.click("#settings-btn")
    expect(page.locator("#set-secret")).to_be_hidden()
    page.fill("#set-instructions", "Be brief.")
    page.click("#set-ok")
    expect(page.locator("#settings-dialog")).to_be_hidden()
    open_vault(page)
    page.click("#settings-btn")
    expect(page.locator("#set-instructions")).to_have_value("Be brief.")
    page.fill("#set-secret-instructions", "INSTR-CANARY")
    page.click("#set-ok")
    expect(page.locator("#settings-dialog")).to_be_hidden()
    page.click("#settings-btn")
    expect(page.locator("#set-secret-instructions")).to_have_value("INSTR-CANARY")
    app.api.state.vault.lock()
    page.evaluate("refreshLists()")
    expect(page.locator("#settings-dialog")).to_be_hidden()  # locking closes it
    expect(page.locator("#set-secret-instructions")).to_have_value("")
    assert not app.on_disk("INSTR-CANARY")


def test_backup_and_restore(app, page, tmp_path_factory):
    open_vault(page)
    page.click("#new-secret")
    send(page, "keep this")
    idle(page)
    page.click("#settings-btn")
    with page.expect_download() as dl:
        page.click("#backup-btn")
    assert dl.value.suggested_filename.startswith("private-chat-backup-")
    copy = tmp_path_factory.mktemp("backup") / "b.bin"
    dl.value.save_as(copy)
    page.click("#set-cancel")
    page.click("#new-secret")
    send(page, "written after the backup")
    idle(page)
    page.click("#lock-btn")
    page.click("#secret-entry")
    page.click("#pw-restore")
    page.set_input_files("#restore-file", str(copy))
    page.fill("#restore-pw", PW)
    expect(page.locator("#restore-ok")).to_be_disabled()  # a vault exists: replacing it needs the typed word
    page.fill("#restore-confirm", "REPLACE")
    page.click("#restore-ok")
    expect(page.locator("#secret-list .title")).to_have_text(["keep this"])
