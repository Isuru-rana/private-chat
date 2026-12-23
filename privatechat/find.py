"""Find chats by title or by text on the version currently shown."""

from .tree import path_to

AROUND = 40  # characters shown on each side of a match


def match(chat: dict, query: str) -> dict | None:
    """`chat` needs id, title, updated, head and messages. Returns a list entry, or None if nothing matches."""
    q = " ".join(query.split()).casefold()
    if not q:
        return None
    entry = {"id": chat["id"], "title": chat["title"], "updated": chat["updated"], "snippet": ""}
    if q in " ".join(chat["title"].split()).casefold():
        return entry
    for m in path_to(chat["messages"], chat["head"]):
        text = " ".join(m["content"].split())
        i = text.casefold().find(q)
        if i >= 0:
            start, end = max(0, i - AROUND), i + len(q) + AROUND
            entry["snippet"] = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
            return entry
    return None
