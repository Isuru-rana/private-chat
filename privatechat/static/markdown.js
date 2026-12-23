// Markdown -> HTML for the model's replies.
// The reply can be steered by a web page or a file, so nothing in it may become live HTML:
// every piece of text goes through escapeHtml, and the only tags are the ones written here.
// Links and pictures are never opened or loaded (that would bypass Tor, and an address can
// carry chat text): they become buttons that copy the address.
"use strict";

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

const INLINE = new RegExp(
  [
    /(`+)([\s\S]{0,1000}?[^`])\1(?!`)/, //                                          1,2 `code`
    /\\([\\`*_{}[\]()#+\-.!|~>])/, //                                               3   \* escape
    /!?\[((?:[^[\]]|\[[^[\]]*\]){0,500})\]\(((?:[^\s()]|\([^\s()]*\))+)(?: "[^"\n]*")?\)/, // 4,5 [label](url)
    /<(https?:\/\/[^\s<>]+)>/, //                                                   6   <url>
    /(https?:\/\/[^\s<>"'`]+)/, //                                                  7   bare url
    /\*\*(?=\S)([\s\S]{0,1000}?\S)\*\*/, //                                         8   **bold**
    /(?<!\w)__(?=\S)([\s\S]{0,1000}?\S)__(?!\w)/, //                                9   __bold__
    /\*(?=[^\s*])([\s\S]{0,1000}?[^\s*])\*(?!\*)/, //                               10  *italic*
    /(?<!\w)_(?=[^\s_])([\s\S]{0,1000}?[^\s_])_(?!\w)/, //                          11  _italic_
    /~~(?=\S)([\s\S]{0,1000}?\S)~~/, //                                             12  ~~strike~~
  ]
    .map((r) => r.source)
    .join("|"),
  "g",
);

const plainText = (s) => escapeHtml(s).replace(/\n/g, "<br>");

function linkButton(label, url) {
  if (!/^https?:\/\//i.test(url)) return `${label} (${escapeHtml(url)})`;
  const u = escapeHtml(url);
  return `<button type="button" class="md-link" data-url="${u}" title="Copy link: ${u}">${label || u}</button>`;
}

function renderInline(src, depth = 0) {
  if (depth > 6) return plainText(src);
  let out = "";
  let at = 0;
  for (const m of src.matchAll(INLINE)) {
    out += plainText(src.slice(at, m.index));
    at = m.index + m[0].length;
    const inner = (i) => renderInline(m[i], depth + 1);
    if (m[2] !== undefined) out += `<code>${escapeHtml(m[2])}</code>`;
    else if (m[3] !== undefined) out += escapeHtml(m[3]);
    else if (m[5] !== undefined) out += linkButton(plainText(m[4]), m[5]);
    else if (m[6] !== undefined) out += linkButton("", m[6]);
    else if (m[7] !== undefined) {
      let url = m[7].replace(/[.,;:!?*_~\]}]+$/, "");
      if (url.endsWith(")") && !url.includes("(")) url = url.slice(0, -1);
      out += linkButton("", url) + plainText(m[7].slice(url.length));
    } else if (m[8] !== undefined) out += `<strong>${inner(8)}</strong>`;
    else if (m[9] !== undefined) out += `<strong>${inner(9)}</strong>`;
    else if (m[10] !== undefined) out += `<em>${inner(10)}</em>`;
    else if (m[11] !== undefined) out += `<em>${inner(11)}</em>`;
    else out += `<s>${inner(12)}</s>`;
  }
  return out + plainText(src.slice(at));
}

const FENCE = /^ {0,3}(`{3,}|~{3,}) *([\w+#.-]*)[^`]*$/;
const HEADING = /^ {0,3}(#{1,6}) +(\S.*)$/;
const RULE = /^([-*_])(?: *\1){2,}$/;
const QUOTE = /^ {0,3}> ?/;
const ITEM = /^( *)([-*+]|\d{1,9}[.)])( +|$)/;
const TABLE_LINE = /^\|? *:?-+:? *(?:\| *:?-+:? *)*\|?$/;

const isTable = (lines, i) =>
  lines[i].includes("|") && i + 1 < lines.length && lines[i + 1].includes("-") && TABLE_LINE.test(lines[i + 1].trim()) &&
  cells(lines[i]).length === cells(lines[i + 1]).length;
const startsBlock = (lines, i) =>
  FENCE.test(lines[i]) || HEADING.test(lines[i]) || RULE.test(lines[i].trim()) || QUOTE.test(lines[i]) ||
  ITEM.test(lines[i]) || isTable(lines, i);

function cells(line) {
  const row = line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  return row.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, "|"));
}

function renderTable(lines, i) {
  const head = cells(lines[i]);
  const align = cells(lines[i + 1]).map((c) => (/^:-+:$/.test(c) ? "center" : /-:$/.test(c) ? "right" : ""));
  const row = (tag, line) => {
    const got = cells(line);
    return `<tr>${head.map((_, k) => `<${tag}${align[k] ? ` class="${align[k]}"` : ""}>${renderInline(got[k] ?? "")}</${tag}>`).join("")}</tr>`;
  };
  let body = "";
  let end = i + 2;
  for (; end < lines.length && lines[end].includes("|") && lines[end].trim(); end++) body += row("td", lines[end]);
  return [`<div class="md-table"><table><thead>${row("th", lines[i])}</thead><tbody>${body}</tbody></table></div>`, end];
}

function renderList(lines, i, depth) {
  const [, lead, marker] = ITEM.exec(lines[i]);
  const base = lead.length;
  const ordered = /\d/.test(marker);
  const sameList = (line) => {
    const m = ITEM.exec(line);
    return m && m[1].length <= base + 1 && /\d/.test(m[2]) === ordered;
  };
  let html = "";
  while (i < lines.length && sameList(lines[i])) {
    const inside = ITEM.exec(lines[i])[0].length;
    const item = [lines[i].slice(inside)];
    for (i++; i < lines.length; i++) {
      const line = lines[i];
      const indent = line.search(/\S/);
      if (indent < 0) {
        // a blank line stays in the item only if the text after it is indented under it
        const next = lines.slice(i + 1).find((l) => l.trim());
        if (next === undefined || next.search(/\S/) <= base + 1) break;
        item.push("");
      } else if (indent > base + 1) item.push(line.slice(Math.min(indent, inside)));
      else if (startsBlock(lines, i) || !item[item.length - 1]) break;
      else item.push(line.trim()); // a wrapped line of the same paragraph
    }
    html += `<li>${renderBlocks(item, depth + 1).replace(/^<p>([\s\S]*?)<\/p>/, "$1")}</li>`;
    let k = i;
    while (k < lines.length && !lines[k].trim()) k++;
    if (k > i && k < lines.length && sameList(lines[k])) i = k;
  }
  const start = parseInt(marker, 10);
  return [ordered ? `<ol${start !== 1 ? ` start="${start}"` : ""}>${html}</ol>` : `<ul>${html}</ul>`, i];
}

function renderBlocks(lines, depth = 0) {
  if (depth > 8) return `<p>${plainText(lines.join("\n"))}</p>`;
  let out = "";
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (!line.trim()) i++;
    else if ((m = FENCE.exec(line))) {
      const body = [];
      for (i++; i < lines.length; i++) {
        const t = lines[i].trim();
        if (t.startsWith(m[1]) && !t.replaceAll(m[1][0], "")) break;
        body.push(lines[i]);
      }
      i++; // the closing fence; while a reply is still being written there may be none
      out += `<div class="code"><div class="code-bar"><span>${escapeHtml(m[2])}</span>` +
        `<button type="button" class="code-copy">Copy</button></div><pre><code>${escapeHtml(body.join("\n"))}</code></pre></div>`;
    } else if ((m = HEADING.exec(line))) {
      const level = Math.min(m[1].length + 2, 6);
      out += `<h${level}>${renderInline(m[2].trim())}</h${level}>`;
      i++;
    } else if (RULE.test(line.trim())) {
      out += "<hr>";
      i++;
    } else if (QUOTE.test(line)) {
      const inner = [];
      for (; i < lines.length && QUOTE.test(lines[i]); i++) inner.push(lines[i].replace(QUOTE, ""));
      out += `<blockquote>${renderBlocks(inner, depth + 1)}</blockquote>`;
    } else if (isTable(lines, i)) {
      const [html, end] = renderTable(lines, i);
      out += html;
      i = end;
    } else if (ITEM.test(line)) {
      const [html, end] = renderList(lines, i, depth);
      out += html;
      i = end;
    } else {
      const para = [line.trim()];
      for (i++; i < lines.length && lines[i].trim() && !startsBlock(lines, i); i++) para.push(lines[i].trim());
      out += `<p>${renderInline(para.join("\n"))}</p>`;
    }
  }
  return out;
}

const renderMarkdown = (src) => renderBlocks(src.replace(/\r\n?/g, "\n").replace(/\t/g, "    ").split("\n"));
