"""HTTP API: normal chats (SQLite) + secret chats (encrypted vault), streamed replies."""

from datetime import datetime
import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel

from .attachments import AttachmentError, process
from .crypto import DEFAULT_KDF, KdfParams, WrongPassword, looks_like_vault
from . import agent, context, files
from .llm import MAX_TOKENS, LLMError, complete, count_tokens, slots_disabled, stream_chat
from .store import NormalStore
from .throttle import Throttle, boottime
from .vault import Vault, VaultLocked
from .web.net import isolation_for_chat, tor_client, tor_reachable
from .web.tools import WebSession, normalize_url, urls_in_text

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("privatechat")


class Password(BaseModel):
    password: str


class PasswordChange(BaseModel):
    old: str
    new: str


class WipeConfirm(BaseModel):
    confirm: str


class Title(BaseModel):
    title: str = "New chat"
    web_mode: str | None = None
    thinking: bool = True


class NewTitle(BaseModel):
    title: str


class Thinking(BaseModel):
    on: bool


class Search(BaseModel):
    q: str


class Instructions(BaseModel):
    instructions: str


class SecretSettings(BaseModel):
    instructions: str


class WebMode(BaseModel):
    mode: str


class Approval(BaseModel):
    id: str
    allow: bool
    query: str | None = None


class Upload(BaseModel):
    name: str = "file"
    mime: str = ""
    data: str


class Message(BaseModel):
    content: str = ""
    attachments: list[Upload] = []
    edit_of: str | None = None  # id of an earlier user message this replaces (new version)


class Regenerate(BaseModel):
    parent: str  # user message whose reply should be generated again


class Switch(BaseModel):
    message_id: str


def _alternating(messages: list[dict]) -> list[dict]:
    """Merge back-to-back turns of the same role (left behind by a failed reply);
    chat templates require user/assistant to alternate."""
    out: list[dict] = []
    for m in messages:
        if out and out[-1]["role"] == m["role"]:
            prev = out[-1]
            merged = {"id": m.get("id"), "role": m["role"], "content": (prev["content"] + "\n\n" + m["content"]).strip()}
            atts = (prev.get("attachments") or []) + (m.get("attachments") or [])
            if atts:
                merged["attachments"] = atts
            out[-1] = merged
        else:
            out.append(dict(m))
    return out


def _prepare(body: "Message", allow_empty: bool = False) -> list[dict]:
    """Validate a send request; returns processed attachments."""
    try:
        atts = process([u.model_dump() for u in body.attachments])
    except AttachmentError as e:
        raise HTTPException(400, str(e)) from None
    if not allow_empty and not body.content.strip() and not atts:
        raise HTTPException(400, "empty message")
    return atts


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


APPROVAL_TIMEOUT = 300  # seconds; no answer counts as Deny
NO_ANSWER = "I couldn't finish an answer — try again or rephrase."
TOR_DOWN = {"kind": "search", "status": "error", "detail": "Tor isn't running"}
FILE_MAX_ROUNDS = 4  # web off: 3 rounds with open_file, then the answer


def allowed_urls(history: list[dict]) -> set[str]:
    """Links the model may open this turn: URLs saved with earlier web answers on
    this branch plus URLs the user wrote. Never raises on malformed data."""
    raw: list = []
    for m in history:
        meta = m.get("meta")
        urls = meta.get("urls") if isinstance(meta, dict) else None
        if isinstance(urls, list):
            raw += urls
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            raw += urls_in_text(m["content"])
    return {n for n in (normalize_url(u) for u in raw if isinstance(u, str)) if n}


OUTSIDE_FILES = "this chat has attached files"
OUTSIDE_WEB = "earlier answers in this chat used web results"


def outside_text(history: list[dict]) -> str | None:
    """Why the model already sees text that didn't come from the user (so a page or file may have
    planted instructions): attachments anywhere on this branch, or an earlier answer that got web
    results. None for a clean chat. Never raises on malformed data."""
    if any(m.get("attachments") for m in history):
        return OUTSIDE_FILES
    for m in history:
        meta = m.get("meta")
        web = meta.get("web") if isinstance(meta, dict) else None
        steps = web.get("steps") if isinstance(web, dict) else None
        if isinstance(steps, list) and any(
            isinstance(st, dict) and st.get("status") == "done" and st.get("kind") in ("search", "page", "image")
            for st in steps
        ):
            return OUTSIDE_WEB
    return None


def now_note() -> str:
    """This machine's local date and time, so the model doesn't guess or print a placeholder."""
    now = datetime.now().astimezone()
    return f"Current local date and time: {now:%A} {now.day} {now:%B %Y, %H:%M} (UTC{now:%:z})."


def with_now(msgs: list[dict], note: str) -> list[dict]:
    """Put the time note on the newest user message only. It changes every minute, so at the start
    of the prompt it would stop llama-server reusing its cache of the unchanged earlier turns."""
    if not msgs or msgs[-1].get("role") != "user":
        return files.with_system(msgs, note)
    last = msgs[-1]
    c = last.get("content")
    if isinstance(c, list):
        content = [{"type": "text", "text": f"({note})"}, *c]
    else:
        content = f"({note})\n\n{c or ''}"
    return [*msgs[:-1], {**last, "content": content}]


def _default_web_session(chat_id: str, allowed: set[str]) -> WebSession:
    return WebSession(allowed, client=tor_client(isolation_for_chat(chat_id)))


# The page loads only its own script/style and data: images; it may never be framed (clickjacking).
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": CSP,
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# 20 MB of attachments is ~27 MB as base64 JSON; anything far beyond that is refused before it is read.
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_RESTORE_BYTES = 512 * 1024 * 1024  # a vault backup holds every secret attachment
RESTORE_PATH = "/api/vault/restore"

CONTEXT_SIZE = int(os.environ.get("PC_CTX", "16384"))  # must match llama-server's -c
SUMMARY_MAX_TOKENS = 600


def create_app(
    data_dir: Path,
    *,
    kdf: KdfParams = DEFAULT_KDF,
    llm: Callable[[list[dict]], AsyncIterator[tuple[str, str]]] = stream_chat,
    clock: Callable[[], float] = boottime,
    slots_check: Callable = slots_disabled,
    allowed_hosts: list[str] = ("127.0.0.1", "localhost"),
    counter: Callable[[str], Awaitable[int]] = count_tokens,
    summarizer: Callable[..., Awaitable[str]] = complete,
    context_budget: int = CONTEXT_SIZE - MAX_TOKENS - 300,
    web_session_factory: Callable[[str, set[str]], WebSession] | None = None,
    tor_check: Callable[[], Awaitable[bool]] = tor_reachable,
    app_token: str | None = None,
    now_text: Callable[[], str | None] = now_note,
) -> FastAPI:
    """app_token: per-launch secret every /api request must carry in X-App-Token (random if not given)."""
    app_token = app_token or secrets.token_urlsafe(32)
    web_session_factory = web_session_factory or _default_web_session
    # httpx logs every request URL at INFO; web URLs of secret chats must never reach a log
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(data_dir, 0o700)  # normal chats are plaintext: keep other local users out
    store = NormalStore(data_dir / "chats.db")
    vault = Vault(data_dir / "vault.bin", kdf=kdf)
    throttle = Throttle(clock=clock)
    session = {"token": None}
    unlock_lock = asyncio.Lock()  # one unlock attempt at a time, so the throttle can't be raced
    approvals: dict[str, tuple[asyncio.Future, str, bool]] = {}  # id -> (future, chat_id, secret)
    model_turn = asyncio.Lock()  # llama-server has one slot; a request queued there would hit the read timeout

    @contextlib.asynccontextmanager
    async def model_slot(secret: bool):
        async with model_turn:
            if secret and not vault.is_unlocked:
                raise VaultLocked()  # locked while waiting: the model must not see it any more
            yield

    async def in_turn(secret: bool, messages: list[dict], **options):
        async with model_slot(secret), contextlib.aclosing(llm(messages, **options)) as events:
            async for ev in events:
                yield ev

    async def summarize(secret: bool, *args, **options) -> str:
        async with model_slot(secret):
            return await summarizer(*args, **options)

    running: dict[tuple[bool, str], set[asyncio.Task]] = {}  # (secret, chat_id) -> replies being written

    def end_secret_replies() -> None:
        """Lock: stop every secret reply, also one that waits for the model or for an approval (thread-safe)."""
        for (secret, _), tasks in list(running.items()):
            for task in list(tasks) if secret else ():
                task.get_loop().call_soon_threadsafe(task.cancel)
        for aid, (fut, _, secret) in list(approvals.items()):
            if secret:
                approvals.pop(aid, None)
                fut.get_loop().call_soon_threadsafe(
                    lambda f=fut: f.done() or f.set_result({"allow": False, "query": None}))

    def end_session() -> None:
        vault.lock()
        session["token"] = None
        end_secret_replies()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            end_session()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.vault = vault
    app.state.app_token = app_token
    app.state.approvals = approvals

    @app.middleware("http")
    async def body_limit(request: Request, call_next):
        # Refuse oversized bodies up front. Browsers always send Content-Length for fetch() bodies,
        # so a chunked upload (no length) is refused rather than read without a bound.
        length = request.headers.get("content-length")
        if length is None and "transfer-encoding" in request.headers:
            return JSONResponse({"error": "length_required"}, status_code=411)
        limit = MAX_RESTORE_BYTES if request.url.path == RESTORE_PATH else MAX_REQUEST_BYTES
        if length is not None and (not length.isdigit() or int(length) > limit):
            return JSONResponse({"error": "too_large"}, status_code=413)
        return await call_next(request)

    @app.middleware("http")
    async def require_app_token(request: Request, call_next):
        # Loopback is reachable by every local user and process; only the page this launch opened
        # knows the token. The page and its static files stay public: <script>/<link> can't send headers.
        if request.url.path.startswith("/api/"):
            sent = request.headers.get("x-app-token", "")
            if not secrets.compare_digest(sent.encode(), app_token.encode()):
                return JSONResponse({"error": "app_token"}, status_code=401)
        return await call_next(request)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # Block cross-site requests from other web pages (CSRF). Browsers send
        # Sec-Fetch-Site / Origin; non-browser local clients send neither.
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            site = request.headers.get("sec-fetch-site")
            origin = request.headers.get("origin")
            host = request.headers.get("host", "")
            if (site and site not in ("same-origin", "none")) or (
                origin and origin.split("://", 1)[-1] != host
            ):
                return JSONResponse({"error": "cross_site"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")  # added after the others so their refusals get the headers too
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.update(SECURITY_HEADERS)
        return resp

    # Added last so it runs first: rejects DNS-rebinding requests with a foreign Host.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))

    @app.exception_handler(VaultLocked)
    async def vault_locked(request: Request, exc: VaultLocked):
        # the vault auto-locked between the token check and the read
        session["token"] = None
        return JSONResponse({"detail": "locked"}, status_code=401)

    def require_token(x_vault_token: str | None = Header(default=None)) -> None:
        if not vault.is_unlocked:
            session["token"] = None
        token = session["token"]
        if token is None or x_vault_token is None or not secrets.compare_digest(x_vault_token, token):
            raise HTTPException(401, "locked")

    def open_session() -> dict:
        session["token"] = secrets.token_urlsafe(32)
        return {"token": session["token"]}

    token_cache: dict[bytes, int] = {}  # sha256(text) -> tokens; hashes only, never text

    async def count_text(text: str) -> int:
        key = hashlib.sha256(text.encode()).digest()
        if key not in token_cache:
            if len(token_cache) > 5000:
                token_cache.clear()
            token_cache[key] = await counter(text)
        return token_cache[key]

    async def count_message(m: dict) -> int:
        images = sum(a["kind"] == "image" for a in m.get("attachments", []))
        return await count_text(context.message_text(m)) + images * context.IMAGE_TOKENS

    async def web_turn(messages: list[dict], chat_id: str, mode: str, secret: bool, allowed: set[str],
                       ft: files.FileTools | None, outside: str | None, model: Callable, trace: dict):
        """Run the agent loop; yields SSE strings, then ("final", dict) as the last item.
        The loop runs in a task so approval requests can be streamed while it waits.
        Mode "off" runs only the file tools: no web session, nothing touches Tor."""
        q: asyncio.Queue = asyncio.Queue()
        web = trace["session"] = web_session_factory(chat_id, allowed) if mode != "off" else None
        timed_out = False  # nobody answered: deny the rest of this answer without waiting again

        async def approve(req: dict) -> dict:
            nonlocal timed_out
            if timed_out:
                return {"allow": False, "query": None}
            aid = secrets.token_urlsafe(16)
            fut = asyncio.get_running_loop().create_future()
            approvals[aid] = (fut, chat_id, secret)
            await q.put(("sse", _sse("approval", {"id": aid, **req})))
            try:
                verdict = await asyncio.wait_for(fut, APPROVAL_TIMEOUT)
            except asyncio.TimeoutError:
                timed_out = True
                verdict = {"allow": False, "query": None}
            finally:
                approvals.pop(aid, None)
            await q.put(("sse", _sse("approval_done", {"id": aid})))
            if secret and not vault.is_unlocked:
                raise VaultLocked()  # locked while waiting: stop the turn, touch nothing more
            return verdict

        async def pump():
            try:
                async for kind, val in agent.run_turn(
                    messages, llm=model, session=web, mode=mode, approve=approve,
                    count=count_text, budget=context_budget, files=ft, outside=outside, trace=trace,
                    max_rounds=6 if mode != "off" else FILE_MAX_ROUNDS,
                ):
                    if secret and not vault.is_unlocked:
                        raise VaultLocked()  # locked mid-turn: no further rounds or fetches
                    if kind == "content":
                        trace["text"].append(val)
                    await q.put(("final", val) if kind == "final" else ("sse", _sse(kind, val)))
            except Exception as e:  # handed to the stream, which re-raises it
                await q.put(("raise", e))

        task = asyncio.create_task(pump())
        try:
            while True:
                kind, val = await q.get()
                if kind == "raise":
                    raise val
                yield val if kind == "sse" else ("final", val)
                if kind == "final":
                    return
        finally:
            with anyio.CancelScope(shield=True):  # client disconnect must not skip the cleanup
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                client = getattr(web, "client", None)
                if client is not None:
                    await client.aclose()

    async def mark_parts(texts: list[dict]) -> None:
        """Text attachments too big to send inline are read in parts; refuse what needs too many."""
        tok = await files.text_tokens(texts, count_text)
        for a in texts:
            a.pop("read", None)
        if tok <= files.INLINE_TOKENS:
            return
        n = len(await files.split_parts(texts, count_text))
        if n > files.MAX_PARTS:
            raise HTTPException(400, f"These files need {n} parts to read; the limit is {files.MAX_PARTS}. Remove some files.")
        for a in texts:
            a["read"] = "parts"

    async def read_pass(st, chat_id: str, user: dict, secret: bool):
        """Notes on each part of the user's big files; saved only when every part is done."""
        texts = [a for a in user.get("attachments") or [] if a["kind"] == "text"]
        parts = await files.split_parts(texts, count_text)
        names = [a["name"] for a in texts]
        notes = []
        for k, part in enumerate(parts, 1):
            if secret and not vault.is_unlocked:
                raise VaultLocked()
            yield _sse("status", f"Reading part {k} of {len(parts)}…")
            notes.append(await summarize(secret, files.notes_prompt(part, k, len(parts), names), max_tokens=files.NOTE_TOKENS))
        if secret and not vault.is_unlocked:
            raise VaultLocked()
        await asyncio.to_thread(st.save_notes, chat_id, user["id"], notes)

    def pinned_notes(history: list[dict], notes: dict[str, list[str]]) -> str | None:
        """Pinned text for the newest user turn with notes; back-to-back user messages
        (one turn once merged) pin all their notes together."""
        i = next((i for i in range(len(history) - 1, -1, -1) if history[i].get("id") in notes), None)
        if i is None:
            return None
        lo = hi = i
        while lo > 0 and history[lo - 1]["role"] == "user":
            lo -= 1
        while hi + 1 < len(history) and history[hi + 1]["role"] == "user":
            hi += 1
        run = [m for m in history[lo:hi + 1] if m.get("id") in notes]
        return files.pinned_text([a for m in run for a in m.get("attachments") or [] if a["kind"] == "text"],
                                 [t for m in run for t in notes[m["id"]]])

    async def standing_instructions(secret: bool) -> str:
        own = [await asyncio.to_thread(store.instructions)]
        if secret:
            own.append((await asyncio.to_thread(vault.settings))["instructions"])
        text = "\n\n".join(t for t in own if t)
        return f"The user's standing instructions:\n{text}" if text else ""

    def reply_stream(
        st, chat_id: str, save: Callable[..., None], history: list[dict], mode: str = "off", secret: bool = False,
        thinking: bool = True,
    ) -> StreamingResponse:
        # what this reply has produced so far; a reply that is cut off is saved from here
        trace: dict = {"text": [], "steps": [], "sources": [], "session": None, "saved": False}
        model = functools.partial(in_turn, secret, **({} if thinking else {"thinking": False}))

        def finish(text: str, extra: dict | None = None) -> None:
            meta = dict(extra or {})
            if trace["steps"]:
                meta["web"] = {"steps": trace["steps"], "sources": trace["sources"]}
                meta["urls"] = sorted(getattr(trace["session"], "new_urls", ()))
            save(text, meta or None)
            trace["saved"] = True

        def keep_partial(why: str) -> None:
            text = "".join(trace["text"])
            if trace["saved"] or not text.strip():
                return
            try:
                finish(text, {"partial": why})
            except (VaultLocked, KeyError):
                pass  # locked or deleted meanwhile: there is nowhere to keep it
            except Exception as e:
                log.warning("could not keep a partial reply (%s)", type(e).__name__)

        async def turn():
            if model_turn.locked():
                yield _sse("status", "Waiting for the reply in another chat…")
            notes = await asyncio.to_thread(st.notes, chat_id)
            # every user message of the turn being answered (after the last reply): a failed
            # pass on an earlier one is read again here, not left unread
            tail = len(history)
            while tail > 0 and history[tail - 1]["role"] == "user":
                tail -= 1
            unread = [m for m in history[tail:] if m["id"] not in notes
                      and any(a.get("read") == "parts" for a in m.get("attachments") or [])]
            for m in unread:
                async for ev in read_pass(st, chat_id, m, secret):
                    yield ev
            if unread:
                notes = await asyncio.to_thread(st.notes, chat_id)
            pin = pinned_notes(history, notes)
            rules = await standing_instructions(secret)
            ft = files.FileTools.from_history(history)
            budget = context_budget
            for text in (pin, rules):
                budget -= await count_text(text) + context.MSG_OVERHEAD if text else 0
            budget -= files.OPEN_FILE_RESERVE if ft else 0
            plan = await context.plan(
                _alternating(history), count=count_message, budget=budget, summaries=st.summaries(chat_id)
            )
            if plan.needs_summary:
                yield _sse("status", "Summarizing earlier messages…")
                prev, rest = plan.needs_summary
                try:
                    text = await summarize(secret, context.summary_prompt(prev, rest), max_tokens=SUMMARY_MAX_TOKENS)
                except LLMError:
                    log.warning("could not summarize older messages; sending recent ones only")
                    text = ""
                if text and plan.dropped[-1].get("id"):
                    st.save_summary(chat_id, plan.dropped[-1]["id"], text)
                    plan.summary = text
            if plan.dropped or plan.images_hidden:
                yield _sse("context", {
                    "first_kept_id": plan.first_kept_id if plan.dropped else None,
                    "dropped": len(plan.dropped),
                    "images_hidden": plan.images_hidden,
                    "summarized": bool(plan.dropped and plan.summary),
                })
            msgs = plan.final_messages()
            for text in (pin, rules):
                if text:
                    msgs = files.with_system(msgs, text)
            note = now_text()
            if note:
                msgs = with_now(msgs, note)
            turn_mode = mode
            if turn_mode != "off" and not await tor_check():  # never fall back to a direct fetch
                yield _sse("web", TOR_DOWN)
                trace["steps"].append(dict(TOR_DOWN))
                turn_mode = "off"
            if turn_mode == "off" and ft is None:
                async with contextlib.aclosing(model(msgs)) as events:
                    async for kind, text in events:
                        if secret and not vault.is_unlocked:
                            raise VaultLocked()
                        if kind == "content":
                            trace["text"].append(text)
                        yield _sse(kind, text)
                finish("".join(trace["text"]))
                return
            final = None
            async with contextlib.aclosing(web_turn(
                msgs, chat_id, turn_mode, secret, allowed_urls(history), ft, outside_text(history), model, trace
            )) as events:
                async for item in events:
                    if isinstance(item, tuple):
                        final = item[1]
                    else:
                        yield item
            content = final["content"]
            if not content.strip():
                content = NO_ANSWER
                yield _sse("content", NO_ANSWER)
            finish(content)

        async def gen():
            """Runs the turn in its own task, so Stop can end it at any point: waiting for the model,
            reading files, or waiting for an approval. Whatever was written by then is kept."""
            q: asyncio.Queue = asyncio.Queue()

            async def pump():
                try:
                    async with contextlib.aclosing(turn()) as events:
                        async for ev in events:
                            q.put_nowait(("sse", ev))
                    q.put_nowait(("end", None))
                except Exception as e:
                    q.put_nowait(("error", e))

            task = asyncio.create_task(pump())
            task.add_done_callback(lambda t: t.cancelled() and q.put_nowait(("stopped", None)))
            key = (secret, chat_id)
            running.setdefault(key, set()).add(task)
            try:
                while True:
                    kind, val = await q.get()
                    if kind == "sse":
                        yield val
                        continue
                    if kind == "stopped" and secret and not vault.is_unlocked:
                        kind, val = "error", VaultLocked()  # ended by the lock, not by the Stop button
                    if kind == "error":
                        keep_partial("error")
                        if isinstance(val, LLMError):
                            reason = str(val)
                        elif isinstance(val, VaultLocked):
                            reason = "vault locked"
                        else:
                            # exception text could hold secret-chat URLs or queries: class name only, never the message
                            log.warning("reply failed (%s)", type(val).__name__)
                            reason = "something went wrong"
                        yield _sse("error", reason)
                    else:
                        if kind == "stopped":
                            keep_partial("stopped")
                        yield _sse("done", True)
                    return
            finally:
                running[key].discard(task)
                if not running[key]:
                    del running[key]
                if not task.done():  # the page was closed or reloaded
                    with anyio.CancelScope(shield=True):
                        task.cancel()
                        await asyncio.wait({task})
                    keep_partial("stopped")

        return StreamingResponse(gen(), media_type="text/event-stream")

    # --- pages ---

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # --- vault ---

    @app.get("/api/vault")
    def vault_status():
        return {"exists": vault.exists(), "unlocked": vault.is_unlocked}

    @app.post("/api/vault/create")
    def vault_create(body: Password):
        try:
            vault.create(body.password)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return open_session()

    @app.post("/api/vault/unlock")
    async def vault_unlock(body: Password):
        async with unlock_lock:
            wait = throttle.retry_after()
            if wait > 0:
                return JSONResponse({"retry_after": round(wait, 1)}, status_code=429)
            if not vault.exists():
                raise HTTPException(404)
            try:
                await asyncio.to_thread(vault.unlock, body.password)
            except WrongPassword:
                throttle.fail()
                return JSONResponse({"error": "wrong_password"}, status_code=401)
            throttle.success()
        if not await slots_check():
            log.warning("llama-server /slots endpoint is enabled; it can expose prompt text")
        return open_session()

    @app.post("/api/vault/lock")
    def vault_lock():
        end_session()
        return {"ok": True}

    @app.get("/api/vault/backup", dependencies=[Depends(require_token)])
    def vault_backup():
        return Response(vault.backup(), media_type="application/octet-stream")

    @app.post(RESTORE_PATH)
    async def vault_restore(request: Request, replace: bool = False):
        """Body: password length (4 bytes, big-endian), password, backup file. Raw bytes, because a vault
        with photos is too big for base64 JSON. Replacing needs no vault password, like wipe: it reveals nothing."""
        body = await request.body()
        n = int.from_bytes(body[:4])
        try:
            password, blob = body[4:4 + n].decode(), body[4 + n:]
        except UnicodeDecodeError:
            password, blob = "", b""
        if not looks_like_vault(blob):
            raise HTTPException(400, "This file isn't a Private Chat backup.")
        async with unlock_lock:
            if vault.exists() and not replace:
                raise HTTPException(409, "a vault already exists")
            try:
                await asyncio.to_thread(vault.restore, password, blob)
            except WrongPassword:
                return JSONResponse({"error": "wrong_password"}, status_code=401)
            end_secret_replies()
            throttle.success()
            return open_session()

    @app.post("/api/vault/password", dependencies=[Depends(require_token)])
    async def vault_password(body: PasswordChange):
        async with unlock_lock:  # a wrong current password counts like a wrong unlock
            wait = throttle.retry_after()
            if wait > 0:
                return JSONResponse({"retry_after": round(wait, 1)}, status_code=429)
            try:
                await asyncio.to_thread(vault.change_password, body.old, body.new)
            except WrongPassword:
                throttle.fail()
                return JSONResponse({"error": "wrong_password"}, status_code=403)  # 401 would mean "locked"
            except ValueError as e:
                raise HTTPException(400, str(e)) from None
            throttle.success()
        return {"ok": True}

    @app.post("/api/vault/wipe")
    async def vault_wipe(body: WipeConfirm):
        # No password: this is also the "forgot password" way out. Deleting can't reveal anything.
        if body.confirm != "WIPE":
            raise HTTPException(400, "type WIPE to confirm")
        async with unlock_lock:
            end_session()
            await asyncio.to_thread(vault.destroy)
            throttle.success()
        return {"ok": True}

    # --- settings ---

    def checked(fn: Callable, *args):
        try:
            return fn(*args)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/settings")
    def get_settings():
        return {"instructions": store.instructions()}

    @app.put("/api/settings")
    def put_settings(body: Instructions):
        return {"instructions": checked(store.set_instructions, body.instructions)}

    @app.get("/api/secret/settings", dependencies=[Depends(require_token)])
    def get_secret_settings():
        return vault.settings()

    @app.put("/api/secret/settings", dependencies=[Depends(require_token)])
    def put_secret_settings(body: SecretSettings):
        return checked(vault.save_settings, body.instructions)

    # --- chats (same routes for normal and secret; secret ones need the vault token) ---

    def add_chat_routes(prefix: str, get_store: Callable, deps: list, secret: bool) -> None:
        def found(value):
            if value is None:
                raise HTTPException(404)
            return value

        def change(chat_id: str, method: str, value):
            st = get_store()
            try:
                checked(getattr(st, method), chat_id, value)
            except KeyError:
                raise HTTPException(404) from None
            return found(st.get_chat(chat_id))

        @app.get(prefix, dependencies=deps)
        def list_chats():
            return get_store().list_chats()

        @app.post(prefix, dependencies=deps)
        def create_chat(body: Title):
            return checked(get_store().create_chat, body.title, body.web_mode, body.thinking)

        @app.post(prefix + "/search", dependencies=deps)
        def search(body: Search):  # POST: the words searched for stay out of URLs
            return get_store().search(body.q)

        @app.put(prefix + "/{chat_id}/web", dependencies=deps)
        def set_web_mode(chat_id: str, body: WebMode):
            return change(chat_id, "set_web_mode", body.mode)

        @app.put(prefix + "/{chat_id}/thinking", dependencies=deps)
        def set_thinking(chat_id: str, body: Thinking):
            return change(chat_id, "set_thinking", body.on)

        @app.put(prefix + "/{chat_id}/title", dependencies=deps)
        def rename(chat_id: str, body: NewTitle):
            return change(chat_id, "rename", body.title)

        @app.post(prefix + "/{chat_id}/stop", dependencies=deps)
        async def stop(chat_id: str):  # async: tasks are cancelled on their own loop
            tasks = running.get((secret, chat_id), ())
            for t in tasks:
                t.cancel()
            return {"stopped": bool(tasks)}

        @app.get(prefix + "/{chat_id}", dependencies=deps)
        def get_chat(chat_id: str):
            return found(get_store().get_chat(chat_id))

        @app.delete(prefix + "/{chat_id}", dependencies=deps)
        def delete_chat(chat_id: str):
            found(get_store().delete_chat(chat_id) or None)
            return {"ok": True}

        def stream_reply(st, chat_id: str, user_id: str) -> StreamingResponse:  # sync: callers thread it
            history = st.history(chat_id, user_id)
            chat = found(st.get_chat(chat_id))
            return reply_stream(
                st, chat_id,
                lambda text, meta=None: st.append_message(chat_id, "assistant", text, parent=user_id, meta=meta),
                history, chat["web_mode"], secret, chat["thinking"],
            )

        @app.post(prefix + "/{chat_id}/messages", dependencies=deps)
        async def send(chat_id: str, body: Message):
            st = get_store()
            run = asyncio.to_thread  # store calls stay off the event loop (vault writes re-encrypt + fsync)
            atts = await run(_prepare, body, allow_empty=body.edit_of is not None)
            texts = lambda: [a for a in atts if a["kind"] == "text"]
            try:
                found(await run(st.get_chat, chat_id))  # 404 before any token counting
                if body.edit_of is None:
                    await mark_parts(texts())
                    user_id = await run(st.append_message, chat_id, "user", body.content, atts)
                else:
                    orig = found(await run(st.get_message, chat_id, body.edit_of))
                    if orig["role"] != "user":
                        raise HTTPException(400, "only your own messages can be edited")
                    new_text = bool(texts())
                    atts = (orig.get("attachments") or []) + atts
                    if not body.content.strip() and not atts:
                        raise HTTPException(400, "empty message")
                    await mark_parts(texts())
                    user_id = await run(st.append_message, chat_id, "user", body.content, atts, parent=orig["parent"])
                    old = None if new_text else (await run(st.notes, chat_id)).get(orig["id"])
                    if old:  # same files: keep the notes; new text files mean they are read again
                        await run(st.save_notes, chat_id, user_id, old)
                return await run(stream_reply, st, chat_id, user_id)
            except KeyError:
                raise HTTPException(404) from None

        @app.post(prefix + "/{chat_id}/regenerate", dependencies=deps)
        def regenerate(chat_id: str, body: Regenerate):
            st = get_store()
            try:
                msg = found(st.get_message(chat_id, body.parent))
            except KeyError:
                raise HTTPException(404) from None
            if msg["role"] != "user":
                raise HTTPException(400, "regenerate needs the user message the reply answers")
            return stream_reply(st, chat_id, msg["id"])

        @app.post(prefix + "/{chat_id}/switch", dependencies=deps)
        def switch(chat_id: str, body: Switch):
            st = get_store()
            try:
                st.switch(chat_id, body.message_id)
            except KeyError:
                raise HTTPException(404) from None
            return st.get_chat(chat_id)

    add_chat_routes("/api/chats", lambda: store, [], secret=False)
    add_chat_routes("/api/secret/chats", lambda: vault, [Depends(require_token)], secret=True)

    @app.post("/api/web/approve")
    async def web_approve(body: Approval, x_vault_token: str | None = Header(default=None)):
        entry = approvals.get(body.id)
        if entry is None:
            raise HTTPException(404)
        fut, _, secret = entry
        if secret:
            require_token(x_vault_token)
        approvals.pop(body.id, None)
        if not fut.done():
            fut.set_result({"allow": body.allow, "query": body.query})
        return {"ok": True}

    return app
