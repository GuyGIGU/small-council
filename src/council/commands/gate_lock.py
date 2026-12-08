"""One `council gate` per run and code root at a time: the run's own (gates.lock), and one for each build seat's copy
(gates-<seat>.lock, D82), never two in one root. A gate in a copy also takes the run's own lock, waiting for it (up to
20 minutes, said once) rather than refusing, so builders edit together but their checks run one at a time: two test
suites never share a port, a database or a cache. The config's `- copy gates: together` drops that second lock, so
gates in two copies run at once. Two runs in one root write
the same gates/<name>.txt and .json: a real run started `gate --all` twice, the second overwrote the first's output,
and its results became the run's events and its baseline — a test failure that never happened.

The lock is <run>/gates.lock, the mkdir lock of records/locks.py; its owner file holds the holder's process id
(the operating system's, D33), then when it started. A second call never waits unless asked (--wait): it refuses
before it writes anything. The holder releases on every way out, a stop by HUP, INT or TERM too; a lock whose
process is gone is cleared by the next call, which says so."""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

from council import clock
from council.commands import cli, gate_exec
from council.records import locks, owners

WAIT_LIMIT = 1200          # plain --wait queues up to 20 minutes
TRIES = 150
EXITS = {"SIGHUP": 129, "SIGINT": 130, "SIGTERM": 143}
HELD: list[Path] = []


def take(run: str, wait: bool, limit: str = str(WAIT_LIMIT), copy: str = "", together: bool = True) -> None:
    """Hold the run's gate lock (copy: a build seat's own copy's, then, unless together, the run's own too, waited
    for) until release(), or refuse (exit 2) before anything is written. limit is --wait's, in seconds, as given: one
    that is no number refuses at the first wait, as bash's test did."""
    _take(run, "/gates-%s.lock" % copy if copy else "/gates.lock", wait, limit, copy)
    if copy and not together:
        _take(run, "/gates.lock", True, limit if wait else str(WAIT_LIMIT), "", copy)


def _take(run: str, name: str, wait: bool, limit: str, copy: str, queued: str = "") -> None:
    """One lock taken, as take says; queued: the copy whose gate waits for the run's own lock (said once, and its
    time limit said in its own words)."""
    lock, recovery, me = Path(run + name), Path(run + name + ".recover"), str(os.getpid())
    tries = waited = 0
    while True:
        if not recovery.is_dir() and locks.make(lock):
            claimed = locks.claim(lock, me + "\n" + clock.now_sec())  # the owner file decides who holds it, not mkdir
            if claimed == locks.HELD:
                if recovery.is_dir():                             # a reclaimer got in first: yield
                    locks.release(lock)
                    continue
                _hold(lock)
                return
            if claimed == locks.FAILED:
                locks.remove_folder(lock)
                raise cli.Refusal("cannot write the gate lock %s — nothing was started" % lock.as_posix())
        pid, since = _owner(lock)
        if locks.reclaim(lock, recovery, me):
            cli.warn("council: cleared a gate lock left by a call that is no longer running%s"
                     % (" (process %s, started %s)" % (pid, since or "unknown") if pid else ""))
        holder = owners.named(pid) if pid.isdigit() else None
        if holder is not None and owners.holder_alive(holder, lock / "owner"):
            if not wait:
                raise cli.Refusal("checks are already running for this run%s (%s, started %s, process %s) — wait for "
                                  "them to finish; nothing was started (to queue behind them instead: council gate "
                                  "--wait …)" % (" in %s's copy" % copy if copy else "", Path(run).name,
                                                 since or "a moment ago", pid))
            if queued and not waited:
                cli.warn("council: %s's gate waits for the checks already running for this run (process %s, started "
                         "%s) — gates in builders' copies run one at a time; it starts when they finish (up to %s "
                         "seconds)" % (queued, pid, since or "a moment ago", limit))
            waited += 1
            if waited > (int(limit) if limit.isdigit() and limit.isascii() else -1):
                raise cli.Refusal("checks are still running for this run (%s, started %s, process %s) after %s "
                                  "seconds of %s — nothing was started%s"
                                  % (Path(run).name, since or "a moment ago", pid, limit,
                                     "waiting: gates in builders' copies run one at a time" if queued else "--wait",
                                     ". Run the gate again once they finish; `- copy gates: together` in the config "
                                     "lets gates in two copies run at once" if queued else ""))
            time.sleep(1)
            continue
        tries += 1
        if tries >= TRIES:
            raise cli.Refusal("the gate lock is unavailable: %s — nothing was started" % lock.as_posix())
        time.sleep(0.1)


def _owner(lock: Path) -> tuple[str, str]:
    """(pid, since) from the owner file; empty while it is being written or removed — never a stale lock."""
    try:
        with open(str(lock / "owner"), "rb") as handle:
            lines = handle.read(4096).decode("utf-8", "replace").split("\n")
    except OSError:
        return "", ""
    return lines[0], (lines[1] if len(lines) > 1 else "")


def _stopped(number: int, frame: object) -> None:
    raise SystemExit(EXITS.get(signal.Signals(number).name, 128 + number))


def _hold(lock: Path) -> None:
    HELD.append(lock)
    for name in EXITS:
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stopped)


def release() -> None:
    """Every way out: a gate still running goes with this call, then the lock, if it is still this call's."""
    gate_exec.stop_running()
    while HELD:
        lock = HELD.pop()
        if owners.first_line(lock / "owner") == str(os.getpid()):
            locks.release(lock)
