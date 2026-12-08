"""Run one gate: its full output to <run>/gates/<name>.txt, its verdict to <name>.json, one gate.finished event.

In a baseline set a gate's first output is also kept as gates/baseline/<name>.txt, so a later failure can be told
apart from one the untouched code already had. Exit 0 with nothing behind it (no file matched, no test ran, a
test gate that printed nothing) is said, never a plain pass; a hang stopped at its time limit is no pass and no
proof.

Every gate's verdict also names the tree it ran on (git.disk_tree: the files' bytes) and the seat that ran it, so
`gate --all` can take a configured gate's green on the same files instead of running it again (gate_set), and council
check and the receipt can tell a proof or a gate that ran on other files than those on disk now."""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import NamedTuple

from council import clock, git
from council.commands import cli, event_note, gate_exec, gate_output, resolve
from council.records import bytewise, config, gates, verdicts

CMD_SWITCH = re.compile(r"(^|[ \t\n\v\f\r;&|(])([cC][mM][dD](\.[eE][xX][eE])?)([ \t\n\v\f\r]+)"
                        r"/([cCkK])([ \t\n\v\f\r]|$)")
WINDOWS_BASH = os.name == "nt" or sys.platform.startswith(("cygwin", "msys"))


class Call(NamedTuple):
    """What one `council gate` call runs with."""

    run: str               # the run folder, written as the helper writes it (C:/… on Windows)
    home: str
    top: str               # the code root
    given: bool            # a command was given after --
    timeout: int | None    # --timeout, in seconds
    proof: str             # --proof change|preserve, or ''
    baseline: bool         # a baseline set: a gate's first output is kept
    seat: str = "chair"    # who ran it: --seat, else the Chair
    rerun: bool = False    # gate --all --rerun: run a gate already green on this tree
    copy: str = ""         # the build seat whose own copy it runs in (D82): its gates' lock and outputs are their own


class Result(NamedTuple):
    code: int
    empty: int             # 1: 0 files matched · 2: its output says no test ran · 3: a test gate printed nothing
    same: bool             # it failed, naming only the tests that failed at the baseline


def qname(name: str) -> str:
    """A gate name as the user would type it back: quoted when it holds a space or anything unusual."""
    return '"%s"' % name if re.search(r"[^A-Za-z0-9._-]", name) else name


def json_esc(value: str) -> str:
    """A JSON string's inside: \\ and " escaped, and every control character (tab, CR, newline and the rest below
    0x20) a space, so a verdict stays one line of valid JSON and a command reads as verdicts already on disk do."""
    return re.sub("[\x00-\x1f]", " ", value.replace("\\", "\\\\").replace('"', '\\"'))


def windows_command(command: str) -> str:
    """On Git Bash a lone /c is turned into a drive path before cmd sees it, so cmd opens a prompt and exits 0
    without running anything; written //c it survives as /c. Nothing else in the command is touched."""
    return CMD_SWITCH.sub(lambda m: m.group(1) + m.group(2) + m.group(4) + "//" + m.group(5) + m.group(6), command)


def limit(call: Call, name: str) -> tuple[int, str]:
    """This gate's time limit in seconds and where it came from: --timeout; else the largest of three times its
    own green baseline in this run, the config's `- gate time limit:` and 120 s; with neither, 9 minutes for a
    check given its command and 30 for a configured gate."""
    if call.timeout is not None:
        return call.timeout, "set by --timeout"
    baseline = gates.files(Path(call.run), gates.slug(name), baseline=True)[0].as_posix()
    secs = verdicts.number(baseline, "seconds") if verdicts.number(baseline, "exit") == "0" else ""
    seconds, raw = config.gate_time_limit(call.home)
    bad = " (the config's gate time limit '%s' is not a time)" % raw if raw and seconds is None else ""
    if not secs and seconds is None:
        if call.given:
            return 540, "the default for a check given its command, with no green baseline of its own" + bad
        return 1800, "the default, with no green baseline to go by" + bad
    most, why = 120, "the 120s floor"
    if secs:
        why = "3× its %ss green baseline" % secs
        if int(secs) * 3 >= 120:
            most = int(secs) * 3
        else:
            why += ", raised to the 120s floor"
    if seconds is not None and seconds > most:
        most, why = seconds, "the config's gate time limit"
    return most, why + bad


def outputs(call: Call, name: str) -> tuple[Path, Path]:
    """(verdict, output) of a gate run: gates/<name>.*, or gates/<seat>/<name>.* for a gate run in a build seat's own
    copy (D82) — except its own task's proof (before-<n>, after-<n>), which council check reads from gates/."""
    own = call.copy and name in ("before-" + call.copy[5:], "after-" + call.copy[5:])
    return gates.files(Path(call.run), gates.slug(name), under="" if own else call.copy)


def event(run: str, name: str, value: str, detail: str, said: str, copy: str = "") -> None:
    """One gate event (copy: the build seat whose copy it ran in, as `;copy=<seat>`, so the audit judges one gate at a
    time per root); a failure to record it is said on stderr and never changes the gate's result."""
    event_note.append(run, "gate." + ("invalidated" if value == "invalid" else "finished"), name, value,
                      detail + (";copy=" + copy if copy else ""), said)


def run_gate(call: Call, name: str, command: str, configured: bool = False) -> Result:
    """Run one gate and say its result; Result.code is its exit code. Its verdict records the tree it ran on and
    the seat that ran it; configured: the Gates table's row with its own command, which gate --all may reuse."""
    stem = gates.slug(name)
    verdict, out = (path.as_posix() for path in outputs(call, name))
    os.makedirs(str(Path(out).parent), exist_ok=True)
    most, why = limit(call, name)
    tree = git.disk_tree(call.top)
    started = int(time.time())
    code, timed_out = gate_exec.execute(call.top, resolve.field(Path(call.run), "base"),
                                        windows_command(command) if WINDOWS_BASH else command, out, most)
    secs = int(time.time()) - started
    note, empty, zero = "", 0, ""
    if timed_out:                  # said in its own output and verdict, so no reader takes it for a check
        with open(out, "ab") as handle:
            handle.write(("\ncouncil: TIMED OUT after %ss — stopped at its time limit, %ss (%s), with every process it "
                          "started\n" % (secs, most, why)).encode("utf-8", "surrogateescape"))
        note = ', "note": "TIMED OUT after %ss (time limit %ss: %s)", "timed_out": true' % (secs, most, json_esc(why))
    content = gate_output.text(out)
    never = code == 0 and gate_output.never_ran(content)
    if never:
        code, note = 1, ', "note": "cmd opened its prompt and ran nothing"'
    if code == 0:
        empty, zero, note = _nothing(name, command, content)
    if call.proof:
        note += ', "proof": "%s"' % call.proof
    note = _tree(call, name, tree, code == 0 and not note, configured) + note
    line = ('{"gate": "%s", "command": "%s", "exit": %d, "seconds": %d, "when": "%s", "limit": %d%s}\n'
            % (json_esc(name), json_esc(command), code, secs, clock.now_sec(), most, note))
    Path(verdict).write_bytes(line.encode("utf-8", "surrogateescape"))
    fresh = call.baseline and keep_baseline(call.run, stem, out, verdict)
    if code == 0:
        return _passed(call, name, secs, empty, zero)
    from council.commands import gate_failed
    same = gate_failed.said(call, name, Result(code, 0, False), secs, (most, why, timed_out, never, fresh), content)
    return Result(code, 0, same)


def _tree(call: Call, name: str, tree: str, green: bool, configured: bool) -> str:
    """The verdict's tree (the one it started on) and seat. A green counts for its tree only if the files are the
    same once it has run: a gate that changed files git doesn't ignore, or an edit made while it ran, leaves no
    tree on its record. A red keeps its tree; it is never reused (verdicts.green)."""
    if tree and green and git.disk_tree(call.top) != tree:
        tree = ""
        cli.say("note: gate %s — the files changed while it ran (it writes files git doesn't ignore, or something "
                "else edited them), so %s" % (name, "a later gate --all runs it again" if configured else
                                              "its record names no files it ran on"))
    return ', "tree": "%s", "seat": "%s"' % (tree, call.seat)


def _nothing(name: str, command: str, content: str) -> tuple[int, str, str]:
    """(empty, the no-test line, the verdict note) for a gate that exited 0."""
    if any(line.startswith("changed: no files matched") for line in bytewise.records(content, fold=False)):
        return 1, "", ""
    zero = gate_output.zero_tests(content)
    if zero:
        return 2, zero, ', "note": "exit 0, but its output says no test ran"'
    if gate_output.blank(content) and gate_output.is_test_gate(name, command):
        return 3, "", ', "note": "exit 0, but it printed nothing"'
    return 0, "", ""


def keep_baseline(run: str, stem: str, out: str, verdict: str) -> bool:
    """The first output of this gate in a baseline set becomes its baseline; True when it was kept now."""
    kept_verdict, kept_out = gates.files(Path(run), stem, baseline=True)
    if kept_out.is_file():
        return False
    try:
        os.makedirs(str(kept_out.parent), exist_ok=True)
        shutil.copyfile(out, str(kept_out))
        shutil.copyfile(verdict, str(kept_verdict))
    except OSError:
        return False
    return True


def _passed(call: Call, name: str, secs: int, empty: int, zero: str) -> Result:
    said = {1: "pass — but nothing to check (0 files matched)",
            2: 'pass — but nothing ran: its output says "%s" (exit 0, %ss)' % (zero, secs),
            3: "pass — but nothing ran that it shows: it printed nothing (exit 0, %ss)" % secs}
    cli.say("gate %s: %s" % (name, said.get(empty, "pass (exit 0, %ss)" % secs)))
    event(call.run, name, "passed", "exit=0;seconds=%d;empty=%d" % (secs, 1 if empty else 0),
          "gate passed, but its event was not recorded", call.copy)
    return Result(0, empty, False)
