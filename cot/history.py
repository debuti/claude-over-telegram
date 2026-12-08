"""Past Claude Code conversations of a folder (the ones `claude -r` offers)."""

import asyncio
import time

from claude_agent_sdk import SDKSessionInfo, get_session_messages, list_sessions

from .render import esc

SHORT = 5  # what /list and the wake prompt show
LIMIT = 30  # what /older shows, and where /resume <n> looks


async def recent(cwd: str, limit: int = SHORT) -> list[SDKSessionInfo]:
    # Only this exact folder: a session is resumable only from the cwd it was started in.
    return await asyncio.to_thread(list_sessions, cwd, limit, 0, False)


def find(sessions: list[SDKSessionInfo], ref: str) -> SDKSessionInfo | None:
    """A session by its number in the list (1-based) or by a prefix of its id."""
    if ref.isdigit() and 1 <= int(ref) <= len(sessions):
        return sessions[int(ref) - 1]
    matches = [s for s in sessions if len(ref) >= 4 and s.session_id.startswith(ref)]
    return matches[0] if len(matches) == 1 else None


def ago(ts: float) -> str:
    secs = time.time() - (ts / 1000 if ts > 1e11 else ts)  # epoch ms or s
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{int(secs // size)}{unit} ago"
    return "just now"


def title(s: SDKSessionInfo, width: int = 70) -> str:
    text = " ".join((s.custom_title or s.summary or s.first_prompt or s.session_id).split())
    return text if len(text) <= width else text[: width - 1] + "…"


FOOTER = "Tap a number, or /resume &lt;number or id&gt;. /new starts a fresh one; /older shows older ones."
OLDER_FOOTER = "Tap a number, or /resume &lt;number or id&gt;. /new starts a fresh one."


def render(sessions: list[SDKSessionInfo], current: str | None, where: str, footer: str = FOOTER) -> str:
    lines = [f"🗂 Recent conversations in <b>{esc(where)}</b>"]
    for i, s in enumerate(sessions, 1):
        mark = " ● <i>(this one)</i>" if s.session_id == current else ""
        meta = " · ".join(x for x in (ago(s.last_modified), s.git_branch, s.session_id[:8]) if x)
        lines.append(f"<b>{i}.</b> {esc(title(s))}{mark}\n      <i>{esc(meta)}</i>")
    lines.append(footer)
    return "\n\n".join(lines)


# What agents get to look back at their folder's past conversations (search_history, read_history).

SNIPPET = 300  # characters around a hit
HITS = 20  # hits search_history returns at most
READ_CHARS = 12000  # what read_history returns at most in one go


def _text(m) -> str:
    """The words of a transcript message: the user's and Claude's text, not tool calls or their output."""
    content = (m.message or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    texts = (b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
    return "\n".join(texts).strip()


def _when(s: SDKSessionInfo) -> str:
    ts = s.last_modified or s.created_at or 0
    return time.strftime("%Y-%m-%d", time.localtime(ts / 1000 if ts > 1e11 else ts))


def _lines(session_id: str, cwd: str) -> list[tuple[int, str, str]]:
    """(number, who, text) of the messages with words in them, numbered as read_history takes them."""
    out = []
    for m in get_session_messages(session_id, cwd):
        if text := _text(m):
            out.append((len(out) + 1, "user" if m.type == "user" else "claude", text))
    return out


def _snippet(text: str, at: int, size: int = SNIPPET) -> str:
    start = max(0, at - size // 3)
    piece = " ".join(text[start : start + size].split())
    return ("…" if start else "") + piece + ("…" if start + size < len(text) else "")


def search(cwd: str, query: str, current: str | None = None, limit: int = HITS) -> str:
    """Messages of this folder's conversations holding every word of query, newest conversations first."""
    words = [w.lower() for w in query.split()]
    if not words:
        return "Give some words to look for."
    hits = []
    for s in list_sessions(cwd, None, 0, False):
        for n, who, text in _lines(s.session_id, cwd):
            low = text.lower()
            if all(w in low for w in words):
                mark = " (this conversation)" if s.session_id == current else ""
                hits.append(f"[{s.session_id[:8]} #{n}, {_when(s)}{mark}] {who}: {_snippet(text, low.find(words[0]))}")
                if len(hits) >= limit:
                    return "\n".join(hits) + f"\n(first {limit} hits; narrow the words for more)"
    return "\n".join(hits) or f"Nothing in this folder's past conversations holds all of: {query}"


def read(cwd: str, ref: str, start: int = 1, chars: int = READ_CHARS) -> str:
    """A past conversation's messages from number start on, as much as fits in chars."""
    sessions = list_sessions(cwd, None, 0, False)
    s = find(sessions, ref) if not ref.isdigit() else None
    if s is None:
        return f"No conversation of this folder starts with {ref!r}; use the id search_history shows."
    lines = _lines(s.session_id, cwd)
    head = f"Conversation {s.session_id[:8]}, {_when(s)}: {title(s)} ({len(lines)} messages)\n"
    out, used = [], len(head)
    for n, who, text in lines[max(start, 1) - 1 :]:
        entry = f"#{n} {who}: {text}"
        if used + len(entry) > chars:
            if not out:  # one message longer than the whole budget: cut it
                out.append(entry[: chars - used] + "…")
                n += 1
            out.append(f"(more from #{n}: read again with start={n})")
            break
        out.append(entry)
        used += len(entry) + 1
    return head + ("\n".join(out) or "(no messages from there on)")
