# Private Chat

[![tests](https://github.com/Isuru-rana/private-chat/actions/workflows/tests.yml/badge.svg)](https://github.com/Isuru-rana/private-chat/actions/workflows/tests.yml)

A ChatGPT-style chat app that runs on your own laptop, with **normal chats** and a password-protected
**🔒 Secret chats** vault (like WhatsApp Locked chats). Anyone using the laptop can see the vault exists.
Without the password, they can't read what's inside.

![Private Chat window with an example chat](docs/screenshot.png)

- **Local model:** Gemma 4 26B on llama.cpp. No account, no cloud.
- **Encrypted vault:** Argon2id + AES-256-GCM, encrypted backup. Open until you lock it, reload, or close the window.
- **Files and pictures:** attach images, PDFs, text and code.
- **Anonymous web access:** optional search and reading through Tor, with your approval.
- **Everyday tools:** stop, edit, regenerate, versions, search, rename, your own instructions.

A test application, built for one laptop (Linux, RTX 3050 4 GB). Reviewed, not audited:
see [SECURITY_REVIEW.md](SECURITY_REVIEW.md).

## Requirements

- Linux, Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/).
- [llama.cpp](https://github.com/ggml-org/llama.cpp) `llama-server` on `127.0.0.1:8088` with a
  model that supports tool calling and vision (built and tested with Gemma 4 26B-A4B,
  Q4_K_M, plus its `mmproj` file). Example:
  ```bash
  llama-server -m gemma-4-26B-A4B-Q4_K_M.gguf --mmproj mmproj-gemma-4-26B-A4B.gguf \
    -c 16384 -np 1 -fa on --jinja --alias gemma4-26b --no-slots --host 127.0.0.1 --port 8088
  ```
  `run.sh` can start it for you: put that command in a `serve.sh` and point
  `PC_LLAMA_DIR` at its folder. If llama-server is already running, it's used as is.
- Docker with Compose, for web access (Tor + SearXNG in `web-stack/`). Optional: without
  it the app runs and web tools report "Tor isn't running".
- Brave (`brave-browser`), which `run.sh` opens in a clean app profile. Without it,
  run the backend alone and open the page in any browser.

## Run

```bash
./run.sh   # starts Gemma + Tor/SearXNG (if needed) + backend on 127.0.0.1:3050 + app window in a clean Brave profile
```

`run.sh` starts llama-server if it isn't running (about 30 s) and stops it again
when you close the app window or press Ctrl+C. If llama-server was already
running, it's left running. The private web stack (Tor + SearXNG, `web-stack/`) follows the same rule: started if needed, stopped on
exit only if `run.sh` started it. If the stack can't start, the app still runs and
web tools report "Tor isn't running".

Backend only: `uv run python -m privatechat`, then open the URL it prints
(`http://127.0.0.1:3050/?k=<key>`; a new key every start). Set `PC_APP_TOKEN` to choose the key
yourself. `PC_PORT` and `PC_DATA` change the port and the data folder.

## Threat model and known limits

Protects against a **passive reader** while the vault is **locked**: someone who
looks at the screen, copies `data/`, opens the database, or reads the logs or
browser profile.

It does **not** protect against:
- someone using the laptop while the vault is **open** (the text is on screen and in memory);
- someone who **modifies the app code** or installs a keylogger or browser
  extension, then waits for you to type the password;
- **swap**, if it isn't encrypted, which can hold pages of memory
  from while the vault was open. Python can't reliably wipe memory either;
  overwriting the key is best effort;
- a **weak password**: Argon2id slows guessing, but a short or common password
  can still be guessed from a copied `vault.bin`;
- a **forgotten password**: there is no recovery, and the secret chats are gone.

With web access, it also does **not** protect against the search engines reading
your queries, your ISP seeing that you use Tor, or timing correlation (see "What still
leaks" in [Web access](docs/web-access.md#what-still-leaks)). It does keep your IP away from sites
and engines, keeps secret-chat web data inside the vault, and stops Gemma from opening addresses it made up.

Also note:
- If you run llama-server on `0.0.0.0` (e.g. so other tools can reach it), others on
  your network can use the model, but they can't see your chats.
- The vault file's size grows with the amount of secret text.

## More

- [How it works](docs/how-it-works.md): storage, attachments, long chats, locking, password, wipe, backup, llama-server settings
- [Web access](docs/web-access.md): modes, link rule, Tor setup, what still leaks
- [Security review](SECURITY_REVIEW.md) and [verification log](docs/verification.md)

## Development

```bash
uv run pytest                                          # everything except the browser tests
uv run --with playwright playwright install chromium   # once
uv run --with playwright pytest                        # everything
```

Set `PC_CHROMIUM` to a Chromium binary to use that one instead of Playwright's.

## License

GPL-3.0-or-later. See `LICENSE`.
