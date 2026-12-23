// Private Chat frontend. Deliberately keeps nothing in browser storage:
// the vault token lives only in this variable and dies with the page.
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  token: null,          // vault session token, memory only
  vaultExists: false,
  current: null,        // { kind: "normal" | "secret", id: string | null }
  chat: null,           // the open chat as last loaded (messages on the visible path)
  contextInfo: {},      // chatId -> what Gemma could see on the last reply (memory only)
  replies: new Set(),   // replies being written: { cur, nodes, asking, cancel } (see replyIn)
  pending: [],          // attachments waiting to be sent: { name, mime, data (base64) }
  drafts: new Map(),    // unsent text and files of the other chats: "kind:id" -> { text, pending }
  newWebMode: null,     // web mode and thinking chosen for a chat that is not saved yet
  newThinking: true,
};

const WEB_MODES = [
  ["off", "Off"],
  ["ask_each", "Ask every time"],
  ["ask_once", "Ask once per answer"],
  ["auto", "Auto"],
];
const defaultWebMode = (kind) => (kind === "secret" ? "off" : "ask_once");

const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const MAX_FILES = 50;
const MAX_IMAGES = 5;
const MAX_TOTAL = 20 * 1024 * 1024;
const MAX_PARTS = 5;
const MAX_REPLIES = 4; // each holds a connection, and a browser opens only 6: Lock must always get one
const COLLAPSE_AFTER = 6; // more files than this show as one summary line
const MAX_IMAGE = 10 * 1024 * 1024;
const MAX_FILE = 5 * 1024 * 1024;

// ---------- API ----------

// Per-launch app token from the address (?k=...), memory only. run.sh opens the page with it;
// the backend refuses every /api request without it. It stays in the address so a reload works.
const APP_TOKEN = new URLSearchParams(location.search).get("k") || "";

function noAppToken() {
  document.body.replaceChildren();
  const p = document.createElement("p");
  p.className = "empty";
  p.textContent = "This address has no valid app key. Start the app with ./run.sh, or open the URL the backend printed.";
  document.body.append(p);
}

async function api(path, { method = "GET", body, raw, secret = false, signal } = {}) {
  const headers = { "Content-Type": raw ? "application/octet-stream" : "application/json", "X-App-Token": APP_TOKEN };
  if (secret) headers["X-Vault-Token"] = state.token || "";
  const resp = await fetch(path, { method, headers, body: raw || (body && JSON.stringify(body)), cache: "no-store", signal });
  if (resp.status === 401 && resp.headers.get("content-type")?.startsWith("application/json")) {
    const err = await resp.clone().json().catch(() => ({}));
    if (err.error === "app_token") {
      noAppToken();
      throw new Error("app_token");
    }
  }
  if (secret && resp.status === 401) {
    lockUI();
    throw new Error("locked");
  }
  return resp;
}

const base = (kind) => (kind === "secret" ? "/api/secret/chats" : "/api/chats");

// ---------- rendering ----------

// A lock can happen while a request is on its way: its answer must not be shown any more.
const stillOpen = (kind) => kind !== "secret" || Boolean(state.token);

const atBottom = () => {
  const m = $("messages");
  return m.scrollHeight - m.scrollTop - m.clientHeight < 60;
};
const toBottom = () => ($("messages").scrollTop = $("messages").scrollHeight);

function groupOf(ts) {
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
  if (ts >= startToday) return "Today";
  if (ts >= startToday - 7 * 86400) return "Previous 7 days";
  return "Older";
}

function iconButton(cls, label, title, onclick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = cls;
  b.textContent = label;
  b.title = title;
  b.setAttribute("aria-label", title);
  b.onclick = onclick;
  return b;
}

function chatItem(chat, kind) {
  const li = document.createElement("li");
  li.className = "chat-item";
  li.dataset.id = chat.id;
  const open = document.createElement("button");
  open.type = "button";
  open.className = "open";
  if (state.current?.kind === kind && state.current.id === chat.id) {
    li.classList.add("active");
    open.setAttribute("aria-current", "true");
  }
  const title = document.createElement("span");
  title.className = "title";
  title.textContent = chat.title;
  const mark = document.createElement("span");
  mark.className = "mark";
  open.append(title, mark);
  if (chat.snippet) {
    const snippet = document.createElement("span");
    snippet.className = "snippet";
    snippet.textContent = chat.snippet;
    open.append(snippet);
  }
  open.onclick = () => {
    if (narrow.matches) showSidebar(false);
    openChat(kind, chat.id);
  };
  const ren = iconButton("ren", "✏️", "Rename chat", () => startRename(li, chat, kind));
  const del = iconButton("del", "×", "Delete chat", async () => {
    if (!confirm(`Delete "${chat.title}"?`)) return;
    await api(`${base(kind)}/${chat.id}`, { method: "DELETE", secret: kind === "secret" });
    state.drafts.delete(`${kind}:${chat.id}`);
    if (state.current?.id === chat.id) {
      emptyComposer();
      newChat(kind);
    } else refreshLists();
  });
  li.append(open, ren, del);
  return li;
}

function startRename(li, chat, kind) {
  const input = document.createElement("input");
  input.className = "rename-input";
  input.value = chat.title;
  input.maxLength = 200;
  input.spellcheck = false;
  input.autocomplete = "off";
  input.setAttribute("aria-label", "Chat name");
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const title = input.value.trim();
    input.remove();
    if (save && title && title !== chat.title && stillOpen(kind)) {
      await api(`${base(kind)}/${chat.id}/title`, { method: "PUT", body: { title }, secret: kind === "secret" }).catch(() => {});
    }
    await refreshLists();
    document.querySelector(`.chat-item[data-id="${chat.id}"] .open`)?.focus();
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") finish(true);
    else if (e.key === "Escape") finish(false);
  });
  input.addEventListener("blur", () => finish(true));
  li.replaceChildren(input);
  input.focus();
  input.select();
}

let listRun = 0; // only the newest refresh may draw: an older one could bring back secret titles after a lock

async function loadChats(kind, query) {
  const path = base(kind) + (query ? "/search" : "");
  const resp = await api(path, { method: query ? "POST" : "GET", body: query ? { q: query } : undefined, secret: kind === "secret" });
  return resp.json();
}

async function refreshLists() {
  const run = ++listRun;
  const query = $("search").value.trim();
  const normal = await loadChats("normal", query);
  const secret = state.token ? await loadChats("secret", query).catch(() => []) : []; // locked meanwhile: none
  if (run !== listRun || document.querySelector(".rename-input")) return;
  const focused = document.activeElement?.closest(".chat-item")?.dataset.id;

  const nav = $("normal-list");
  nav.replaceChildren();
  let group = null;
  let ul = null;
  for (const chat of normal) {
    const g = query ? "Found" : groupOf(chat.updated);
    if (g !== group) {
      group = g;
      const label = document.createElement("div");
      label.className = "group-label";
      label.textContent = g;
      ul = document.createElement("ul");
      ul.className = "chat-list";
      nav.append(label, ul);
    }
    ul.append(chatItem(chat, "normal"));
  }
  if (query && !normal.length && !secret.length) {
    const none = document.createElement("div");
    none.className = "no-chats";
    none.textContent = "No chats found";
    nav.append(none);
  }
  $("secret-list").replaceChildren(...(state.token ? secret.map((c) => chatItem(c, "secret")) : []));
  showReplies();
  if (focused) document.querySelector(`.chat-item[data-id="${focused}"] .open`)?.focus();
}

function setUnlockedUI(on) {
  $("secret-entry").hidden = on;
  $("secret-section").hidden = !on;
  $("lock-btn").hidden = !on;
  $("pw-change-btn").hidden = !on;
  $("wipe-btn").hidden = !on;
}

function updateModeLabel() {
  $("mode-label").textContent = state.current && state.current.kind === "secret" ? "secret chat" : "";
}

function clearMessages() {
  $("messages").replaceChildren($("empty") || emptyEl());
  $("empty").hidden = false;
}

function emptyEl() {
  const d = document.createElement("div");
  d.id = "empty";
  d.className = "empty";
  d.textContent = "What can I help with?";
  return d;
}

function attachmentChip(att, onRemove) {
  const chip = document.createElement("div");
  chip.className = "chip";
  if (IMAGE_TYPES.includes(att.mime) && att.data) {
    const img = document.createElement("img");
    img.alt = att.name;
    img.src = `data:${att.mime};base64,${att.data}`;
    chip.append(img);
  } else {
    const icon = document.createElement("span");
    icon.className = "icon";
    icon.textContent = "📄";
    chip.append(icon);
  }
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = att.name + (att.read === "parts" ? " (read in parts)" : att.truncated ? " (cut short)" : "");
  name.title = att.name;
  chip.append(name);
  if (onRemove) {
    const x = document.createElement("button");
    x.type = "button";
    x.className = "x";
    x.textContent = "×";
    x.title = "Remove";
    x.onclick = onRemove;
    chip.append(x);
  }
  return chip;
}

function addMessage(role, content, attachments = []) {
  $("empty").hidden = true;
  if (attachments.length) {
    const box = document.createElement("div");
    box.className = "msg-atts";
    const files = attachments.filter((a) => a.kind !== "image");
    const collapse = files.length > COLLAPSE_AFTER;
    const list = document.createElement("div");
    list.className = "msg-atts";
    list.hidden = collapse;
    for (const att of attachments) {
      if (att.kind === "image") {
        const img = document.createElement("img");
        img.alt = att.name;
        img.src = `data:${att.mime};base64,${att.data}`;
        box.append(img);
      } else {
        (collapse ? list : box).append(attachmentChip(att));
      }
    }
    if (collapse) {
      const sum = summaryButton(`📄 ${files.length} files`, () => {
        list.hidden = !list.hidden;
      });
      box.append(sum);
      box.append(list);
    }
    $("messages").append(box);
  }
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  if (role === "user") div.textContent = content;
  else div.innerHTML = renderMarkdown(content);
  if (role === "user" && !content) div.hidden = true;
  $("messages").append(div);
  return div;
}

// ---------- attachments ----------

function showAttachError(msg) {
  $("attach-error").textContent = msg;
}

function estimateParts(pending) {
  // text/code only; PDFs are sized by the server after extraction
  const bytes = pending
    .filter((a) => !IMAGE_TYPES.includes(a.mime) && a.mime !== "application/pdf")
    .reduce((n, a) => n + (a.size || 0), 0);
  const tokens = bytes / 3.5;
  return tokens <= 4000 ? 0 : Math.ceil(tokens / 10000);
}

function summaryButton(text, onClick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "files-summary";
  b.textContent = text;
  b.onclick = onClick;
  return b;
}

let chipsExpanded = false;

function renderChips() {
  const box = $("chips");
  const n = state.pending.length;
  const parts = estimateParts(state.pending);
  const tooBig = parts > MAX_PARTS;
  const chips = state.pending.map((att, i) =>
    attachmentChip(att, () => {
      state.pending.splice(i, 1);
      renderChips();
    }),
  );
  const hint = document.createElement("div");
  hint.className = "files-summary" + (tooBig ? " too-big" : "");
  hint.textContent = tooBig ? `too big: ~${parts} parts (max ${MAX_PARTS})` : `~${parts} parts`;
  hint.hidden = parts === 0;
  if (n > COLLAPSE_AFTER) {
    const label = tooBig ? hint.textContent : `📄 ${n} files` + (parts ? ` · ~${parts} parts` : "");
    const sum = summaryButton(label, () => {
      chipsExpanded = !chipsExpanded;
      renderChips();
    });
    if (tooBig) sum.classList.add("too-big");
    box.replaceChildren(sum, ...(chipsExpanded ? chips : []));
  } else {
    chipsExpanded = false;
    box.replaceChildren(...chips, hint);
  }
  box.hidden = n === 0;
  syncSend();
}

function syncSend() {
  $("send").disabled = estimateParts(state.pending) > MAX_PARTS;
}

function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function addFiles(files) {
  showAttachError("");
  const pending = state.pending; // reading takes a moment: a file must not land in a chat opened meanwhile
  for (const file of files) {
    if (pending.length >= MAX_FILES) {
      showAttachError(`You can attach at most ${MAX_FILES} files.`);
      break;
    }
    const isImage = IMAGE_TYPES.includes(file.type);
    if (isImage && pending.filter((a) => IMAGE_TYPES.includes(a.mime)).length >= MAX_IMAGES) {
      showAttachError(`At most ${MAX_IMAGES} images per message.`);
      continue;
    }
    if (pending.reduce((n, a) => n + (a.size || 0), 0) + file.size > MAX_TOTAL) {
      showAttachError("Files together can be at most 20 MB.");
      break;
    }
    if (file.size > (isImage ? MAX_IMAGE : MAX_FILE)) {
      showAttachError(`${file.name} is too big (${isImage ? "images: 10 MB" : "files: 5 MB"} max).`);
      continue;
    }
    const name = file.name || (isImage ? "pasted-image.png" : "file");
    pending.push({ name, mime: file.type, size: file.size, data: await readAsBase64(file) });
  }
  if (state.pending === pending) renderChips();
}

// ---------- chats ----------

// Every chat has its own unsent text and files. They used to stay in the box when the chat changed, so a
// secret draft could be sent to a normal chat after a lock.
const draftKey = (cur) => `${cur.kind}:${cur.id || "new"}`;

function emptyComposer() {
  $("input").value = "";
  state.pending = [];
  renderChips();
  autosize();
}

// Every chat starts with a new text box, so Ctrl+Z can't bring back text typed in another chat.
function freshInput() {
  const old = $("input");
  const fresh = old.cloneNode(false);
  fresh.value = "";
  old.replaceWith(fresh);
  wireInput();
}

function putDraftAway() {
  const cur = state.current;
  if (!cur) return;
  const text = $("input").value;
  if (text || state.pending.length) state.drafts.set(draftKey(cur), { text, pending: state.pending });
  else state.drafts.delete(draftKey(cur));
}

function takeDraftOut() {
  const key = draftKey(state.current);
  const draft = state.drafts.get(key);
  state.drafts.delete(key);
  freshInput();
  $("input").value = draft?.text || "";
  state.pending = draft?.pending || [];
  showAttachError("");
  renderChips();
  autosize();
}

// A message that could not be sent goes back to the box of its own chat.
function giveBack(cur, text, uploads) {
  if (!stillOpen(cur.kind)) return;
  const key = draftKey(cur);
  const here = draftKey(state.current) === key;
  const typed = here ? { text: $("input").value, pending: state.pending } : state.drafts.get(key);
  const draft = {
    text: [text, typed?.text].filter(Boolean).join("\n"),
    pending: [...uploads, ...(typed?.pending || [])],
  };
  if (!here) return state.drafts.set(key, draft);
  $("input").value = draft.text;
  state.pending = draft.pending;
  renderChips();
  autosize();
}

// ---------- replies being written ----------

// Several chats can have a reply on the way. Each keeps its own page nodes and approval cards, so leaving
// a chat never answers, stops or loses anything: openChat puts them back.
// `cur` is the state.current the message was sent from. Its id is null until a new chat is saved.
const sameChat = (a, b) => a === b || Boolean(a && b && a.id && a.kind === b.kind && a.id === b.id);
const replyIn = (cur) => [...state.replies].find((r) => sameChat(r.cur, cur));

function startReply(cur) {
  if (state.replies.size >= MAX_REPLIES) {
    showAttachError(`${MAX_REPLIES} chats are waiting for a reply already. Send this when one is finished.`);
    return null;
  }
  const reply = { cur, nodes: null, asking: new Set(), cancel: new AbortController() };
  state.replies.add(reply);
  showReplies();
  return reply;
}

function endReply(reply) {
  state.replies.delete(reply);
  showReplies();
}

// Closes the connections as well, so the lock request never has to wait for a free one.
function endSecretReplies() {
  for (const reply of state.replies) {
    if (reply.cur.kind !== "secret") continue;
    reply.cancel.abort();
    for (const node of reply.nodes || []) node.replaceChildren(), node.remove();
    endReply(reply);
  }
}

// Send or Stop for the open chat, and a mark on every chat with a reply on the way.
function showReplies() {
  const here = replyIn(state.current);
  $("send").hidden = Boolean(here);
  $("stop").hidden = !here;
  $("stop").disabled = Boolean(here?.stopping);
  for (const li of document.querySelectorAll(".chat-item")) {
    const r = [...state.replies].find((x) => x.cur.id === li.dataset.id);
    const mark = li.querySelector(".mark");
    if (mark) mark.textContent = !r ? "" : r.asking.size ? "needs your OK" : "writing…";
  }
}

function newChat(kind = "normal", push = true) {
  putDraftAway();
  state.current = { kind, id: null };
  state.chat = null;
  state.newWebMode = defaultWebMode(kind);
  state.newThinking = true;
  takeDraftOut();
  clearMessages();
  updateModeLabel();
  updateChatButtons();
  refreshLists();
  if (push && kind === "normal") history.pushState({ kind: "normal", id: null }, "", "#");
  $("input").focus();
}

async function fetchChat(kind, id) {
  for (;;) {
    const before = replyIn({ kind, id })?.nodes;
    const resp = await api(`${base(kind)}/${id}`, { secret: kind === "secret" });
    if (!resp.ok) return null;
    const chat = await resp.json();
    // A message was saved or a reply finished meanwhile: this copy may lack it, so load it again.
    if (replyIn({ kind, id })?.nodes === before) return chat;
  }
}

async function openChat(kind, id, push = true) {
  const chat = await fetchChat(kind, id);
  if (!chat) {
    if (kind === "normal" && !push) newChat("normal", false);
    return refreshLists();
  }
  if (!stillOpen(kind)) return;
  putDraftAway();
  state.current = { kind, id };
  takeDraftOut();
  renderChat(chat);
  updateModeLabel();
  updateChatButtons();
  refreshLists();
  // Only normal chats go into the browser history: secret chat ids stay out of it.
  if (push && kind === "normal") history.pushState({ kind: "normal", id }, "", `#c/${id}`);
}

function toolButton(label, title, onclick) {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  b.title = title;
  b.onclick = onclick;
  return b;
}

function copyButton(text) {
  const b = toolButton("📋", "Copy", async () => {
    try {
      await navigator.clipboard.writeText(text);
      b.textContent = "✓";
    } catch {
      b.textContent = "✗";
    }
    setTimeout(() => (b.textContent = "📋"), 1200);
  });
  return b;
}

function versionNav(m) {
  const nav = document.createElement("span");
  nav.className = "versions";
  const go = (delta) => async () => {
    const target = m.sibling_ids[m.version - 1 + delta];
    if (!target || replyIn(state.current)) return;
    const { kind, id } = state.current;
    const resp = await api(`${base(kind)}/${id}/switch`, {
      method: "POST",
      body: { message_id: target },
      secret: kind === "secret",
    });
    if (!resp.ok) return;
    const chat = await resp.json();
    if (state.current.id === id) renderChat(chat);
  };
  const prev = toolButton("‹", "Previous version", go(-1));
  const next = toolButton("›", "Next version", go(1));
  prev.disabled = m.version <= 1;
  next.disabled = m.version >= m.versions;
  const label = document.createElement("span");
  label.textContent = `${m.version}/${m.versions}`;
  nav.append(prev, label, next);
  return nav;
}

function messageTools(m, index) {
  const tools = document.createElement("div");
  tools.className = `msg-tools ${m.role}`;
  if (m.versions > 1) tools.append(versionNav(m));
  if (m.role === "user") {
    tools.append(toolButton("✏️", "Edit", () => startEdit(index)));
  } else {
    tools.append(toolButton("🔄", "Regenerate", () => runTurn("regenerate", index)));
  }
  tools.append(copyButton(m.content));
  return tools;
}

function contextDivider(info) {
  const div = document.createElement("div");
  div.className = "context-divider";
  const parts = [];
  if (info.dropped) {
    parts.push(
      info.summarized
        ? "Gemma no longer sees the messages above. It works from a short summary of them."
        : "Gemma no longer sees the messages above.",
    );
  }
  if (info.images_hidden) parts.push("Older images aren't shown to Gemma anymore.");
  div.textContent = parts.join(" ");
  return div;
}

function renderMessages(messages) {
  clearMessages();
  const info = state.current && state.contextInfo[state.current.id];
  const cutId = info && (info.first_kept_id || (info.images_hidden ? messages[0]?.id : null));
  messages.forEach((m, i) => {
    if (cutId && m.id === cutId) $("messages").append(contextDivider(info));
    const el = addMessage(m.role, m.content, m.attachments || []);
    if (m.role === "assistant" && m.meta?.web) {
      if (m.meta.web.steps?.length) el.append(webPanel(m.meta.web.steps));
      if (m.meta.web.sources?.length) el.append(sourcesList(m.meta.web.sources));
    }
    if (m.role === "assistant" && m.meta?.partial) {
      const note = document.createElement("div");
      note.className = "partial-note";
      note.textContent = m.meta.partial === "stopped" ? "■ Stopped here" : "■ Cut off here by an error";
      el.append(note);
    }
    if (m.id) $("messages").append(messageTools(m, i));
  });
}

function renderChat(chat, errorText = null) {
  if (!stillOpen(state.current?.kind)) return;
  state.chat = chat;
  renderMessages(chat.messages);
  const index = chat.messages.length - 1;
  const last = chat.messages[index];
  const reply = replyIn(state.current);
  if (reply) {
    if (reply.nodes) $("messages").append(...reply.nodes); // back in a chat whose reply is still being written
  } else if (last && (last.role === "user" || errorText)) {
    // the reply failed, or never arrived
    const row = document.createElement("div");
    row.className = "msg error";
    row.textContent = errorText ? `Error: ${errorText}` : "No reply yet.";
    const again = () => runTurn(last.role === "user" ? "retry" : "regenerate", index);
    row.append(" ", toolButton("🔄 Retry", "Try the reply again", again));
    $("messages").append(row);
  }
  toBottom();
}

function startEdit(index) {
  if (replyIn(state.current)) return;
  const m = state.chat.messages[index];
  renderMessages(state.chat.messages.slice(0, index));
  if (m.attachments?.length) addMessage("user", "", m.attachments);
  const box = document.createElement("div");
  box.className = "edit-box";
  const area = document.createElement("textarea");
  area.value = m.content;
  area.spellcheck = false;
  area.setAttribute("autocomplete", "off");
  const row = document.createElement("div");
  row.className = "row";
  const cancel = toolButton("Cancel", "Keep the message as it was", () => renderChat(state.chat));
  cancel.className = "ghost";
  const save = toolButton("Send", "Send the edited message", () => runTurn("edit", index, area.value));
  row.append(cancel, save);
  box.append(area, row);
  $("messages").append(box);
  toBottom();
  area.focus();
  area.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      save.click();
    } else if (e.key === "Escape") cancel.click();
  });
}

// ---------- web access ----------

const hostOf = (u) => {
  try {
    return new URL(u).host;
  } catch {
    return u;
  }
};

function stepText(s) {
  if (s.kind === "file") return `Opened file: ${s.name}`;
  const what = s.kind === "search" ? s.query : s.url;
  if (!what) return s.kind === "search" ? "Web search" : "Web page";
  if (s.kind === "search") return `Searching: ${what}`;
  if (s.kind === "page") return `Reading: ${hostOf(what)} (${what})`;
  return `Looking at picture: ${what}`;
}

const STEP_STATUS = { running: "…", done: "", refused: " (refused)", error: " (failed)", denied: " (denied)" };

function stepLine(s) {
  const line = document.createElement("div");
  line.className = `web-step ${s.status}`;
  line.textContent = stepText(s) + (STEP_STATUS[s.status] ?? "") + (s.detail && s.status !== "done" ? ` - ${s.detail}` : "");
  return line;
}

function webPanel(steps) {
  const done = (kind) => steps.filter((s) => s.kind === kind && s.status === "done").length;
  const list = (...kinds) =>
    kinds
      .filter(([kind]) => done(kind))
      .map(([kind, one, many]) => `${done(kind)} ${done(kind) === 1 ? one : many}`)
      .join(", ");
  const det = document.createElement("details");
  det.className = "web-panel";
  const sum = document.createElement("summary");
  const web = steps.filter((s) => s.kind !== "file");
  const used = list(["search", "search", "searches"], ["page", "page", "pages"], ["image", "picture", "pictures"]);
  const opened = list(["file", "file", "files"]);
  const parts = [];
  if (used) parts.push(`🌐 Used the web: ${used}`);
  else if (web.length) parts.push(`🌐 Web not used: ${web[web.length - 1].detail || web[web.length - 1].status}`);
  if (opened) parts.push(`📄 Opened ${opened}`);
  sum.textContent = parts.join(" · ") || "📄 No file opened";
  det.append(sum);
  for (const s of steps) det.append(stepLine(s));
  return det;
}

function sourcesList(sources) {
  const box = document.createElement("div");
  box.className = "web-sources";
  const label = document.createElement("span");
  label.textContent = "Sources:";
  box.append(label);
  for (const src of sources) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "source-btn";
    b.textContent = src.title || hostOf(src.url);
    b.title = "Read the saved text";
    b.onclick = () => openReader(src);
    box.append(b);
  }
  return box;
}

function clearReader() {
  $("reader-title").textContent = "";
  $("reader-url").textContent = "";
  $("reader-text").textContent = "";
  $("reader-copy").onclick = null;
}

function openReader(src) {
  $("reader-title").textContent = src.title || hostOf(src.url);
  $("reader-url").textContent = src.url;
  $("reader-text").textContent = src.text || "";
  const copy = $("reader-copy");
  copy.textContent = "Copy link";
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(src.url);
      copy.textContent = "Copied";
    } catch {
      copy.textContent = "Couldn't copy";
    }
  };
  $("reader-dialog").showModal();
}

function approvalCard(req, kind) {
  const card = document.createElement("div");
  card.className = "approval";
  card.setAttribute("role", "group");
  const label = document.createElement("div");
  label.className = "approval-label";
  label.textContent =
    req.kind === "search" ? "Gemma wants to search:"
      : req.kind === "page" ? "Gemma wants to open:"
      : req.kind === "image" ? "Gemma wants to look at picture:"
      : "Gemma wants to use the web to answer.";
  card.setAttribute("aria-label", label.textContent);
  card.append(label);
  if (req.because) {
    // Auto / Ask-once ask too once text from outside (a page, a file) could be steering Gemma
    const why = document.createElement("div");
    why.className = "approval-why";
    why.textContent = `Asking because ${req.because}. Text from outside can tell Gemma to leak this chat through searches or links.`;
    card.append(why);
  }
  let field = null;
  if (req.kind === "search") {
    field = document.createElement("input");
    field.type = "text";
    field.value = req.query || "";
    field.spellcheck = false;
    field.setAttribute("autocomplete", "off");
    field.setAttribute("aria-label", "Search text");
    card.append(field);
  } else if (req.url) {
    const u = document.createElement("code");
    u.className = "approval-url";
    u.textContent = req.url;
    card.append(u);
  }
  const row = document.createElement("div");
  row.className = "row";
  const answer = async (allow) => {
    for (const b of row.querySelectorAll("button")) b.disabled = true;
    const body = { id: req.id, allow };
    if (allow && field) body.query = field.value;
    try {
      await api("/api/web/approve", { method: "POST", body, secret: kind === "secret" });
    } catch {
      /* card goes away with approval_done or the end of the stream */
    }
  };
  const deny = toolButton("Deny", "Don't let Gemma do this", () => answer(false));
  deny.className = "ghost";
  const allow = toolButton("Allow", "Let Gemma do this", () => answer(true));
  row.append(deny, allow);
  card.append(row);
  // Enter only approves after the user has typed in this field themselves
  let edited = false;
  if (field) {
    field.addEventListener("input", () => (edited = true));
    field.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && edited) (e.preventDefault(), allow.click());
    });
  }
  return card;
}

function webMode() {
  const cur = state.current;
  if (!cur) return "ask_once";
  return (cur.id ? state.chat?.web_mode : state.newWebMode) || defaultWebMode(cur.kind);
}

const thinkingOn = () => (state.current?.id ? state.chat?.thinking : state.newThinking) ?? true;

function updateChatButtons() {
  showReplies();
  const on = thinkingOn();
  $("think-btn").setAttribute("aria-pressed", String(on));
  $("think-btn").title = on ? "Thinking on: better answers, slower" : "Thinking off: quick answers";
  const mode = webMode();
  const name = WEB_MODES.find(([v]) => v === mode)?.[1] || mode;
  $("web-btn").setAttribute("aria-label", `Web access: ${name}`);
  $("web-btn").classList.toggle("on", mode !== "off");
}

function closeWebMenu() {
  $("web-menu").hidden = true;
  $("web-btn").setAttribute("aria-expanded", "false");
}

function openWebMenu() {
  const menu = $("web-menu");
  const mode = webMode();
  menu.replaceChildren(
    ...WEB_MODES.map(([value, text]) => {
      const b = document.createElement("button");
      b.type = "button";
      b.setAttribute("role", "menuitemradio");
      b.setAttribute("aria-checked", String(value === mode));
      b.textContent = `${value === mode ? "✓ " : ""}${text}`;
      b.onclick = () => {
        closeWebMenu();
        $("web-btn").focus();
        setWebMode(value);
      };
      return b;
    }),
  );
  menu.hidden = false;
  $("web-btn").setAttribute("aria-expanded", "true");
  menu.querySelector('[aria-checked="true"]').focus();
}

// Save a per-chat choice; a chat that isn't saved yet keeps it until the first message.
async function setChatOption(path, body, key, newKey, value) {
  const cur = state.current;
  if (!cur) return;
  if (!cur.id) {
    state[newKey] = value;
  } else {
    try {
      const resp = await api(`${base(cur.kind)}/${cur.id}/${path}`, { method: "PUT", body, secret: cur.kind === "secret" });
      if (!resp.ok) showAttachError("Couldn't change this setting.");
      else if (state.chat?.id === cur.id) state.chat[key] = value;
    } catch (err) {
      if (err.message !== "locked") showAttachError(err.message);
    }
  }
  updateChatButtons();
}

const setWebMode = (mode) => setChatOption("web", { mode }, "web_mode", "newWebMode", mode);
const setThinking = (on) => setChatOption("thinking", { on }, "thinking", "newThinking", on);

// Stream a reply into the page, then reload the chat so ids and versions are current.
async function streamReply(resp, reply) {
  const { cur } = reply;
  const { kind, id: chatId } = cur;
  if (!resp.ok) {
    const detail = (await resp.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === "string" ? detail : `request failed (${resp.status})`);
  }
  const holder = document.createElement("div");
  holder.className = "msg assistant";
  const live = document.createElement("div");
  live.className = "web-live";
  live.hidden = true;
  reply.nodes = [holder, live];
  // Another chat may have been opened, or the vault locked, while the message was on its way:
  // the reply is drawn only in its own chat. renderChat puts it there when that chat is opened again.
  if (state.current === cur && stillOpen(kind)) {
    const follow = atBottom();
    $("empty").hidden = true;
    $("messages").append(holder, live);
    if (follow) toBottom();
  } else if (sameChat(state.current, cur)) {
    // left and opened again before the message was saved: that page doesn't have it yet
    fetchChat(kind, chatId).then((chat) => chat && sameChat(state.current, cur) && renderChat(chat)).catch(() => {});
  }
  refreshLists(); // a new chat is in the list from now on, not only when its reply is finished
  const cards = new Map();
  const steps = [];
  let reasoning = "";
  let content = "";
  let thinking = null;
  let error = null;
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  // Follow the text only while the reader is at the bottom: scrolling up to read must not be undone.
  const keepPlace = (change) => {
    if (!stillOpen(kind)) return;
    const follow = holder.isConnected && atBottom();
    change();
    if (follow) toBottom();
  };
  let drawing = false;
  const draw = () => {
    if (drawing) return; // at most once per screen frame, however fast the words come
    drawing = true;
    requestAnimationFrame(() => {
      drawing = false;
      keepPlace(() => {
        holder.innerHTML = renderMarkdown(content);
        if (!reasoning) return;
        thinking = thinking || document.createElement("details");
        thinking.className = "thinking";
        thinking.innerHTML = `<summary>${content ? "Thought" : "Thinking…"}</summary><div></div>`;
        thinking.querySelector("div").textContent = reasoning;
        holder.prepend(thinking);
      });
    });
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let cut;
      while ((cut = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, cut);
        buf = buf.slice(cut + 2);
        const ev = /^event: (.*)$/m.exec(block)?.[1];
        const data = JSON.parse(/^data: (.*)$/m.exec(block)?.[1] ?? "null");
        if (ev === "status") {
          if (!content && !reasoning) {
            holder.innerHTML = "";
            const note = document.createElement("em");
            note.className = "status";
            note.textContent = data;
            holder.append(note);
          }
          continue;
        }
        if (ev === "web") {
          steps.push(data);
          // a step replaces its own "running" line instead of listing twice
          const same = (a, b) => a.kind === b.kind && (a.query ?? a.url ?? a.name) === (b.query ?? b.url ?? b.name);
          const prev = steps.findIndex((s, i) => i < steps.length - 1 && s.status === "running" && same(s, data));
          if (prev >= 0) steps.splice(prev, 1);
          keepPlace(() => {
            live.replaceChildren(...steps.map(stepLine), ...cards.values());
            live.hidden = false;
          });
          continue;
        }
        if (ev === "approval") {
          const card = approvalCard(data, kind);
          cards.set(data.id, card);
          reply.asking.add(data.id);
          showReplies();
          live.append(card);
          live.hidden = false;
          card.scrollIntoView({ block: "end" }); // it needs an answer, so show it wherever the reader is
          continue;
        }
        if (ev === "approval_done") {
          reply.asking.delete(data.id);
          showReplies();
          cards.get(data.id)?.remove();
          cards.delete(data.id);
          continue;
        }
        if (ev === "context") {
          state.contextInfo[chatId] = data;
          continue;
        }
        if (ev === "reasoning") reasoning += data;
        else if (ev === "content") content += data;
        else if (ev === "error") error = data;
        draw();
      }
    }
  } finally {
    live.remove();
    reply.asking.clear();
    reply.nodes = null; // from here on the saved chat has it all
  }
  const chat = sameChat(state.current, cur) ? await fetchChat(kind, chatId) : null;
  endReply(reply);
  if (chat && sameChat(state.current, cur)) {
    const stay = atBottom() ? null : $("messages").scrollTop;
    renderChat(chat, error);
    if (stay !== null) $("messages").scrollTop = stay;
  }
  refreshLists();
}

// edit / regenerate / retry an earlier point of the open chat
async function runTurn(mode, index, newText = "") {
  const cur = state.current;
  if (replyIn(cur) || !state.chat) return;
  const { kind, id } = cur;
  const opened = state.chat;
  const msgs = opened.messages;
  const m = msgs[index];
  if (mode === "edit" && !newText.trim() && !m.attachments?.length) return;
  const reply = startReply(cur);
  if (!reply) return;
  let path, body;
  if (mode === "edit") {
    renderMessages(msgs.slice(0, index));
    addMessage("user", newText, m.attachments || []);
    path = "messages";
    body = { content: newText, edit_of: m.id };
  } else {
    // regenerate an assistant reply (index = reply) or retry a failed one (index = user msg)
    const userIndex = mode === "regenerate" ? index - 1 : index;
    renderMessages(msgs.slice(0, userIndex + 1));
    path = "regenerate";
    body = { parent: msgs[userIndex].id };
  }
  toBottom();
  try {
    const resp = await api(`${base(kind)}/${id}/${path}`, { method: "POST", body, secret: kind === "secret", signal: reply.cancel.signal });
    await streamReply(resp, reply);
  } catch (err) {
    endReply(reply);
    if (err.message !== "locked" && !reply.cancel.signal.aborted) {
      if (sameChat(state.current, cur)) renderChat(state.chat || opened);
      showAttachError(err.message);
    }
  } finally {
    endReply(reply);
  }
}

// `cur` is the chat the message belongs to, even if another chat is opened while it is being sent.
async function send(reply, text, uploads, accepted) {
  const { cur } = reply;
  const { kind } = cur;
  const secret = kind === "secret";
  const here = () => state.current === cur;
  if (!cur.id) {
    const title =
      text.replace(/\s+/g, " ").trim().slice(0, 40) || (uploads.length ? `📎 ${uploads[0].name}`.slice(0, 40) : "New chat");
    const body = { title, web_mode: state.newWebMode || defaultWebMode(kind), thinking: state.newThinking };
    const chat = await (await api(base(kind), { method: "POST", body, secret, signal: reply.cancel.signal })).json();
    cur.id = chat.id;
    if (here()) {
      state.chat = { ...chat, messages: [] };
      if (kind === "normal") history.replaceState({ kind: "normal", id: chat.id }, "", `#c/${chat.id}`);
    }
  }
  const resp = await api(`${base(kind)}/${cur.id}/messages`, {
    method: "POST",
    body: { content: text, attachments: uploads.map(({ size, ...u }) => u) },
    secret,
    signal: reply.cancel.signal,
  });
  if (resp.ok) {
    accepted();
    if (here()) {
      const shown = uploads.map((u) =>
        IMAGE_TYPES.includes(u.mime) ? { kind: "image", name: u.name, mime: u.mime, data: u.data } : { kind: "text", name: u.name },
      );
      addMessage("user", text, shown);
      toBottom();
    }
  }
  await streamReply(resp, reply);
}

// The reply ends on the server too, and what was written so far is kept.
async function stopReply() {
  const reply = replyIn(state.current);
  if (!reply?.cur.id) return;
  const { kind, id } = reply.cur;
  reply.stopping = true;
  showReplies();
  try {
    const resp = await api(`${base(kind)}/${id}/stop`, { method: "POST", secret: kind === "secret" });
    reply.stopping = resp.ok && (await resp.json()).stopped;
  } catch {
    reply.stopping = false;
  }
  showReplies();
}

// ---------- vault ----------

function lockUI() {
  if (state.pwMode === "change") closePasswordDialog();
  state.token = null;
  endSecretReplies();
  state.contextInfo = {};
  for (const key of state.drafts.keys()) if (key.startsWith("secret:")) state.drafts.delete(key);
  $("search").value = "";
  $("settings-dialog").close();
  clearSettings();
  $("reader-dialog").close();
  clearReader();
  setUnlockedUI(false);
  $("secret-list").replaceChildren();
  if (state.current && state.current.kind === "secret") {
    emptyComposer(); // before newChat, which would keep the text as a draft
    newChat("normal");
  } else refreshLists();
}

async function lockVault() {
  endSecretReplies();
  await api("/api/vault/lock", { method: "POST" });
  lockUI();
}

// mode: "create" | "unlock" | "change"
async function openPasswordDialog(mode) {
  if (mode !== "change") {
    const status = await (await api("/api/vault")).json();
    state.vaultExists = status.exists;
    mode = status.exists ? "unlock" : "create";
  }
  state.pwMode = mode;
  const text = {
    create: ["Create a vault password", "At least 12 characters. If you forget this password, your secret chats are gone for good.", "Create"],
    unlock: ["Secret chats", "Enter your password to open secret chats.", "Unlock"],
    change: ["Change vault password", "Your secret chats stay as they are and are re-encrypted with the new password. At least 12 characters.", "Change"],
  }[mode];
  $("pw-title").textContent = text[0];
  $("pw-help").textContent = text[1];
  $("pw-ok").textContent = text[2];
  $("pw0").hidden = mode !== "change";
  $("pw1").placeholder = mode === "change" ? "New password" : "Password";
  $("pw2").hidden = mode === "unlock";
  $("pw-forgot").hidden = mode !== "unlock";
  $("pw-restore").hidden = mode === "change";
  clearPasswordFields();
  $("pw-error").textContent = "";
  $("pw-dialog").showModal();
  $(mode === "change" ? "pw0" : "pw1").focus();
}

function clearPasswordFields() {
  for (const id of ["pw0", "pw1", "pw2"]) $(id).value = "";
}

function closePasswordDialog() {
  clearPasswordFields();
  $("pw-dialog").close();
}

async function submitPassword(e) {
  e.preventDefault();
  const mode = state.pwMode;
  const pw = $("pw1").value;
  const err = $("pw-error");
  if (mode !== "unlock") {
    if (pw.length < 12) return (err.textContent = "Use at least 12 characters.");
    if (pw !== $("pw2").value) return (err.textContent = "Passwords don't match.");
  }
  $("pw-ok").disabled = true;
  err.textContent = "";
  try {
    const resp =
      mode === "change"
        ? await api("/api/vault/password", { method: "POST", body: { old: $("pw0").value, new: pw }, secret: true })
        : await api(mode === "create" ? "/api/vault/create" : "/api/vault/unlock", {
            method: "POST",
            body: { password: pw },
          });
    const data = await resp.json();
    if (resp.ok) {
      closePasswordDialog();
      if (mode !== "change") {
        state.token = data.token;
        setUnlockedUI(true);
        refreshLists();
      }
    } else if (resp.status === 429) {
      err.textContent = `Too many attempts — try again in ${Math.ceil(data.retry_after)} s.`;
    } else if (resp.status === 401 || data.error === "wrong_password") {
      err.textContent = mode === "change" ? "Current password is wrong" : "Wrong password";
      $(mode === "change" ? "pw0" : "pw1").select();
    } else {
      err.textContent = data.detail || "Something went wrong.";
    }
  } catch (ex) {
    if (ex.message !== "locked") err.textContent = "Something went wrong.";
    else closePasswordDialog();
  } finally {
    $("pw-ok").disabled = false;
  }
}

function openWipeDialog() {
  closePasswordDialog();
  $("wipe-confirm").value = "";
  $("wipe-ok").disabled = true;
  $("wipe-error").textContent = "";
  $("wipe-dialog").showModal();
  $("wipe-confirm").focus();
}

async function submitWipe(e) {
  e.preventDefault();
  if ($("wipe-confirm").value !== "WIPE") return;
  $("wipe-ok").disabled = true;
  try {
    const resp = await api("/api/vault/wipe", { method: "POST", body: { confirm: "WIPE" } });
    if (!resp.ok) throw new Error("wipe failed");
    $("wipe-dialog").close();
    state.vaultExists = false;
    lockUI();
  } catch {
    // the server locks before wiping, so a failure can leave the vault locked and partly wiped
    $("wipe-error").textContent = "Wipe may be incomplete — try again.";
    $("wipe-ok").disabled = false;
    lockUI();
  }
}

// ---------- settings and backup ----------

function clearSettings() {
  for (const id of ["set-instructions", "set-secret-instructions"]) $(id).value = "";
  $("set-error").textContent = "";
}

async function openSettings() {
  const normal = await (await api("/api/settings")).json();
  let secret = null;
  if (state.token) secret = await (await api("/api/secret/settings", { secret: true })).json();
  if (secret && !state.token) return;
  clearSettings();
  $("set-instructions").value = normal.instructions;
  $("set-secret").hidden = !secret;
  if (secret) {
    $("set-secret-instructions").value = secret.instructions;
  }
  $("settings-dialog").showModal();
}

async function saveSettings(e) {
  e.preventDefault();
  try {
    const calls = [["/api/settings", { instructions: $("set-instructions").value }, false]];
    if (state.token) {
      calls.push(["/api/secret/settings", { instructions: $("set-secret-instructions").value }, true]);
    }
    for (const [path, body, secret] of calls) {
      const resp = await api(path, { method: "PUT", body, secret });
      if (!resp.ok) throw new Error((await resp.json()).detail || "Couldn't save.");
    }
    $("settings-dialog").close();
  } catch (err) {
    if (err.message !== "locked") $("set-error").textContent = err.message;
  }
}

async function saveBackup() {
  try {
    const resp = await api("/api/vault/backup", { secret: true });
    if (!resp.ok) throw new Error("Couldn't make a backup.");
    const now = new Date();
    const day = [now.getFullYear(), now.getMonth() + 1, now.getDate()].map((n) => String(n).padStart(2, "0")).join("-");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await resp.blob()); // still encrypted
    a.download = `private-chat-backup-${day}.bin`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 60000);
  } catch (err) {
    if (err.message !== "locked") $("set-error").textContent = err.message;
  }
}

async function openRestore() {
  closePasswordDialog();
  $("restore-form").reset();
  $("restore-error").textContent = "";
  const { exists } = await (await api("/api/vault")).json();
  $("restore-replace").hidden = !exists;
  syncRestore();
  $("restore-dialog").showModal();
}

function syncRestore() {
  const confirmed = $("restore-replace").hidden || $("restore-confirm").value === "REPLACE";
  $("restore-ok").disabled = !($("restore-file").files.length && $("restore-pw").value && confirmed);
}

async function submitRestore(e) {
  e.preventDefault();
  const err = $("restore-error");
  err.textContent = "";
  $("restore-ok").disabled = true;
  try {
    const pw = new TextEncoder().encode($("restore-pw").value);
    const size = new DataView(new ArrayBuffer(4));
    size.setUint32(0, pw.length);
    const raw = new Blob([size.buffer, pw, $("restore-file").files[0]]);
    const replace = $("restore-replace").hidden ? "" : "?replace=1";
    const resp = await api(`/api/vault/restore${replace}`, { method: "POST", raw });
    const data = await resp.json();
    if (resp.ok) {
      $("restore-dialog").close();
      state.token = data.token;
      setUnlockedUI(true);
      refreshLists();
    } else if (resp.status === 401) err.textContent = "Wrong password, or the file is damaged.";
    else err.textContent = data.detail || "Couldn't restore this file.";
  } catch {
    err.textContent = "Couldn't restore this file.";
  } finally {
    syncRestore();
  }
}

// ---------- wiring ----------

const narrow = matchMedia("(max-width: 700px)");

function showSidebar(on) {
  $("sidebar").hidden = !on;
  $("side-toggle").setAttribute("aria-expanded", String(on));
}
showSidebar(!narrow.matches);
narrow.addEventListener("change", () => showSidebar(!narrow.matches));
$("side-toggle").onclick = () => showSidebar($("sidebar").hidden);
// In a narrow window the list covers the ☰ button, so a click beside it or Escape closes it.
document.addEventListener("click", (e) => {
  if (narrow.matches && !e.target.closest("#sidebar, #side-toggle, dialog")) showSidebar(false);
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && narrow.matches && !document.querySelector("dialog[open], .rename-input")) showSidebar(false);
});

function autosize() {
  const t = $("input");
  t.style.height = "auto";
  t.style.height = `${t.scrollHeight}px`;
}

async function onSubmit(e) {
  e.preventDefault();
  const text = $("input").value.trim();
  if (!text && !state.pending.length) return;
  if (estimateParts(state.pending) > MAX_PARTS) return; // Enter bypasses the disabled Send button
  const uploads = state.pending;
  if (!state.current) state.current = { kind: "normal", id: null };
  const cur = state.current;
  if (replyIn(cur)) return;
  showAttachError("");
  const reply = startReply(cur);
  if (!reply) return;
  let accepted = false;
  emptyComposer(); // at once, so the next message can be typed while Gemma answers
  try {
    await send(reply, text, uploads, () => (accepted = true));
  } catch (err) {
    if (err.message !== "locked" && !reply.cancel.signal.aborted) {
      if (!accepted) giveBack(cur, text, uploads);
      showAttachError(err.message);
    }
  } finally {
    endReply(reply);
  }
}

function wireInput() {
  $("input").addEventListener("input", autosize);
  $("input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("composer").requestSubmit();
    }
  });
  $("input").addEventListener("paste", (e) => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) {
      e.preventDefault();
      addFiles(files);
    }
  });
}
wireInput();
$("composer").addEventListener("submit", onSubmit);
$("stop").onclick = stopReply;
$("think-btn").onclick = () => setThinking(!thinkingOn());
$("web-btn").onclick = () => ($("web-menu").hidden ? openWebMenu() : closeWebMenu());
$("web-menu").addEventListener("keydown", (e) => {
  const items = [...$("web-menu").querySelectorAll("button")];
  const i = items.indexOf(document.activeElement);
  if (e.key === "Escape") {
    e.preventDefault();
    closeWebMenu();
    $("web-btn").focus();
  } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    items[(i + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus();
  } else if (e.key === "Tab") closeWebMenu();
});
document.addEventListener("click", (e) => {
  if (!e.target.closest(".web-wrap")) closeWebMenu();
});
$("reader-dialog").addEventListener("close", clearReader);
$("reader-close").onclick = () => $("reader-dialog").close();
$("attach").onclick = () => $("file-input").click();
$("file-input").addEventListener("change", (e) => {
  addFiles([...e.target.files]);
  e.target.value = "";
});
// Drop files anywhere in the window. Without this, a drop outside the message box
// makes the browser open the file and leave the app.
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
let dragDepth = 0;
window.addEventListener("dragenter", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  $("drop-overlay").hidden = false;
});
window.addEventListener("dragover", (e) => {
  if (hasFiles(e)) e.preventDefault();
});
window.addEventListener("dragleave", (e) => {
  if (!hasFiles(e)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) $("drop-overlay").hidden = true;
});
window.addEventListener("drop", (e) => {
  e.preventDefault();
  dragDepth = 0;
  $("drop-overlay").hidden = true;
  if (e.dataTransfer?.files.length) addFiles([...e.dataTransfer.files]);
});

// Browser back / forward moves between normal chats.
window.addEventListener("popstate", (e) => {
  const st = e.state;
  if (state.current?.kind === "secret") return; // stay in the secret chat; history only tracks normal chats
  if (st?.id) openChat("normal", st.id, false);
  else newChat("normal", false);
});
for (const [id, kind] of [["new-chat", "normal"], ["new-secret", "secret"]]) {
  $(id).onclick = () => {
    if (narrow.matches) showSidebar(false);
    newChat(kind);
  };
}
let searchTimer = 0;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(refreshLists, 200);
});
// Buttons inside replies: copy a code block, copy a link's address.
$("messages").addEventListener("click", async (e) => {
  const b = e.target.closest(".code-copy, .md-link");
  if (!b) return;
  const link = b.classList.contains("md-link");
  await navigator.clipboard.writeText(link ? b.dataset.url : b.closest(".code").querySelector("code").textContent);
  if (link) b.title = "Link copied";
  else {
    b.textContent = "Copied";
    setTimeout(() => (b.textContent = "Copy"), 1200);
  }
});
$("settings-btn").onclick = openSettings;
$("settings-form").addEventListener("submit", saveSettings);
$("set-cancel").onclick = () => $("settings-dialog").close();
$("settings-dialog").addEventListener("close", clearSettings);
$("backup-btn").onclick = saveBackup;
$("pw-restore").onclick = openRestore;
$("restore-form").addEventListener("submit", submitRestore);
$("restore-form").addEventListener("input", syncRestore);
$("restore-cancel").onclick = () => $("restore-dialog").close();
$("restore-dialog").addEventListener("close", () => $("restore-form").reset());
$("secret-entry").onclick = () => openPasswordDialog();
$("lock-btn").onclick = lockVault;
$("pw-change-btn").onclick = () => openPasswordDialog("change");
$("wipe-btn").onclick = openWipeDialog;
$("pw-forgot").onclick = openWipeDialog;
$("pw-form").addEventListener("submit", submitPassword);
$("pw-cancel").onclick = closePasswordDialog;
$("pw-dialog").addEventListener("close", clearPasswordFields);
$("wipe-form").addEventListener("submit", submitWipe);
$("wipe-cancel").onclick = () => $("wipe-dialog").close();
$("wipe-confirm").addEventListener("input", () => {
  $("wipe-ok").disabled = $("wipe-confirm").value !== "WIPE";
});
$("wipe-dialog").addEventListener("close", () => {
  $("wipe-confirm").value = "";
});
window.addEventListener("pagehide", () => {
  // sendBeacon can't send headers, so it would be refused for lacking the app token: use a keepalive fetch.
  if (state.token) {
    fetch("/api/vault/lock", { method: "POST", keepalive: true, cache: "no-store", headers: { "X-App-Token": APP_TOKEN } });
  }
});

// A second window locks the vault when it opens; follow that, so secret text doesn't stay on this screen.
setInterval(async () => {
  if (!state.token) return;
  try {
    const status = await (await api("/api/vault")).json();
    if (!status.unlocked) lockUI();
  } catch {
    /* backend unreachable: leave the UI as is */
  }
}, 15000);

// A fresh page always starts locked, even if an old tab left the vault open.
lockVault().then(() => {
  const m = /^#c\/([0-9a-f]+)$/.exec(location.hash);
  if (m) {
    history.replaceState({ kind: "normal", id: m[1] }, "", location.hash);
    openChat("normal", m[1], false);
  } else {
    history.replaceState({ kind: "normal", id: null }, "", "#");
    newChat("normal", false);
  }
});
