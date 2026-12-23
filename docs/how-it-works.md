# How it works

- **Normal chats:** `data/chats.db` (SQLite). Not encrypted, by design. Deleting a chat overwrites its text
  in the file (`secure_delete`); the first start after an update also erases what older versions left behind.
  Copies in freed disk blocks or backups can still survive.
- **Secret chats:** `data/vault.bin`, a single file. The password is stretched with
  **Argon2id** (3 passes, 64 MiB, 4 lanes, random 16-byte salt), giving a 256-bit
  key. The key encrypts the whole vault with **AES-256-GCM**, using a fresh nonce
  on every save. A wrong password simply fails decryption. No password hash is stored.
- **Opening the vault:** click 🔒 Secret chats and enter the password in its own
  box, never the chat box. The first time, you create the password (at least 12
  characters, entered twice).
- **Attachments (📎, drag-and-drop, or paste):** up to 50 files per message (at most 5 images, 20 MB together).
  - **Images** (PNG, JPG, GIF, WebP; up to 10 MB) go to Gemma, which can see them.
    On a 4 GB GPU the image encoder runs on the CPU (`--no-mmproj-offload`), so a
    reply with an image takes ~20–40 s.
  - **PDFs and text/code files** (up to 5 MB) have their text extracted and added to
    the message. Small files go in whole.
  - **Big files are read in parts:** text over about 4,000 tokens is read in up
    to 5 parts, each condensed into notes (the first answer takes about 90 s
    per part on this machine, so 5 parts is about 7–8 minutes). A message that
    would need more than 5 parts is refused; remove some files. Follow-up questions reuse the notes, and Gemma can open
    the exact text of a file when it needs a detail. The page shows
    "📄 N files · ~K parts" while you attach.
  - The file type is checked from the file's contents, not its name, so other
    binaries are refused.
  - In secret chats, attachments are stored **inside the encrypted vault**. In
    normal chats they're stored unencrypted, like normal messages. In secret chats
    the notes stay in the vault too.
- **Editing and going back:** hover a message for its tools.
  - ✏️ **Edit** one of your messages: the chat continues from that point with your new text.
  - 🔄 **Regenerate** any reply for a fresh answer.
  - **‹ 1/2 ›** arrows switch between versions, so you can go back to the
    conversation as it was before an edit. Nothing is deleted.
  - 📋 **Copy** any message.
  - **■ Stop** ends a reply at any point. What was written so far is kept, also when a reply fails or the
    page is closed.
  - If a reply fails, a 🔄 **Retry** button appears.
  - Versions of secret chats are stored inside the encrypted vault too.
- **Long chats (context management):** Gemma reads about 16,000 tokens per reply,
  including its thinking and answer. Before each reply the app:
  - counts tokens exactly with llama-server's tokenizer;
  - re-sends images only from the last 2 user turns (older ones stay visible to you);
  - keeps the newest messages that fit, dropping the oldest first;
  - replaces the dropped part with a short summary, made once (thinking off) and
    stored with the chat, then extended as the chat grows. Secret chat summaries
    live inside the encrypted vault;
  - shows a dashed line where Gemma's view of the chat starts.
  If summarizing fails, it still answers from the recent messages.
- **Browser back / forward** moves between normal chats. Secret chats are kept
  out of the browser's history on purpose.
- **Drag and drop** works anywhere in the window.
- **Replies continue when you open another chat.** The chat list shows "writing…" or "needs your OK" next to
  them, and a web request waits up to 5 minutes for your answer. You can ask in up to 4 chats; Gemma writes
  the replies one after another.
- **Unsent text and files stay with their chat.** Locking the vault throws away unsent secret text, so it
  can't end up in a normal chat. Drafts live in the page's memory only.
- **Search** looks through chat names and the text of the version on screen. Secret chats are searched only
  while the vault is open.
- **🧠 Thinking**, per chat: on for better answers, off for quick ones.
- **Links in replies are never opened.** Clicking one copies its address, because opening it would load the
  site without Tor, and the address could carry text from your chat. Pictures in replies are not loaded either.
- **⚙ Settings:** instructions Gemma gets in every chat (stored unencrypted), extra instructions for secret
  chats only (stored in the vault), and the vault backup.
- **Wrong passwords:** after 5 wrong tries in a row, each new attempt waits longer
  (2 s, 4 s … up to 60 s).
- **Locking:** the 🔒 Lock button, reloading or closing the tab, opening the app in a second tab, or
  restarting the backend. **There is no idle timer:** an open vault stays open, also while the laptop sleeps,
  until one of these happens. The key exists only in backend memory while the vault is unlocked.
- **Leak hardening:**
  - Every response sends `Cache-Control: no-store`. The frontend uses no
    localStorage, sessionStorage, IndexedDB or cookies.
  - No access log, and message text is never logged. Core dumps are disabled.
  - The backend binds 127.0.0.1 and rejects requests with a foreign Host header,
    which blocks DNS rebinding.
  - It rejects cross-site write requests (CSRF).
  - **App key per launch:** every `/api` request needs a random key that changes each
    time `run.sh` starts the app, so other users and programs on the laptop can't read
    normal chats, lock or wipe the vault through the local port. `run.sh` hands the key to
    the backend in its environment and to Brave through a launch page readable only by you
    (in `$XDG_RUNTIME_DIR`, deleted when the app closes), never on a command line, where
    `ps` would show it. The page keeps the key in memory and in its address (`?k=…`, so a
    reload works); no cookies. The key ends up in Brave's history inside `profile/`, but it
    is useless after the next start. Pages that don't come from this launch (another tab,
    an old bookmark) say "no valid app key". Closing the window still locks the vault.
  - llama-server runs with `--no-slots`.
  - `run.sh` turns off Brave's password manager in the app profile, so the vault
    password is never offered for saving. It also refuses to start if port 3050
    is already taken by another program.

## Change password and wipe

- **🔑 Password** (vault unlocked): current password + new one twice. Every secret chat is
  re-encrypted under the new password with a fresh salt; the old file is replaced only after the
  new one is fully written. A wrong current password counts toward the unlock slow-down.
- **🗑 Wipe** (vault unlocked) or **Forgot password?** (on the unlock box): type `WIPE` to confirm.
  Deletes every secret chat: the vault file is overwritten with random bytes, then deleted.
  Normal chats are not touched. Afterwards you can create a new vault.
- Wipe needs no password, on purpose (forgot-password case). Someone with your laptop can
  therefore delete your secret chats, but still can't read them.
- **Old copies can survive, on any disk.** Every save writes a new file and swaps it in, so earlier
  versions of the vault sit in freed disk blocks (and in any backup) until overwritten. They stay
  encrypted, but under the password that was current then: changing the password does not retire
  them, and wipe only scrubs the latest copy. If an old password leaked, someone with a disk image
  or backup could still read the chats as they were back then.

## Backup and restore

- **Save backup** (⚙ Settings, vault open) downloads a copy of `vault.bin`. It is encrypted and opens with the
  password you had when you saved it, so an old backup keeps an old password. Keep it on another disk.
- **Restore backup** (on the unlock box) checks the file and its password first. If the laptop already has a
  vault, you must type `REPLACE`, and the current secret chats are gone.
- Normal chats are not in the backup. Copy `data/chats.db` for those (it isn't encrypted).

## llama-server settings

The app expects a 16,384-token context (`-c 16384`). Use **one slot** (`-np 1`) on a small GPU. The default of 4 slots kept four sliding-window KV caches and used about
600 MiB more GPU memory, which left ~370 MiB free on the 4 GB GPU and caused a CUDA
out-of-memory crash when something else (e.g. a browser) also used the GPU. With one
slot, simultaneous requests from other programs wait their turn; each extra slot
costs about 200 MiB.
