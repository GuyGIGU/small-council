"""council run turn-end --session ID: the Stop hook's decision (hooks/turn-end.sh).

A run this session drives waits on the user when its turn ends with no seat working, no wait recorded and no
background task of the Chair's still out (turn_tail, from the session's transcript); the wait keeps the question(s)
the Chair's last text asked, word for word, so they outlive the session. The Chair is sent back once per
waiting stretch (nudges.stretch: a seat or state change starts a new one), and once for a first status card it has
not passed on. Whatever the transcript can't tell, it does as it did before it was read."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Any

from council.commands import cli, nudges, resolve
from council.records import config, hook_marks, seats, state_write
from council.records import home as where

DEFERRED = "(it may be a deferred tool: search the tools for it first)"
UNSAVED = "your answer in the chat"           # the wait's words when no question could be read
WAITS = "waiting=" + UNSAVED


class Lazy:
    """The session transcript's tail, read once and only when a run needs it (turn_tail.read)."""

    def __init__(self, session: str) -> None:
        self.session, self.done, self.tail = session, False, None

    def get(self) -> Any:
        if not self.done:
            self.done = True
            try:
                from council.commands import turn_tail
                self.tail = turn_tail.read(self.session)
            except Exception:  # noqa: BLE001 — a transcript it can't read changes nothing (D20)
                self.tail = None
        return self.tail


def main(args: cli.Args, words: list[str]) -> int:
    cli.takes_flags(args, "run turn-end", "session")
    cli.no_words("run turn-end", words)
    cli.takes_no_run(args, "run turn-end looks at every in-progress run this session drives")
    session = args.value("session")
    if not session:
        return 0
    hook_marks.put(session, "turn-end")            # the Stop hook ran, council project or not
    home = where.council_home()
    if not os.path.isdir(where.native(home + "/runs")):
        return 0
    cards, waiting, tail = [], [], Lazy(session)
    for run in resolve.session_runs(home, session):
        name = run.split("/")[-1]
        if _card_owed(Path(run), tail):
            cards.append(name)
        if _waits(Path(run), tail) and not config.notifications_off(home):
            waiting.append(name)
    return _say(cards, waiting)


def _card_owed(run: Path, tail: Lazy) -> bool:
    """The first status card is due and not yet asked for: asked for now (marked reminded), unless the Chair's text
    already passed on the card the seat printed (then the mark goes)."""
    if not nudges.card_due(run):
        return False
    status = nudges.card_status(run)
    if status and tail.get() is not None:
        from council.commands import turn_tail
        if turn_tail.relayed(tail.get(), status):
            nudges.clear_card(run)
            return False
    return nudges.mark_card(run, "reminded" + ("\n" + status if status else ""))


def _waits(run: Path, tail: Lazy) -> bool:
    """Record that the run waits on the user, once per stretch, as the question(s) the Chair's text asked, word for
    word (the generic words when it asked none); True when the Chair is to be sent back for it. A question on record
    is never written over; the generic words are, silently, once a question is asked."""
    recorded = resolve.field(run, "waiting")
    if any(row.get("state") == "running" for row in seats.rows(run)):
        return False                               # a seat works
    if recorded:                                   # the wait was recorded when it was asked for
        if recorded == UNSAVED and _asked(tail):
            with contextlib.suppress(state_write.StateError):
                state_write.change(run, ["waiting=" + _asked(tail)])
        return False
    if tail.get() is not None:
        from council.commands import turn_tail
        if turn_tail.background_out(tail.get()):
            return False                           # the Chair waits on its own background task, not on the user
    mark = nudges.stretch(run)
    if nudges.reminded(run, mark):
        return False                               # sent back once in this stretch already
    try:
        state_write.change(run, ["waiting=" + _asked(tail)] if _asked(tail) else [WAITS])
    except state_write.StateError:
        return False
    nudges.mark_wait(run, mark)
    return True


def _asked(tail: Lazy) -> str:
    """The question(s) the Chair asked since the owner's last message, redacted, on one line; '' for none or no
    transcript."""
    if tail.get() is None:
        return ""
    from council.commands import turn_tail
    from council.records import redact
    return redact.said(turn_tail.asked(tail.get())).strip()


def _say(cards: list[str], waiting: list[str]) -> int:
    said = ""
    if len(cards) > 1:
        said = ("Runs %s made their first dispatch, and the user has not been shown their status: for each, hand the "
                "output of `council status --widget --run <folder>` to a show_widget tool %s, else relay `council "
                "status --run <folder>` — once." % (", ".join(cards), DEFERRED))
    elif cards:
        said = ("Run %s made its first dispatch, and the user has not been shown its status: hand the output of "
                "`council status --widget --run %s` to a show_widget tool %s, else relay `council status --run %s` — "
                "once." % (cards[0], cards[0], DEFERRED, cards[0]))
    if not waiting:
        if said:
            cli.say("Small Council: %s Then end your turn." % said)
        return 2 if said else 0
    at, label = (waiting[0], "run") if len(waiting) == 1 else ("<folder>", "runs")
    cli.say('Small Council: %s%s %s now waits on the user (no seat is working). If you stopped to ask them something: '
            'its wait keeps the question(s) your last message asked, word for word, so a new session can ask them '
            'again; if it holds none, record them (council state waiting="<them, word for word>" --run %s), then — '
            'unless you '
            'already sent the owner an alert for this stop — send the line `council status --line --run %s` prints, '
            'once, with a PushNotification tool %s, and end your turn. If it only waits on a background task, clear it '
            'instead: council state waiting= --run %s.'
            % (said + " " if said else "", label.capitalize() if said else label, ", ".join(waiting), at, at, DEFERRED,
               at))
    return 2
