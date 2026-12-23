# Verification log

What was checked by hand, against the real model and real Tor, on the dates shown.

## Verification (2026-10-24)

- `uv run pytest` passes, including the end-to-end canary test: secret text,
  title and password never appear in `data/` or the logs.
- Manual run with the real Gemma model:
  - created a vault and a secret chat containing `ZEBRA-PLUM-4471`, then locked it;
  - after locking, the canary was gone from the page, and a wrong password showed
    "Wrong password";
  - browser storage was empty, and a reload came back locked;
  - `grep` for the canary and the password over the data dir, the app log and the
    llama-server log found nothing.
- llama-server `/slots` returns 501 (disabled).
- To check the dedicated browser profile yourself after a session (this includes
  Brave's session-restore files): `grep -rl '<a phrase from a secret chat>' profile/`.
  It should print nothing.

## Verification: web access (2026-10-27)

`uv run pytest` passes (network tests use fakes). Live end-to-end run through real
Tor, with the real Gemma model, on a test instance (port 3058, temporary data dir):

1. **Current events (Auto):** a news question ran a search and read
   `en.wikipedia.org/wiki/Artemis_program`; the answer listed it under Sources.
   (AP News answered 403 to Tor; Gemma said so and fell back to search snippets.)
2. **Exit IP:** Gemma read `check.torproject.org` ("Congratulations. This browser
   is configured to use Tor", IP `192.42.116.52`); a direct `curl` from the laptop
   showed the home IP (`IsTor: false`), a different address. (`/api/ip` returns JSON,
   which the reader refuses by design, so the HTML page was used.) During the fetch,
   `ss -tnp` showed the app connected only to `127.0.0.1` (8088, 9050). With
   `private-web-tor` stopped, the web step showed "Tor isn't running" and Gemma
   answered without the web.
   - **2b:** a second chat saw exit IP `192.42.116.43`. After two searches Tor's
     `circuit-status` showed circuits for SOCKS users `s2`, `s4`, `s5` and
     `chat-6245a96fee892cfa`.
   - **2c:** from a container on another Docker network, `private-web-tor` /
     `private-web-searxng` don't resolve and the host's `:9050` / `:8888` are unreachable.
3. **DNS:** with the backend under `strace -f -e connect`, a search plus page read
   produced only `connect()` calls to `127.0.0.1` (8088, 8888, 9050); none to
   port 53 or any other address.
4. **Link rule:** asked to build `https://example.com/private-canary-path` and open
   it, Gemma's `read_page` call was shown as "refused: link not allowed". (Hidden
   page instructions like `http://attacker/?q=secret` are covered by unit tests.)
5. **Modes:** Off: no web steps. Ask every time: one card per search; an edited
   query was the one actually searched. Ask once: one card for two searches.
   Auto: no cards. New normal chat = `ask_once`; new secret chat = `off`.
6. **Secret chat:** with Auto on, searched for a canary code word, read a page;
   after locking, `grep` for the canary, the page URL and phrases from the page text
   over the data dir, the app log, the llama-server log, `profile/` and the Tor and
   SearXNG container logs found nothing (normal-chat text was found in `chats.db`,
   so the grep works).
7. **`run.sh`** (browser replaced by a stub that exits after 20 s): with the stack
   down it started Tor + SearXNG and stopped them when the window closed; with the
   stack already up it left it running. A running llama-server was left alone.
8. **Reader view:** clicking a source opened the in-app reader with the stored text;
   the browser's network log and `performance` entries showed only `127.0.0.1:3058`
   requests and no `<img>` elements.

Also checked: `view_image` on the Wikimedia Commons picture of the day (Atakule tower)
reached Gemma's vision, which described the lattice dome, warm-lit observation deck
and blue sky correctly.
