"""The helper's one-line nudges to the Chair on stderr, and the card-due mark."""
from __future__ import annotations

import contextlib
from pathlib import Path

from council.commands import cli, resolve
from council.records import config, run_files
from council.records import home as where

CARD_DUE = "card-due"   # "due" from the first dispatch, "reminded" once the turn-end hook asked; gone once shown.
# Its second line, when there is one, is the card's Status: words as the seat printed them (turn_end reads it).
CARD_BELOW = "the card is below: pass it on to the user in your reply, as it stands"
TOOL = "with a PushNotification tool (it may be a deferred tool: search the tools for it before deciding there is none)"


def waiting_nudge(run: Path, named: bool) -> None:
    """The run now waits on the user: send them the alert line once. named: the call passed --run."""
    at = " --run " + Path(run).name if named else ""
    clears = "Their answer clears the wait at the next stage change, or council state waiting=%s clears it" % at
    if config.notifications_off(where.run_home(run)):
        cli.warn("council: the run now waits on the user. " + clears)
    else:
        cli.warn("council: the run now waits on the user: send the line `council status --line%s` prints, once, %s. %s"
                 % (at, TOOL, clears))


def status_nudge(run: Path, when: str, named: bool) -> None:
    """Show the status card: at the first dispatch (marks card-due, and prints the card itself, council status's own
    text, so the Chair has it to pass on) or the close (with the alert)."""
    at = " --run " + Path(run).name if named or when == "close" else ""
    lead = "first dispatch of this run — show the user its status now, once"
    card = _card(run) if when != "close" else ""
    alert = (" — " + CARD_BELOW) if card else ""
    if when == "close":
        lead = "run closed — show the user its closing card now, once"
        if resolve.field(run, "status") == "complete" and not config.notifications_off(where.run_home(run)):
            alert = ("; then send the owner the line `council status --line%s` prints, once, with a PushNotification "
                     "tool" % at)
    cli.warn("council: %s: hand the output of `council status --widget%s` to a show_widget tool (it may be a deferred "
             "tool: search the tools for it before deciding there is none), else relay `council status%s` — and if the "
             "card fails to render, give that text and carry on%s"
             % (lead, at, at, alert))
    if when != "close":
        status = next((line.split(":", 1)[1].strip() for line in card.splitlines() if line.startswith("Status:")), "")
        mark_card(run, "due" + ("\n" + status if status else ""))
        for line in card.rstrip("\n").splitlines():
            cli.warn(line)


def _card(run: Path) -> str:
    """The run's status card as `council status --run <run>` prints it; '' when it can't be had."""
    from council.commands import script          # the card's view, only at a run's first dispatch (D34)
    try:
        code, said, _ = script.captured("status", ["--run", Path(run).as_posix(), "--home", where.run_home(run)])
    except Exception:  # noqa: BLE001 — a card it can't make leaves the reminder as it was
        return ""
    return said if code == 0 and "Status:" in said else ""


def card_due(run: Path) -> bool:
    """The first line of the run's card-due mark is 'due'."""
    try:
        with open(str(Path(run) / CARD_DUE), "rb") as handle:
            return handle.readline().rstrip(b"\n") == b"due"
    except OSError:
        return False


def mark_card(run: Path, word: str) -> bool:
    """Write the card-due mark ('due' or 'reminded'); False when it can't be written."""
    try:
        (Path(run) / CARD_DUE).write_bytes(word.encode() + b"\n")
    except OSError:
        return False
    return True


def card_status(run: Path) -> str:
    """The card's Status: words the card-due mark keeps on its second line; '' with none."""
    try:
        with open(str(Path(run) / CARD_DUE), "rb") as handle:
            return handle.read(4096).decode("utf-8", "replace").split("\n")[1].strip()
    except (OSError, IndexError):
        return ""


WAIT_MARK = run_files.WAIT_MARK   # the stretch the turn-end hook last sent the Chair back for; a wait over goes too
WAIT_SEEN = "wait-seen"   # the session, the owner's last message and the wait the turn-end hook last saw on record


def stretch(run: Path) -> str:
    """What the run gives a waiting stretch: its phase and status, each seat's state and how many decisions are on
    record. A seat or a state change starts a new stretch, so the reminder may come again; so do a message the owner
    typed (turn_end adds it to the mark) and a wait the run moved past (state_write.clear_waiting drops the mark)."""
    from council.records import seats, state
    content = state.text(run)
    head = state.header(content)
    return "|".join([head.get("phase", ""), head.get("status", ""), str(len(state.decisions(content)))]
                    + sorted("%s:%s" % (row.get("slug", ""), row.get("state", "")) for row in seats.rows(run)))


def reminded(run: Path, mark: str) -> bool:
    """Whether the turn-end hook already sent the Chair back for this stretch (its mark holds mark)."""
    try:
        return (Path(run) / WAIT_MARK).read_bytes().decode("utf-8", "replace").rstrip("\n") == mark
    except OSError:
        return False


def mark_wait(run: Path, mark: str) -> None:
    """The stretch the hook sent the Chair back for; a mark it can't write leaves the reminder as it was."""
    with contextlib.suppress(OSError):
        (Path(run) / WAIT_MARK).write_bytes(mark.encode("utf-8") + b"\n")


def seen(run: Path) -> list[str]:
    """The wait-seen mark's three lines (session, the owner's last message, the wait); [] with none."""
    try:
        lines = (Path(run) / WAIT_SEEN).read_bytes().decode("utf-8", "replace").split("\n")
    except OSError:
        return []
    return lines[:3] if len(lines) >= 3 else []


def mark_seen(run: Path, session: str, said: str, wait: str) -> None:
    """The wait on record and the owner's message it was seen under; a mark it can't write is no mark."""
    with contextlib.suppress(OSError):
        words = "\n".join((session, " ".join(said.split()), " ".join(wait.split()))) + "\n"
        (Path(run) / WAIT_SEEN).write_bytes(words.encode("utf-8"))


def clear_card(run: Path) -> None:
    """The card was shown: the mark goes, silently."""
    with contextlib.suppress(OSError):
        (Path(run) / CARD_DUE).unlink()
