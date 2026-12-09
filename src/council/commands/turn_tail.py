"""What the session's own transcript says at a turn's end, for council run turn-end (the Stop hook): whether a
background task the Chair started since the owner's last message is still out (a Bash or PowerShell call run in the
background, a background agent, a Monitor; its end may come as a queued attachment), whether it passed a status card
on to the owner after a run's first dispatch, which message the owner last typed, and the question(s) the turn's final
text asked the owner, which a run's wait keeps word for word. Only the file's tail is read (TAIL bytes), found by the
session id as council run audit finds it (audit.find_transcript). A file it can't find or read answers None, and the
hook then does what it did before this reader (D20)."""
from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

from council.commands.nudges import CARD_BELOW     # the first dispatch's card follows it

TAIL = 4 * 1024 * 1024
LAUNCHED = ("Async agent launched", "Command running in background")    # a tool result that says it went on alone
NOTICE = re.compile(r"<task-notification>.*?<tool-use-id>\s*([^<\s]+)\s*</tool-use-id>(.*?)</task-notification>",
                    re.DOTALL)
STILL = re.compile(r"<status>\s*(running|pending|started)\s*</status>", re.IGNORECASE)   # a notice of no end
ASKED = 1500                                      # the most characters of the Chair's question(s) a wait keeps


class Tail(NamedTuple):
    """The main thread's lines in the read tail, in order, and the position of the owner's last message there
    (-1 when the tail holds none)."""

    lines: list[dict[str, Any]]
    prompt: int


def read(session: str) -> Tail | None:
    """The session transcript's tail as Tail; None when the file can't be found or read."""
    from council.commands import audit           # its finder and its idea of a message the owner typed
    path = audit.find_transcript(session)
    if path is None:
        return None
    try:
        with open(str(path), "rb") as handle:
            handle.seek(0, 2)
            start = handle.seek(max(0, handle.tell() - TAIL))
            raw = handle.read()
    except OSError:
        return None
    rows = raw.split(b"\n")[1 if start else 0:]   # a tail that starts mid-line drops that line
    lines = []
    for row in rows:
        try:
            line = json.loads(row.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(line, dict) and not line.get("isSidechain") and not line.get("parent_tool_use_id"):
            lines.append(line)
    prompt = max((n for n, line in enumerate(lines) if audit.is_prompt(line, _content(line))), default=-1)
    return Tail(lines, prompt)


def _content(line: dict[str, Any]) -> Any:
    message = line.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _blocks(line: dict[str, Any]) -> list[dict[str, Any]]:
    content = _content(line)
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text(block.get("text", block.get("content", ""))) for block in content
                         if isinstance(block, dict))
    return ""


def background_out(tail: Tail) -> bool:
    """Whether a background task started since the owner's last message is still out: a tool call run in the
    background (run_in_background), a Monitor, or one whose result says it went on alone, with no task-notification
    naming its call since that ended it."""
    out: set[str] = set()
    for line in tail.lines[tail.prompt + 1:]:
        for block in _blocks(line):
            given = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("type") == "tool_use" and (given.get("run_in_background") is True
                                                    or block.get("name") == "Monitor"):
                out.add(str(block.get("id", "")))
            elif block.get("type") == "tool_result" and _text(block.get("content")).lstrip().startswith(LAUNCHED):
                out.add(str(block.get("tool_use_id", "")))
        for ident, rest in NOTICE.findall(_notice(line)):
            if not STILL.search(rest):
                out.discard(ident)
    return bool(out - {""})


def _notice(line: dict[str, Any]) -> str:
    """A line's task-notification text: a user line's own, or a queued one Claude Code wrote only as an attachment
    (a task that ended while the main session was mid-turn: attachment.type queued_command, its commandMode
    task-notification, the text in its prompt)."""
    if line.get("type") == "user":
        return _text(_content(line))
    held = line.get("attachment")
    if line.get("type") == "attachment" and isinstance(held, dict) and held.get("type") == "queued_command" \
            and held.get("commandMode") == "task-notification":
        return _text(held.get("prompt"))
    return ""


def owner_said(tail: Tail) -> str:
    """Which message the owner last typed: its uuid, else its words (a transcript without uuids); '' with none."""
    if tail.prompt < 0:
        return ""
    line = tail.lines[tail.prompt]
    return str(line.get("uuid") or "") or "words:" + " ".join(_text(_content(line)).split())[:200]


def asked(tail: Tail, most: int = ASKED) -> str:
    """The question(s) the Chair's final text asked the owner, word for word on one line: only the text after the
    turn's last tool call since the owner's last message, from its first line with a '?' to its end; past `most`
    characters, to its last line with one, and still past them, cut from the start (at a word, with '…'), so the
    last question is always kept. '' when that text asks nothing."""
    texts: list[str] = []
    for line in tail.lines[tail.prompt + 1:]:
        if line.get("type") != "assistant":
            continue
        for block in _blocks(line):
            if block.get("type") == "tool_use":
                texts = []
            elif block.get("type") == "text":
                texts.append(str(block.get("text", "")))
    lines = "\n".join(texts).split("\n")
    asks = [at for at, line in enumerate(lines) if "?" in line]
    if not asks:
        return ""
    flat = " ".join(" ".join(lines[asks[0]:]).split())
    if len(flat) > most:
        flat = " ".join(" ".join(lines[asks[0]:asks[-1] + 1]).split())
    return flat if len(flat) <= most else "… " + flat[-most:].split(" ", 1)[-1]


def relayed(tail: Tail, words: str) -> bool:
    """Whether the Chair's own text in the tail passed on a status card, as council run audit judges a relayed card:
    words (the first card's Status: line, its first 40 characters, any spacing), or the Status: line of any card a
    tool printed after the first dispatch's (a newer `council status`), in the Chair's text after it."""
    wanted = {_fold(words)} - {""}
    dispatched = False
    for line in tail.lines:
        for block in _blocks(line):
            if line.get("type") == "assistant" and block.get("type") == "text":
                said = " ".join(str(block.get("text", "")).split())
                if any(want in said for want in wanted):
                    return True
            elif block.get("type") == "tool_result":
                printed = _text(block.get("content"))
                dispatched = dispatched or CARD_BELOW in printed
                if dispatched:
                    wanted |= {_fold(row.split(":", 1)[1]) for row in printed.splitlines()
                               if row.startswith("Status:")} - {""}
    return False


def _fold(words: str) -> str:
    return " ".join(words.split())[:40]
