#!/usr/bin/env python3
"""Helper evals for the Small Council — run bin/council against scaffolded git repos.

Needs bash and git; no LLM, no network. Covers:
  - the council home: main checkout, linked worktree, outside git, a bare repository's worktrees;
  - runs: open, update, close, resume; a second in-progress run on one tree refused without --alongside;
    commands that never guess between runs; paused runs; session ids; init creating the home; an old
    open run found behind many newer closed ones, and this tree's run behind many other trees' runs;
    a byte-order mark; a Windows --run path;
  - the change index: files, symbols (code only, shell functions included), callers, tests; files past
    the cap named; renames, non-ASCII names, binaries, nested worktrees, a relative --run;
  - gates judged by exit code, with the command passed intact, and table cells that never shift; one
    gate call per run at a time, a second refused before it writes anything;
  - seat-file collection: ref: proof of reading (paired seats too), caps, broken citations, list-style
    and unreadable index lines, failed and re-dispatched workers;
  - citation and origin checks (single lines, ranges and comma lists); map status; the drift doctor;
  - the agent stop: council cap's standing, cap allow's refusals and record (older runs too), cap check's
    exit codes;
  - the record before work: Full only on the user's go, a build task's third check only after a diagnosis
    or the user's go, cap check's dispatch record, the first status card owed once per run.

Each block of checks belongs to a group (@part below); `--list` prints the groups, `--group NAME` runs
one, and evals/run_all.py runs them side by side. With no options every group runs, in file order.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(ROOT, "bin", "council")
BASH = os.environ.get("COUNCIL_EVAL_BASH") or shutil.which("bash")   # CI's macOS leg: /bin/bash (3.2)
GIT = shutil.which("git")
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="eval", GIT_AUTHOR_EMAIL="eval@example.invalid",
               GIT_COMMITTER_NAME="eval", GIT_COMMITTER_EMAIL="eval@example.invalid")
for var in ("COUNCIL_RUN", "CLAUDE_CODE_SESSION_ID"):   # never inherit the session the eval runs in
    GIT_ENV.pop(var, None)
if os.environ.get("COUNCIL_EVAL_BASH"):                  # a gate's `bash -c` must use that bash too
    GIT_ENV["PATH"] = os.path.dirname(BASH) + os.pathsep + GIT_ENV.get("PATH", "")
GIT_ENV.pop("COUNCIL_ALLOW_NO_HOOKS", None)
GIT_ENV.pop("COUNCIL_ALLOW_PUSH", None)       # the push freeze's escape: the evals set it themselves
sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
results = []


FULL_DETAIL = set()   # checks whose detail is printed whole: every worker's exit code and stderr of a race


def result_line(ok, name, detail):
    cut = None if name in FULL_DETAIL else 400
    return f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail.strip()[:cut]})" if detail and not ok else "")


def check(name, ok, detail="", full=False):
    if full:
        FULL_DETAIL.add(name)
    results.append((ok, name, detail))
    # Printed as it happens: the suite runs the helper hundreds of times (about 17 minutes on Windows
    # Git Bash), and a run that prints nothing until the end is easy to mistake for a stalled one.
    print(result_line(ok, name, detail), flush=True)


def session(sid):
    """The env of Claude Code session sid, marked as one whose SessionStart hook ran (council run open refuses
    a session with no mark). The marks live under the eval's own XDG_CACHE_HOME, set when the blocks start."""
    marks = os.path.join(GIT_ENV["XDG_CACHE_HOME"], "small-council", "sessions")
    os.makedirs(marks, exist_ok=True)
    open(os.path.join(marks, sid), "w").close()
    return {"CLAUDE_CODE_SESSION_ID": sid}


def council(cwd, *args, env=None):
    try:
        p = subprocess.run([BASH, CLI, *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=dict(GIT_ENV, **(env or {})), timeout=120)
    except subprocess.TimeoutExpired:   # one failed check, not a crash that hides every other result
        return 124, "", f"council {' '.join(args)}: still running after 120 s"
    return p.returncode, p.stdout, p.stderr


def council_quoted(cwd, *args):
    """council() for words like *.sh or *.{py,md}: on Windows, Git Bash globs and brace-expands any
    unquoted word of its command line against the cwd, so there every word is passed quoted."""
    if os.name != "nt":
        return council(cwd, *args)
    line = " ".join('"%s"' % a for a in (BASH, CLI) + args)
    p = subprocess.run(line, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=GIT_ENV, timeout=120)
    return p.returncode, p.stdout, p.stderr


def council_together(cwd, *calls):
    """Start several council calls at the same moment; return each one's (exit code, stderr) once all
    have finished. A call still running after 120 s is stopped and reads as exit 124, as in council()."""
    procs = [subprocess.Popen([BASH, CLI, *args], cwd=cwd, env=GIT_ENV, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
             for args in calls]
    finished = []
    for p in procs:
        try:
            err = p.communicate(timeout=120)[1]
            finished.append((p.returncode, err))
        except subprocess.TimeoutExpired:
            p.kill()
            finished.append((124, p.communicate()[1] + " (still running after 120 s)"))
    return finished


def gates_together(cwd, run, names):
    """Start `council gate <name> --run <run> -- true` for every name at the same moment; return each
    one's (exit code, stdout, stderr) once all have finished, as council_together does."""
    return all_finished([subprocess.Popen([BASH, CLI, "gate", name, "--run", run, "--", "true"], cwd=cwd, env=GIT_ENV,
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                          errors="replace") for name in names])


def events_together(cwd, run, names):
    """Append one event per name to the run's stream at the same moment — each from its own Python, through
    the helper's one event writer — and return each one's (exit code, stdout, stderr). Gate calls no longer
    contend for the events lock (a run takes one `council gate` at a time), so the lock's races are driven
    straight through events.append."""
    script = ("import sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nfrom council.records import events\n"
              "events.append(Path(sys.argv[2]), 'gate.finished', sys.argv[3], 'passed', 'exit=0;seconds=0;empty=0')\n")
    return all_finished([subprocess.Popen([sys.executable, "-I", "-c", script, os.path.join(ROOT, "src"), run, name],
                                          cwd=cwd, env=GIT_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          text=True, encoding="utf-8", errors="replace") for name in names])


def all_finished(procs):
    finished = []
    for p in procs:
        try:
            out, err = p.communicate(timeout=120)
            finished.append((p.returncode, out, err))
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
            finished.append((124, out, err + " (still running after 120 s)"))
    return finished


def gates_detail(finished):
    """Every gate worker's exit code, stdout and whole stderr, for a race check's detail."""
    return "\n".join("worker %d: exit %d · stdout %r · stderr %r" % (i, code, out, err)
                     for i, (code, out, err) in enumerate(finished))


def workers_detail(finished, expected=()):
    """Each worker's exit code, then whatever else it said on stderr: first in a check's detail, which
    a race check prints whole (check(..., full=True)) so a rare failure shows every worker."""
    said = []
    for i, (_, err) in enumerate(finished):
        lines = [x for x in err.splitlines() if x.strip() and not any(e in x for e in expected)]
        if lines:
            said.append("worker %d: %s" % (i, " / ".join(lines)))
    return "exit codes %s%s" % ([code for code, _ in finished], "".join("; " + s for s in said))


def git(cwd, *args):
    return subprocess.run([GIT, "-c", "core.autocrlf=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, env=GIT_ENV).stdout.strip()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def append(path, text):
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read(path):
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


def events(run):
    """Parsed event rows, excluding the header."""
    return [line.split("\t") for line in read(os.path.join(run, "events.tsv")).splitlines()[1:]]


def write_plan(run, selected=("chair",), skipped=(), size="squad", risk="medium", complexity="medium",
               uncertainty="medium", verification="independent", estimated_tokens=100000):
    """Complete a run-plan v1 for tests whose subject is later than routing."""
    selected = list(selected)
    if "chair" not in selected:
        selected.insert(0, "chair")
    if size != "solo" and verification != "self" and not any(slug.startswith("verify-") for slug in selected):
        selected.append("verify-plan")
    state = read(os.path.join(run, "session-state.md"))
    mode = re.search(r"^mode:\s*(.+)$", state, re.MULTILINE).group(1).strip()
    rows = [
        ("kind", "id", "field", "value", "reason"),
        ("schema", "plan", "version", "1", "versioned test contract"),
        ("run", "run", "id", os.path.basename(run), "bind this plan to the test run"),
        ("run", "run", "mode", mode, "mode chosen by this test"),
        ("run", "run", "size", size, "sized for this test"),
        ("assessment", "run", "risk", risk, "test fixture risk"),
        ("assessment", "run", "complexity", complexity, "test fixture complexity"),
        ("assessment", "run", "uncertainty", uncertainty, "test fixture uncertainty"),
        ("budget", "run", "agent-cap", "10", "default project cap"),
        ("budget", "run", "estimated-tokens", str(estimated_tokens), "fixture estimate"),
        ("verification", "run", "level", verification, "fixture verification"),
    ]
    for slug in selected:
        role = "chair" if slug == "chair" else ("verifier" if slug.startswith("verify-") else "worker")
        rows.extend([
            ("seat", slug, "disposition", "selected", "needed by this test"),
            ("seat", slug, "role", role, "fixture role"),
            ("context", slug, "level", "focused", "only the fixture context"),
            ("budget", slug, "tool-calls", "15", "small fixture slice"),
        ])
    for slug in skipped:
        rows.extend([
            ("seat", slug, "disposition", "skipped", "no surface in this fixture"),
            ("seat", slug, "role", "worker", "roster seat"),
        ])
    write(os.path.join(run, "run-plan.tsv"), "\n".join("\t".join(row) for row in rows) + "\n")


SKIP_TO_DELIVER = "skip=this test is about what comes after Deliver"


def to_deliver(cwd, *args, env=None):
    """Take a test run straight to Deliver, skip= saying why, for a check whose subject comes after it: a
    run closes complete only once it has come through Deliver. Its plan must be valid (write_plan)."""
    return council(cwd, "state", "phase=deliver", SKIP_TO_DELIVER, *args, env=env)


def slash(p):
    return p.strip().replace("\\", "/").rstrip("/")


def ref(doc):
    return os.path.join(ROOT, "references", doc)


def first_heading(doc):
    return read(ref(doc)).split("\n", 1)[0].lstrip("# ").strip()


def new_repo(base, name):
    repo = os.path.join(base, name)
    os.makedirs(repo)
    git(repo, "init", "-q")
    git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    return repo


def scaffold_case(tmp, name, label="judgment fixture"):
    """A suite case's scaffold.sh run in a new folder under tmp: the case's repo, as a model run would get it. A
    scaffold whose gates run Python is handed this one (COUNCIL_EVAL_PYTHON): python3 can be the Store's stub."""
    repo = os.path.join(tmp, name)
    os.makedirs(repo)
    script = os.path.join(ROOT, "evals", "suite", name, "scaffold.sh")
    proc = subprocess.run([BASH, script], cwd=repo, env=dict(GIT_ENV, COUNCIL_EVAL_PYTHON=slash(sys.executable)),
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    check(label + ": " + name + " scaffolds successfully", proc.returncode == 0, proc.stdout + proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError("cannot check an unscaffolded " + label)
    return repo


def grader_pattern(case, grader, key="pattern"):
    """A suite grader's regex (pattern: or input_match:), as the eval runner reads it."""
    text = read(os.path.join(ROOT, "evals", "suite", case, "graders", grader + ".md"))
    return re.search(r"^%s: '(.+)'$" % key, text, re.MULTILINE).group(1).replace("''", "'")


def unittests(root, *args):
    return subprocess.run([sys.executable, "-B", "-m", "unittest", *args], cwd=root, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", timeout=60)


def small_council_repo(tmp, name, gate_rows):
    """A committed repo whose config holds only a Gates table (with Side effects, so gate --all runs them)."""
    repo = new_repo(tmp, name)
    write(os.path.join(repo, "a.txt"), "a\n")
    write(os.path.join(repo, ".council", "council.config.md"),
          "# Council config — x\nlast-verified: 2026-09-15 @ x\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
          "|---|---|---|---|---|---|---|---|\n" + gate_rows + "\n## Hard rules\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def row(out, slug):
    m = re.search(rf"^{slug}\s.*$", out, re.MULTILINE)
    return m.group(0) if m else ""


def line_of(out, text):
    return next((line for line in out.splitlines() if text in line), "")


def revert_build(tmp, name):
    """A council-implement run with a configured gate, green at its baseline, for a build whose rounds are saved."""
    repo = small_council_repo(tmp, name, "| unit | `echo '1 passed'` | grounding, verify | yes | ok | `true` | none "
                                         "| - |\n")
    write(os.path.join(repo, "src", "calc.sh"), "echo broken\n")
    write(os.path.join(repo, "src", "two.sh"), "echo old\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "code")
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build")
    council(repo, "gate", "--all", "--at", "grounding")
    return repo, run


def comment_build(tmp, name, files, touches):
    """A council-implement run whose input= plan's task 1 owns these files, committed: (repo, run)."""
    repo = small_council_repo(tmp, name, "")
    for path, text in files.items():
        write(os.path.join(repo, path), text)
    write(os.path.join(repo, ".council", "plans", "p.md"), "# Plan\n\n## Task Sequence\n### 1. The task\n| | |\n"
          "|---|---|\n| **Owner** | `%s` |\n| **Touches** | %s |\n" % (touches[0], ", ".join(
              "`%s`" % path for path in touches)))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "code")
    run = council(repo, "run", "open", "council-implement")[1].strip()
    write_plan(run, selected=("task-1",))
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/p.md")
    return repo, run


def built(repo, run, task, files, test, cause="none"):
    """Task <task>, proved and saved: its test red (before-<n>), the files written, the test green (after-<n>),
    then its round saved."""
    command = "bash " + test
    council(repo, "gate", "before-%d" % task, "--", command)
    for path, text in files.items():
        write(os.path.join(repo, path), text)
    council(repo, "gate", "after-%d" % task, "--", command)
    write(os.path.join(run, "report-%d.md" % task), PATCH_HEAD.format(cause=cause, removed="none", extra=""))
    return council(repo, "patch", "save", str(task))


VERDICT_FILE = "# Verification — x\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n| 1 | a | INCOMPLETE | a.py:1 |\n"


def backdated_decision(run, words="go on"):
    """A decision line under Decisions so far dated long before anything in the run (as if carried over)."""
    st = os.path.join(run, "session-state.md")
    write(st, read(st).replace("## Decisions so far\n", '## Decisions so far\n- 2000-01-01 00:00: "%s"\n' % words, 1))


def pack_task(n, title, rows):
    return "### %d. %s\n| | |\n|---|---|\n%s\nWhy.\n\n" % (n, title, "".join("| **%s** | %s |\n" % kv for kv in rows))


def pack_run(tmp, name):
    """A build run on a project with a config (gates, a time limit, hard rules), a map with the one-way table, a
    memory file and a three-task plan; the user's request and a later word in ask.md, and a decision on record."""
    repo = new_repo(tmp, name)
    for path in ("src/pay/charge.py", "src/pay/webhook.py", "src/mail/receipt.py"):
        write(os.path.join(repo, path), "def run():\n    return 1\n")
    write(os.path.join(repo, ".council", "council.config.md"), PACK_CONFIG)
    write(os.path.join(repo, ".council", "map.md"), PACK_MAP)
    write(os.path.join(repo, ".council", "conventions.md"), PACK_MEMORY)
    write(os.path.join(repo, ".council", "plans", "charge.md"),
          "# Council Plan: charge\n## Task Sequence\n" + "".join(PACK_TASKS) + "## Summary\nx\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "pay")
    run = council(repo, "run", "open", "council-implement")[1].strip()
    write_plan(run, selected=("task-2",))
    write(os.path.join(run, "ask.md"), "# Ask — charge once\n## In your words\nCharge the card once, even when the "
          "provider retries the webhook.\nKeep the receipt email.\n## Later, in your words\n- 2026-11-16 10:00: "
          "and log each retry we drop\n")
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/charge.md")
    council(repo, "state", "decision=charge by the idempotency key")
    return repo, run


CONFIG = """# Council config — eval
last-verified: 2026-09-15 @ eval

## Roster
| Seat | Slug | Lens | Surface | Reference | Recast note |
|---|---|---|---|---|---|
| Martin Fowler | fowler | Structure | `src/**` | references/refactoring.md | kept |
| Ghost | ghost | Nothing | `x` | references/does-not-exist.md | a broken reference |
| Kent Beck | fowler | Tests | `tests/**` | references/quality-testing.md | a repeated slug |

## Gates
| Gate | Command | Run at | Mandatory | Checked | Needs | Side effects |
|---|---|---|---|---|---|---|
| ok | `true` | grounding, verify | yes | ok | — | none |
| bad | `echo "Error: boom"; exit 3` | verify | no | ok | — | none |
| must | `exit 4` | grounding | yes | ok | — | none |
| piped | `printf "a|b"` | manual | no | ok | — | none |
| anytime | `true` |  | no | ok |  |  |
| broken | `true` | verify | no | ✗ 2026-09-15: needs a simulator | a simulator | none |
| ship | `echo shipped` | verify | no | ok | — | deploy, network |
| stripe | `echo charged` | verify | no | not probed: needs a live key | STRIPE_SECRET_KEY (credentials) | network |
| leaky | `echo leaked` | verify | no | ok | VPN | bastion | deploy, cost |
| bill | `echo billed` | verify | no | ok | — | billable API calls |
| shifted | echo x | grep x | never | no | ok | — | none |

## Memory
- conventions: .council/conventions.md
"""

def tree_files(repo):
    """Every file outside .git/ and .council/, by its path in the repo, with its bytes."""
    found = {}
    for folder, dirs, files in os.walk(repo):
        rel = os.path.relpath(folder, repo).replace("\\", "/")
        if rel.split("/")[0] in (".git", ".council"):
            dirs[:] = []
            continue
        for name in files:
            with open(os.path.join(folder, name), "rb") as held:
                found[name if rel == "." else rel + "/" + name] = held.read()
    return found


def undone(repo, crlf, build):
    """A build run's restore point, then build(repo), then the undo council restore show prints, each line run in
    order as the owner would (bash, stopping at the first that fails), all under core.autocrlf crlf: what the point
    said, the files at the point and after the undo (line ends as LF, under crlf), show's output, the first failure."""
    git(repo, "config", "core.autocrlf", "true" if crlf else "false")
    council(repo, "run", "open", "council-implement")
    said = council(repo, "restore", "point")
    lf = (lambda files: {path: data.replace(b"\r\n", b"\n") for path, data in files.items()}) if crlf else dict
    before = lf(tree_files(repo))
    build(repo)
    code, out, err = council(repo, "restore", "show")
    failed = "" if code == 0 else "restore show exit %d: %s" % (code, err)
    for step in [line[2:] for line in out.splitlines() if line.startswith("  ")] * (not failed):
        done = subprocess.run([BASH, "-c", step], cwd=repo, capture_output=True, text=True, env=GIT_ENV)
        if done.returncode:
            failed = "%s: exit %d: %s" % (step, done.returncode, done.stderr.strip())
            break
    return {"point": said[1] + said[2], "before": before, "after": lf(tree_files(repo)), "out": out + err,
            "failed": failed}


def symbolic(repo):
    """HEAD's branch ref, or '' when HEAD is detached or git can't say."""
    done = subprocess.run([GIT, "symbolic-ref", "-q", "HEAD"], cwd=repo, capture_output=True, text=True, env=GIT_ENV)
    return done.stdout.strip() if done.returncode == 0 else ""


def committed(repo, path, text, message):
    write(os.path.join(repo, path), text)
    git(repo, "add", "--", path)
    git(repo, "commit", "-q", "-m", message)


def building(repo, *words):
    """council state phase=build …, the run's restore point taken first: a build refuses to start without one."""
    council(repo, "restore", "point")
    return council(repo, *words)


def restore_repo(tmp, name):
    """A committed repo with a council, a build run open, and uncommitted work: a.txt changed, notes.txt untracked."""
    repo = small_council_repo(tmp, name, "")
    write(os.path.join(repo, "b.txt"), "b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "b")
    write(os.path.join(repo, "a.txt"), "a, edited\n")
    write(os.path.join(repo, "notes.txt"), "mine\n")
    run = council(repo, "run", "open", "council-implement")[1].strip()
    return repo, run


def setup_repo(tmp, name, files):
    """A committed repo holding these files, for council init."""
    repo = new_repo(tmp, name)
    for path, text in files.items():
        write(os.path.join(repo, path), text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


def init_checks_named(out):
    """The candidate checks council init detect named, by gate name."""
    return set(re.findall(r"^check: (\S+) · ", out, re.MULTILINE))


def home_files(repo):
    """Every file under .council/ (runs/ left out) and git's exclude list, with its bytes."""
    found = {}
    for top, dirs, names in os.walk(os.path.join(repo, ".council")):
        dirs[:] = [d for d in dirs if d != "runs"]
        for name in names:
            path = os.path.join(top, name)
            with open(path, "rb") as handle:
                found[os.path.relpath(path, repo)] = handle.read()
    exclude = os.path.join(repo, ".git", "info", "exclude")
    if os.path.isfile(exclude):
        with open(exclude, "rb") as handle:
            found["exclude"] = handle.read()
    return found


PARALLEL_GATES = ("| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
                  "|---|---|---|---|---|---|---|---|\n| unit | `true` | grounding, verify | yes | ok | `true` | none | - |\n")


def parallel_build(tmp, name, builders="", plan_tasks=None):
    """A build run on a committed repo whose plan's tasks build apart or together (D82): (repo, run). The default
    tasks: 1 a.py; 2 b.py; 3 a.py, after 1; 4 the folder game/tests; 5 game/tests/x.py; 6 'one scenario'."""
    repo = new_repo(tmp, name)
    for path in ("a.py", "b.py", "game/tests/x.py"):
        write(os.path.join(repo, path), "first = 1\nsecond = 2\nthird = 3\n")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n"
          "- agent cap: 30\n" + builders + "\n## Gates\n" + PARALLEL_GATES)
    write(os.path.join(repo, ".council", "plans", "p.md"), "# Plan\n\n## Task Sequence\n" + "".join(
        pack_task(n, "Task %d" % n, [("Owner", "x"), ("Touches", touches), ("Depends on", after)])
        for n, touches, after in plan_tasks or (
            (1, "`a.py`", "—"), (2, "`b.py`", "—"), (3, "`a.py`", "1"), (4, "`game/tests`", "—"),
            (5, "`game/tests/x.py` (new)", "—"), (6, "one scenario", "—"))))
    write(os.path.join(repo, ".gitignore"), ".council/runs/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    run = council(repo, "run", "open", "council-implement", env=session("s" + name))[1].strip().splitlines()[-1]
    write_plan(run, selected=tuple("task-%d" % n for n, _, _ in plan_tasks or [(n, 0, 0) for n in range(1, 7)]))
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/p.md")
    return repo, run


def copy_of(run, task):
    """Where task <task>'s copy is, as copies.tsv records it ('' with none on record)."""
    rows = [line.split("\t") for line in read(os.path.join(run, "copies.tsv")).splitlines()[1:]]
    return next((os.path.normpath(row[1]) for row in rows if row[0] == "task-%d" % task and len(row) > 1), "")


def built_in_copy(repo, run, task, path, text, cause="none"):
    """Task <task>'s builder in its copy: the file written there, its report, its seat running, its round saved."""
    write(os.path.join(copy_of(run, task), path), text)
    write(os.path.join(run, "report-%d.md" % task), PATCH_HEAD.format(cause=cause, removed="none", extra=""))
    council(repo, "seat", "task-%d" % task, "running", "agent=b%d" % task)
    return council(repo, "patch", "save", str(task))


PARTS = []                   # (group, block), in file order
ALONE = {"timing"}           # groups that must run with nothing else running (see evals/run_all.py)


def part(group):
    """Adds the block below to a group. A group runs in one process, its blocks in file order, and
    what one block leaves for a later one (a repo, a run) stays inside its group, so each group runs
    on its own. With no options every block runs, in file order, in this one process."""
    def add(block):
        PARTS.append((group, block))
        return block
    return add


@part("runs")
def runs_open(tmp):
    """The main scaffolded repo: its council home, its first run, the run's state and routing."""
    global repo, top, plain, run   # later "runs" blocks carry on with these
    repo = new_repo(tmp, "repo")
    write(os.path.join(repo, "src", "stats.py"),
          "def average(values):\n    total = 0\n    for v in values:\n        total += v\n    return total / len(values)\n")
    write(os.path.join(repo, "tests", "test_stats.py"),
          "from src.stats import average\n\ndef test_avg():\n    assert average([1, 2]) == 1.5\n")
    write(os.path.join(repo, "README.md"), "# Stats\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "checkout", "-q", "-b", "feature")
    append(os.path.join(repo, "src", "stats.py"), "\ndef median(values):\n    s = sorted(values)\n    return s[len(s) // 2]\n")
    write(os.path.join(repo, "src", "report.py"), "from src.stats import median\n\ndef summary(xs):\n    return median(xs)\n")
    write(os.path.join(repo, "scripts", "deploy.sh"), "#!/usr/bin/env bash\nship_it() {\n  echo shipping\n}\n")
    append(os.path.join(repo, "tests", "test_stats.py"), "\ndef test_median():\n    assert median([3, 1, 2]) == 2\n")
    append(os.path.join(repo, "README.md"), "Use the median for robust stats.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")
    append(os.path.join(repo, "src", "report.py"), "# uncommitted line\n")
    write(os.path.join(repo, ".council", "council.config.md"), CONFIG)
    write(os.path.join(repo, ".council", ".gitignore"), "runs/\nactive-run\n")
    write(os.path.join(repo, ".council", "conventions.md"), "# Conventions\n")
    top = slash(git(repo, "rev-parse", "--show-toplevel"))

    # Council home
    code, out, _ = council(repo, "home")
    check("home: the repo's .council/", code == 0 and slash(out).lower().endswith("/repo/.council"), out)
    plain = os.path.join(tmp, "plain")
    os.makedirs(plain)
    code, out, _ = council(plain, "home")
    check("home: outside git it is ./.council", code == 0 and slash(out).lower().endswith("/plain/.council"), out)
    # The permission rule for the home's real path, in the form Claude Code matches: //<absolute path>/**,
    # and a Windows drive as /c/… — a rule written //C:/… (what `council home` prints there) never matches.
    _, home_out, _ = council(repo, "home")
    code, out, _ = council(repo, "home", "rule")
    want = slash(home_out)
    if re.match(r"^[A-Za-z]:/", want):
        want = "/" + want[0].lower() + want[2:]
    check("home rule: prints the Edit rule for the council home's real path",
          code == 0 and out.strip() == "Edit(/" + want + "/**)" and ":" not in out.strip()[5:], out)
    code, out, err = council(repo, "home", "rule", "x")
    check("home rule: refuses a word it doesn't take", code == 2 and "doesn't take" in err, out + err)
    # council home rule is Python (src/council/commands/home.py): the rule for a home given here, not found.
    p = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                        "from council.commands import home; print(home.rule(sys.argv[2]))",
                        os.path.join(ROOT, "src"), "C:/Users/Me/My Project/.council"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", env=GIT_ENV)
    check("home rule: a Windows home is written with the drive lower-case and no colon, blanks kept",
          p.stdout.strip() == "Edit(//c/Users/Me/My Project/.council/**)", p.stdout + p.stderr)

    # Opening a run
    code, out, err = council(repo, "run", "open", "nonsense")
    check("run open: rejects an unknown mode", code == 2 and "unknown mode" in err, err)
    code, run, err = council(repo, "run", "open", "council-review", env=session("sess-123"))
    run = run.strip()
    check("run open: prints the new run folder", code == 0 and os.path.isdir(run) and run.endswith("-review"), run + err)
    st = read(os.path.join(run, "session-state.md"))
    check("run open: state starts in-progress at convene", "status: in-progress" in st and "phase: convene" in st, st)
    check("run open: state records the full mode skill name", "mode: council-review" in st, st)
    check("run open: state records the code root", re.search(r"^code-root: .+/repo$", st, re.MULTILINE) is not None, st)
    check("run open: state records Claude Code's session id", "session: sess-123" in st, st)
    check("run open: seats.tsv and seats/ created", os.path.isfile(os.path.join(run, "seats.tsv")) and os.path.isdir(os.path.join(run, "seats")))

    large_memory = new_repo(tmp, "large-memory")
    write(os.path.join(large_memory, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(large_memory, ".council", "conventions.md"), "x" * 30000)
    code, _, err = council(large_memory, "run", "open", "council-review")
    check("run open: a 30 KB project memory warns and points to consolidation",
          code == 0 and "conventions.md is 30 KB" in err and "propose a consolidation" in err, err)
    write(os.path.join(large_memory, ".council", "conventions.md"), "x" * 20000)
    code, _, err = council(large_memory, "run", "open", "council-review", "--alongside")
    check("run open: a 20 KB project memory does not warn", code == 0 and "over the ~25 KB" not in err, err)
    configured_memory = new_repo(tmp, "configured-memory")
    write(os.path.join(configured_memory, ".council", "council.config.md"),
          "# Council config\n## Memory\n- conventions: docs/project-memory.md\n")
    write(os.path.join(configured_memory, "docs", "project-memory.md"), "x" * 65864)
    code, _, err = council(configured_memory, "run", "open", "council-review")
    check("run open: the configured memory file, not only the default, is measured",
          code == 0 and "project-memory.md is 66 KB" in err, err)
    write(os.path.join(configured_memory, ".council", "council.config.md"),
          "# Council config\n## Memory\n- conventions: /docs/project-memory.md\n")
    code, out, err = council(configured_memory, "doctor")
    check("doctor: sizes the memory file council memory and run open read — a configured /docs/… is the repo's own",
          "project-memory.md is 66 KB" in out, out + err)
    write(os.path.join(configured_memory, ".council", "council.config.md"),
          "# Council config\n## Memory\n- Conventions: docs/project-memory.md\n")
    code, out, err = council(configured_memory, "doctor")
    check("doctor: a `Conventions:` key in capitals is no conventions key, so no configured file is sized",
          "project-memory.md is" not in out, out + err)
    lesson = ("# Memory\n## Proposed — awaiting the user's yes/no\n### F-1: a lesson\n**Failure:** f\n"
              "### Notes about it\n<!-- ### F-8: commented -->\n```\n### F-9: an example\n```\n")
    write(os.path.join(configured_memory, ".council", "council.config.md"),
          "# Council config\n## Memory\n- conventions: docs/small-memory.md\n")
    write(os.path.join(configured_memory, "docs", "small-memory.md"), lesson)
    code, out, err = council(configured_memory, "status")
    check("status: drafted lessons are counted in the configured memory file, as the memory parser reads them — "
          "a note, a commented heading and a fenced example are none",
          code == 0 and "1 drafted lesson waits for your yes or no." in out, out + err)
    plan_path = os.path.join(run, "run-plan.tsv")
    check("run open: creates and stamps a versioned run plan",
          os.path.isfile(plan_path) and "plan-schema: 1" in st and "\t{{MODE}}\t" not in read(plan_path), read(plan_path) + st)
    # The plan template is written with LF line ends on every OS, even from a plugin copy whose template has CRLF
    # (before, only Windows dropped the CRs; Linux and macOS wrote them into run-plan.tsv).
    copy = os.path.join(tmp, "plugin-crlf")
    for folder in ("bin", "src", "references"):
        shutil.copytree(os.path.join(ROOT, folder), os.path.join(copy, folder), ignore=shutil.ignore_patterns("__pycache__"))
    lfs = {}
    for name in ("run-plan.tsv", "run-plan-review.tsv", "review-brief.md", "run-plan-design.tsv", "design-brief.md",
                 "run-plan-postgame.tsv"):
        template = os.path.join(copy, "references", "templates", name)
        with open(template, "rb") as f:
            lfs[name] = f.read().replace(b"\r\n", b"\n")
        with open(template, "wb") as f:
            f.write(lfs[name].replace(b"\n", b"\r\n"))
    crlf_repo = new_repo(tmp, "plan-template-crlf")
    write(os.path.join(crlf_repo, ".council", "council.config.md"), "# Council config\n")
    for mode, files in (("council-postgame", {"run-plan.tsv": "run-plan-postgame.tsv"}),
                        ("council-plan", {"run-plan.tsv": "run-plan-design.tsv", "brief.md": "design-brief.md"}),
                        ("council-review", {"run-plan.tsv": "run-plan-review.tsv", "brief.md": "review-brief.md"})):
        opened = subprocess.run([BASH, os.path.join(copy, "bin", "council"), "run", "open", mode, "--alongside"],
                                cwd=crlf_repo, capture_output=True, env=GIT_ENV, timeout=120)
        for written_name, name in files.items():
            written_path = os.path.join(opened.stdout.decode("utf-8").strip(), written_name)
            written = b""
            if os.path.isfile(written_path):
                with open(written_path, "rb") as f:
                    written = f.read()
            # {{BOOK}} is the book's first three pages, a line each (two more); a review's two {{BUILD…}} lines, its
            # {{HEALTH}}, {{POSTGAME}}, {{AUDIT}} and {{AUDIT_READERS}} lines are taken out (six fewer, D56, D65, D71,
            # D75); the designer's brief has none of them (D60)
            grown = {"design-brief.md": 2, "review-brief.md": -4}.get(name, 0)
            check("run open %s: a CRLF %s template is written with LF line ends, on every OS" % (mode, name),
                  opened.returncode == 0 and b"\r" not in written
                  and written.count(b"\n") == lfs[name].count(b"\n") + grown,
                  opened.stderr.decode("utf-8", "replace") + repr(written[:200]))
    # A review opens with its fixed plan and its brief (D48): the plan valid untouched, the brief with every {{…}}
    # filled and both role texts word for word; a missing brief template is refused as a missing plan template is.
    review_repo = new_repo(tmp, "review-opens")
    write(os.path.join(review_repo, ".council", "council.config.md"), "# Council config\n")
    code, review_run, err = council(review_repo, "run", "open", "review")
    review_run = review_run.strip()
    brief = read(os.path.join(review_run, "brief.md")) if code == 0 else ""
    roles = re.findall(r"(?m)^(?:> .*\n)+", read(os.path.join(ROOT, "references", "templates", "review-brief.md")))
    plan_code, plan_out, plan_err = council(review_repo, "run", "plan", "check")
    check("run open review: its plan passes council run plan check untouched — squad, the reader and the runner",
          code == 0 and plan_code == 0 and "squad" in plan_out and
          "seat\treader\trole\tworker" in read(os.path.join(review_run, "run-plan.tsv")) and
          "seat\trunner\trole\tworker" in read(os.path.join(review_run, "run-plan.tsv")), plan_out + plan_err + err)
    check("run open review: brief.md has no {{ left — the run, its folder, the code root and the home filled — and "
          "both role texts word for word",
          "{{" not in brief and brief.startswith("# Brief — %s\n" % os.path.basename(review_run)) and
          ("Run: %s ·" % review_run) in brief and
          ("Council home: %s ·" % os.path.dirname(os.path.dirname(review_run))) in brief and
          re.search(r"^Code root: .+/review-opens ·", brief, re.MULTILINE) is not None and
          len(roles) == 2 and all(role in brief for role in roles), brief[:600] + err)
    code, plan_run, err = council(review_repo, "run", "open", "context-core", "--alongside")
    check("run open: the old engine's mode, context-core, is no mode now (D76) — refused, naming the modes there are",
          code == 2 and "unknown mode 'context-core'" in err and "council-review" in err and not plan_run.strip(),
          plan_run + err)
    os.remove(os.path.join(copy, "references", "templates", "review-brief.md"))
    missing = subprocess.run([BASH, os.path.join(copy, "bin", "council"), "run", "open", "council-review", "--alongside"],
                             cwd=crlf_repo, capture_output=True, env=GIT_ENV, timeout=120)
    check("run open review: a missing brief template is refused, naming it, as a missing plan template is",
          missing.returncode == 2 and b"brief template is missing: " in missing.stderr and
          b"review-brief.md" in missing.stderr, missing.stderr.decode("utf-8", "replace"))
    first_events = events(run)
    check("run open: stamps and writes the first structured event",
          "events-schema: 1" in st and len(first_events) == 1 and
          first_events[0][0:2] == ["1", "1"] and first_events[0][3:6] == ["run.opened", "run", "council-review"],
          read(os.path.join(run, "events.tsv")))
    code, out, err = council(repo, "run", "events", "check")
    check("run events check: accepts the opened stream", code == 0 and "1 event(s)" in out, out + err)
    code, out, err = council(repo, "run", "events", "show")
    check("run events show: renders the first event and its detail",
          code == 0 and "run.opened  run → council-review  (phase=convene)" in out, out + err)
    # One rule on every OS (bytewise.records): a CR right before a newline is dropped, so a CRLF stream prints
    # without CRs on Linux and macOS too (before, only Windows dropped them).
    stream = os.path.join(run, "events.tsv")
    with open(stream, "rb") as f:
        lf_stream = f.read()
    with open(stream, "wb") as f:
        f.write(lf_stream.replace(b"\n", b"\r\n"))
    shown = subprocess.run([BASH, CLI, "run", "events", "show"], cwd=repo, capture_output=True, env=GIT_ENV, timeout=120)
    with open(stream, "wb") as f:
        f.write(lf_stream)
    check("run events show: a CRLF events.tsv is shown with no CR in its lines, on every OS",
          shown.returncode == 0 and "run.opened  run → council-review  (phase=convene)\n".encode("utf-8") in shown.stdout
          and b"\r" not in shown.stdout, repr(shown.stdout) + shown.stderr.decode("utf-8", "replace"))
    # The bare plan form (references/templates/run-plan.tsv, what a missing plan is restored from) is incomplete on
    # purpose: a run whose plan is that form goes nowhere until its placeholders are filled.
    starter = new_repo(tmp, "starter-plan")
    write(os.path.join(starter, ".council", "council.config.md"), "# Council config\n")
    starter_run = council(starter, "run", "open", "council-implement")[1].strip()
    write(os.path.join(starter_run, "run-plan.tsv"), read(os.path.join(ROOT, "references", "templates", "run-plan.tsv")))
    code, out, _ = council(starter, "run", "plan", "check")
    check("run plan check: the bare plan form is intentionally incomplete", code == 1 and "replace the placeholder" in out, out)
    code, out, err = council(starter, "state", "phase=work")
    check("state: refuses to enter Work while the run plan is invalid",
          code == 2 and "cannot advance to work" in err and "phase: convene" in read(os.path.join(starter_run, "session-state.md")), out + err)
    code, out, err = council(starter, "state", "phase=build")
    check("state: refuses to enter an implement Build while the run plan is invalid",
          code == 2 and "cannot advance to build" in err and "phase: convene" in read(os.path.join(starter_run, "session-state.md")), out + err)

    # State
    code, out, _ = council(repo, "state", "phase=prepare", "next=build the index")
    st = read(os.path.join(run, "session-state.md"))
    check("state: updates header fields", code == 0 and "phase: prepare" in st and "next: build the index" in st, st)
    check("state: the phase transition gets one event",
          len(events(run)) == 2 and events(run)[1][3:7] == ["run.phase_changed", "run", "prepare", "from=convene"],
          read(os.path.join(run, "events.tsv")))
    code, _, err = council(repo, "state", "status=bogus")
    check("state: rejects an invalid status", code == 2, err)
    code, _, err = council(repo, "state", "no-equals-sign")
    check("state: rejects a bare word", code == 2, err)
    # A stage name is checked: a typo skipped the plan check, and an empty one wrote an event row that
    # failed the stream for good.
    for bad_phase in ("", "Brief", "working"):
        code, _, err = council(repo, "state", "phase=" + bad_phase, "next=never written")
        st = read(os.path.join(run, "session-state.md"))
        check(f"state: refuses the stage name {bad_phase!r} and writes nothing, not even the other keys",
              code == 2 and "is not a stage" in err and "phase: prepare" in st and "never written" not in st, err + st)
    code, out, err = council(repo, "run", "events", "check")
    check("state: refused stage names leave the event stream valid, with no row for them",
          code == 0 and len(events(run)) == 2, out + err)
    steps = new_repo(tmp, "init-steps")
    write(os.path.join(steps, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- notifications: off\n")
    council(steps, "run", "open", "council-init")
    code, out, err = council(steps, "state", "phase=propose")
    code2, _, err2 = council(steps, "state", "phase=Propose")
    check("state: an init run may name its own steps in lower case, never with capitals",
          code == 0 and "phase propose" in out and code2 == 2 and "is not a stage" in err2, out + err + err2)
    # Waiting on the user: the helper reminds the Chair to alert them, once per question (the step was
    # never taken in 33 real sessions), unless the project turned alerts off.
    code, _, err = council(steps, "state", "waiting=Which export cap?")
    check("state: with notifications off, a waiting question prints no alert reminder",
          code == 0 and "PushNotification" not in err, err)
    council(steps, "state", "waiting=")
    write(os.path.join(steps, ".council", "council.config.md"), "# Council config\n")
    code, _, err = council(steps, "state", "waiting=Which export cap?")
    code2, _, err2 = council(steps, "state", "waiting=Which export cap?", "next=wait")
    council(steps, "state", "waiting=")
    check("state: a run that starts waiting on the user is told once to send the alert with a PushNotification "
          "tool, which may be a deferred one",
          code == 0 and "waits on the user" in err and "PushNotification" in err and "deferred tool" in err
          and code2 == 0 and "PushNotification" not in err2, err + " | " + err2)

    write_plan(run, selected=("fowler", "beck", "gone"), skipped=("ghost",))
    code, out, err = council(repo, "run", "plan", "check")
    check("run plan check: accepts a complete plan and counts selected agents",
          code == 0 and "5 selected, 1 skipped" in out and "4 agent run(s) of cap 10" in out, out + err)
    code, out, err = council(repo, "state", "phase=work")
    check("state: enters Work once the run plan is valid", code == 0 and "phase work" in out, out + err)
    code, out, err = council(repo, "run", "plan", "show")
    check("run plan show: explains routing, context, budgets and verification",
          code == 0 and "selected — fowler" in out and "skipped — ghost" in out and "verification: independent" in out, out + err)
    good_plan = read(plan_path)
    for bad in ("0", "-1", "many"):
        write(plan_path, good_plan + "budget\trun\ttoken-ceiling\t{}\towner limit\n".format(bad))
        code, out, _ = council(repo, "run", "plan", "check")
        check("run plan check: refuses invalid token ceiling " + bad,
              code == 1 and "token-ceiling must be a positive integer" in out, out)
    # A figure is 1 to 12 plain digits (cells.optional_number): 13 digits is no number (before, it was valid).
    write(plan_path, good_plan.replace("\testimated-tokens\t100000\t", "\testimated-tokens\t" + "1" * 13 + "\t"))
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: a 13-digit estimated-tokens is refused as no integer",
          code == 1 and "estimated-tokens must be a non-negative integer" in out, out)
    write(plan_path, good_plan)

    # route recommend was removed in 1.2.0 (D44): refused as an unknown command, naming what to do instead.
    route_before = {os.path.relpath(os.path.join(folder, name), run):
                    Path(folder, name).read_bytes()
                    for folder, _, names in os.walk(run) for name in names}
    for words in (("route",), ("route", "recommend", "--task", "Fix a typo in README"),
                  ("route", "recommend", "--task", "x", "--mode", "council-review", "--budget-tokens", "1000")):
        code, out, err = council(repo, *words)
        check("%s: refused as removed, naming the run plan and its check instead" % " ".join(words[:2]),
              code == 2 and not out and err.startswith("council: unknown command 'route' — removed in 1.2.0") and
              "council run plan check" in err and "- estimates:" in err, out + err)
    route_after = {os.path.relpath(os.path.join(folder, name), run):
                   Path(folder, name).read_bytes()
                   for folder, _, names in os.walk(run) for name in names}
    check("route: the refusal leaves the run as it was", route_after == route_before and read(plan_path) == good_plan,
          str(set(route_after) ^ set(route_before)))

    append(plan_path, "schema\tplan\tversion\t1\tduplicate for the drill\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: rejects duplicate identities", code == 1 and "duplicate row" in out, out)
    write(plan_path, good_plan.replace("budget\trun\tagent-cap\t10", "budget\trun\tagent-cap\t2"))
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: rejects a roster over its plan cap", code == 1 and "planned agent runs exceed the plan cap" in out, out)
    write(plan_path, good_plan + "budget\tverify-plan\tagent-runs\t8\ta Workflow of eight verifiers\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: a Workflow seat counts every agent it starts — three workers and eight verifiers are 11 of cap 10",
          code == 1 and "11 planned agent runs exceed the plan cap 10" in out, out)
    write(plan_path, good_plan + "budget\tverify-plan\tagent-runs\t7\ta Workflow of seven verifiers\n")
    code, out, _ = council(repo, "run", "plan", "check")
    code_s, shown, _ = council(repo, "run", "plan", "show")
    check("run plan check: agent runs that fit the cap pass, and the plan shows the Workflow's count",
          code == 0 and "10 agent run(s) of cap 10" in out and code_s == 0 and "7 agent runs" in shown, out + shown)
    write(plan_path, good_plan + "seat\tdiagnose-1\tdisposition\tselected\tstuck task\nseat\tdiagnose-1\trole\tdiagnosis\treads the stuck task\n"
                                 "context\tdiagnose-1\tlevel\tfocused\tno\nbudget\tdiagnose-1\ttool-calls\t20\tno\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: a diagnosis seat (the implement loop's read-only worker on a stuck task) is accepted and counts as one agent run",
          code == 0 and "5 agent run(s) of cap 10" in out, out)
    write(plan_path, good_plan + "seat\tcritic\tdisposition\tselected\tno\nseat\tcritic\trole\tcritic\tno\n"
                                 "context\tcritic\tlevel\tfocused\tno\nbudget\tcritic\ttool-calls\t20\tno\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: an unknown role is still refused", code == 1 and "seat role must be chair, worker or verifier" in out, out)
    for bad, want in (("budget\tchair\tagent-runs\t2\tno\n", "the Chair is not an agent run"),
                      ("budget\tverify-plan\tagent-runs\t0\tno\n", "agent-runs must be an integer from 1 to 1000"),
                      ("budget\tghost\tagent-runs\t2\tno\n", "a seat budget belongs only to a selected seat: ghost")):
        write(plan_path, good_plan + bad)
        code, out, _ = council(repo, "run", "plan", "check")
        check("run plan check: agent-runs is refused — " + want, code == 1 and want in out, out)
    write(plan_path, good_plan)
    write(plan_path, "\n".join(line for line in good_plan.splitlines() if "\tchair\t" not in line) + "\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: requires exactly one selected Chair", code == 1 and "select exactly one Chair" in out, out)
    write(plan_path, "\n".join(line for line in good_plan.splitlines() if "\tverify-plan\t" not in line) + "\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: independent verification needs a selected verifier",
          code == 1 and "independent verification needs a selected verifier" in out, out)
    write(plan_path, good_plan.replace("run\trun\tsize\tsquad", "run\trun\tsize\tsolo"))
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: Solo cannot select delegated agents", code == 1 and "Solo must not select" in out, out)
    write(plan_path, "\n".join(line for line in good_plan.replace("run\trun\tsize\tsquad", "run\trun\tsize\tfull").splitlines()
                                if "\tgone\t" not in line) + "\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("run plan check: Full needs a broader selected team", code == 1 and "Full needs at least four" in out, out)
    write(plan_path, good_plan)
    code, out, err = council(repo, "seat", "outsider", "running", "agent=nope")
    check("seat: refuses to start an identity the valid plan did not select",
          code == 2 and "does not mark it selected" in err, out + err)
    # A plan value is read as written, only spaces and tabs trimmed (plan.keyed), never lower-cased: a padded
    # ' selected ' (which the plan check takes) starts its seat, and a level of SELF does not make the run self-checked.
    kv = new_repo(tmp, "plan-values-as-written")
    write(os.path.join(kv, ".council", "council.config.md"), "# Council config\n")
    _, kv_run, _ = council(kv, "run", "open", "council-research")     # a review takes its own check at any level (D49)
    kv_run = kv_run.strip()
    write_plan(kv_run, selected=("hunt",), verification="self")
    kv_plan = os.path.join(kv_run, "run-plan.tsv")
    write(kv_plan, read(kv_plan).replace("seat\thunt\tdisposition\tselected\t", "seat\thunt\tdisposition\t selected \t"))
    code, out, err = council(kv, "seat", "hunt", "running", "agent=h1")
    check("seat: a padded ' selected ' disposition is selected, so the seat starts", code == 0, out + err)
    write(kv_plan, read(kv_plan).replace("verification\trun\tlevel\tself\t", "verification\trun\tlevel\tSELF\t"))
    write(os.path.join(kv_run, "seats", "hunt.md"), "# Hunt\n## Index\n3 · P1 · Principle 1 · a.txt:1 · Expiry\n")
    write(os.path.join(kv_run, "synthesis.md"), "# Synthesis\n## Kept\n1 · P1 · Principle 1 · a.txt:1 · Expiry · state: "
          "OBSERVED · from: hunt#3\n## Cut\n(none)\n")
    write(os.path.join(kv_run, "verify-self.md"), "# Self-check\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | Expiry | CONFIRMED | a.txt:1 |\n")
    council(kv, "evidence", "build", "--run", kv_run)
    code, out, err = council(kv, "evidence", "check", "--run", kv_run)
    check("evidence check: a plan's verification level of SELF is not self, so the Chair's own check stands alone",
          code == 1 and "only the Chair's own check" in out, out + err)

    budget_repo = new_repo(tmp, "spend-ceiling")
    write(os.path.join(budget_repo, ".council", "council.config.md"), "# Council config\n")
    _, budget_run, _ = council(budget_repo, "run", "open", "council-review")
    budget_run = budget_run.strip()
    write_plan(budget_run, selected=("worker",), verification="self", estimated_tokens=420000)
    append(os.path.join(budget_run, "run-plan.tsv"), "budget\trun\ttoken-ceiling\t600000\towner limit\n")
    code, out, err = council(budget_repo, "run", "plan", "check")
    check("spend: a positive optional ceiling is a valid plan row", code == 0, out + err)
    code, out, err = council(budget_repo, "run", "plan", "show")
    check("spend: the checked plan shows the owner's ceiling", code == 0 and "owner ceiling: 600000 tokens" in out, out + err)
    council(budget_repo, "seat", "worker", "running", "agent=a1")
    council(budget_repo, "seat", "worker", "done", "agent=a1", "tokens=300000")
    check("spend: usage below estimate raises no budget event",
          not any(e[3] in ("run.estimate_passed", "run.ceiling_passed") for e in events(budget_run)))
    council(budget_repo, "seat", "worker", "running", "agent=a2")
    code, _, err = council(budget_repo, "seat", "worker", "done", "agent=a2", "tokens=327000")
    check("spend: crossing the ceiling tells the Chair to ask before more work",
          code == 0 and "over its ceiling of 600000" in err and "ask before starting more" in err, err)
    council(budget_repo, "seat", "worker", "done", "agent=a2", "tokens=327000")
    budget_events = [e[3] for e in events(budget_run)]
    check("spend: each estimate and ceiling event is recorded once, even after a repeated report",
          budget_events.count("run.estimate_passed") == 1 and budget_events.count("run.ceiling_passed") == 1,
          budget_events)
    code, out, err = council(budget_repo, "run", "events", "check")
    check("spend: the stream with the two budget events remains valid", code == 0, out + err)
    to_deliver(budget_repo)
    code, out, err = council(budget_repo, "run", "close")
    check("close: with no Chair share in the plan, exact usage is compared with the whole estimate",
          code == 0 and "estimated ~420k (about 49% over)" in out and
          "estimated ~420k (about 49% over)" in read(os.path.join(budget_run, "session-state.md")), out + err)
    million = new_repo(tmp, "spend-million")
    write(os.path.join(million, ".council", "council.config.md"), "# Council config\n")
    _, million_run, _ = council(million, "run", "open", "council-review")
    million_run = million_run.strip()
    write_plan(million_run, selected=("worker",), verification="self", estimated_tokens=1500000)
    council(million, "seat", "worker", "done", "agent=m1", "tokens=1,600,000")
    to_deliver(million)
    code, out, err = council(million, "run", "close")
    check("close: an estimate past a million is written as the total is — ~1.5M, never ~1500k",
          code == 0 and "~1.6M tokens across 1 agent run(s) · estimated ~1.5M (about 7% over)" in out and
          "estimated ~1.5M (about 7% over)" in read(os.path.join(million_run, "session-state.md")), out + err)

    legacy = new_repo(tmp, "legacy-plan")
    write(os.path.join(legacy, ".council", "council.config.md"), "# Council config — legacy plan\n")
    _, legacy_run, _ = council(legacy, "run", "open", "council-review")
    legacy_run = legacy_run.strip()
    os.remove(os.path.join(legacy_run, "run-plan.tsv"))
    write(os.path.join(legacy_run, "session-state.md"), read(os.path.join(legacy_run, "session-state.md")).replace("plan-schema: 1\n", ""))
    os.remove(os.path.join(legacy_run, "events.tsv"))
    write(os.path.join(legacy_run, "session-state.md"), read(os.path.join(legacy_run, "session-state.md")).replace("events-schema: 1\n", ""))
    code, out, err = council(legacy, "run", "events", "check")
    check("legacy run: no event stream is required", code == 0 and "legacy run" in out, out + err)
    write(os.path.join(legacy_run, "events.tsv"), "schema\tseq\tat\ttype\tsubject\tvalue\tdetail\n")
    code, _, err = council(legacy, "run", "events", "check")
    check("run events check: rejects a stream without a schema stamp",
          code == 1 and "without an events-schema stamp" in err, err)
    os.remove(os.path.join(legacy_run, "events.tsv"))
    code, out, err = council(legacy, "seat", "old-worker", "running", "agent=old")
    check("legacy run: a pre-contract run without a plan still works", code == 0 and "old-worker" in out, out + err)
    council(legacy, "run", "close", "--status", "abandoned")
    # The stamp is read by the state's one guarded read: a state over 4 MB (or a link) is not read, and says so.
    huge = new_repo(tmp, "huge-state")
    write(os.path.join(huge, ".council", "council.config.md"), "# Council config\n")
    _, huge_run, _ = council(huge, "run", "open", "council-review")
    huge_run = huge_run.strip()
    append(os.path.join(huge_run, "session-state.md"), "x" * (4 * 1024 * 1024) + "\n")
    code, _, err = council(huge, "run", "events", "check", "--run", os.path.basename(huge_run))
    check("run events check: a state over 4 MB is named, with the next step, not called unstamped",
          code == 1 and "session-state.md is a link, lies outside the run or is over 4 MB" in err
          and "put a plain copy of it, under that size, in its place" in err and "without an events-schema" not in err, err)
    # council state and run resume read the state by the same guarded read, and refuse the same way.
    code, out, err = council(huge, "state", "--run", os.path.basename(huge_run))
    check("state: a state over 4 MB is not printed; the refusal names it and the next step",
          code == 2 and not out and "session-state.md is a link, lies outside the run or is over 4 MB, so council state "
          "does not print it — put a plain copy of it, under that size, in its place" in err, out[:200] + err)
    os.remove(os.path.join(huge_run, "events.tsv"))
    before = read(os.path.join(huge_run, "session-state.md"))
    code, out, err = council(huge, "run", "resume", "--run", os.path.basename(huge_run))
    check("run resume: a state over 4 MB is not resumed, even with no event stream; the refusal names the next step",
          code == 2 and "is over 4 MB, so it is not resumed — put a plain copy of it" in err
          and read(os.path.join(huge_run, "session-state.md")) == before, out + err)
    with open(os.path.join(huge_run, "session-state.md"), "wb") as f:
        f.write(b"\xef\xbb\xbfnote: caf\xe9\n" + before.replace("x" * (4 * 1024 * 1024) + "\n", "").encode("utf-8"))
    shown = subprocess.run([BASH, CLI, "state", "--run", os.path.basename(huge_run)], cwd=huge, capture_output=True,
                           env=GIT_ENV, timeout=120)
    check("state: a state the guard lets through prints from its own bytes, a byte-order mark and a stray byte kept",
          shown.returncode == 0 and shown.stdout.startswith(b"\xef\xbb\xbfnote: caf\xe9\nstatus: in-progress\n"),
          repr(shown.stdout[:80]) + shown.stderr.decode("utf-8", "replace"))

    # A relative --code-root is stored absolute: in a real build every gate exited 97 ("cd" failed) once
    # the Chair's cwd was a worktree, because session-state.md kept the path as typed.
    rel = new_repo(tmp, "relative-root")
    write(os.path.join(rel, ".council", "council.config.md"), "# Council config\n")
    os.makedirs(os.path.join(rel, "sub"))
    code, out, err = council(rel, "run", "open", "council-review", "--code-root", "sub")
    rrun = out.strip().splitlines()[-1] if code == 0 else ""
    stored = ""
    if rrun:
        found = re.search(r"^code-root:\s*(.+)$", read(os.path.join(rrun, "session-state.md")), re.MULTILINE)
        stored = found.group(1).strip() if found else ""
    code2, out2, err2 = council(os.path.dirname(rel), "gate", "probe", "--run", rrun, "--", "true") if rrun else (9, "", "no run")
    same = stored and os.path.normcase(os.path.realpath(stored)) == os.path.normcase(os.path.realpath(os.path.join(rel, "sub")))
    check("run open --code-root: a relative root is stored absolute, so a gate run from another directory still enters it",
          code == 0 and os.path.isabs(stored) and bool(same) and code2 == 0 and "gate probe: pass" in out2,
          "stored=%r · %s%s%s" % (stored, err, out2, err2))
    code, out, err = council(rel, "run", "open", "council-review", "--alongside", "--code-root", "no-such-folder")
    check("run open --code-root: a folder that does not exist is refused", code == 2 and "no such folder" in err, out + err)

@part("timing")
def event_races(tmp):
    event_repo = new_repo(tmp, "event-contract")
    write(os.path.join(event_repo, ".council", "council.config.md"), "# Council config — events\n")
    _, event_run, _ = council(event_repo, "run", "open", "council-review")
    event_run = event_run.strip()
    finished = events_together(event_repo, event_run, [f"parallel-{i}" for i in range(3)])
    code, out, err = council(event_repo, "run", "events", "check", "--run", event_run)
    check("run events: records appended at the same moment get distinct, continuous sequence numbers",
          all(rc == 0 for rc, _, _ in finished) and code == 0 and len(events(event_run)) == 4 and
          {e[4] for e in events(event_run)[1:]} == {"parallel-0", "parallel-1", "parallel-2"},
          out + err + "\n" + gates_detail(finished), full=True)
    event_lock_path = os.path.join(event_run, "events.tsv.lock")
    os.mkdir(event_lock_path)
    write(os.path.join(event_lock_path, "owner"), "99999999\n")
    code, out, err = council(event_repo, "run", "events", "check", "--run", event_run)
    check("run events: reclaims a lock left by a terminated writer",
          code == 0 and "valid" in out and not os.path.exists(event_lock_path), out + err)
    os.mkdir(event_lock_path)
    old_time = time.time() - 30
    os.utime(event_lock_path, (old_time, old_time))
    code, out, err = council(event_repo, "run", "events", "check", "--run", event_run)
    check("run events: reclaims an old lock with no owner file",
          code == 0 and "valid" in out and not os.path.exists(event_lock_path), out + err)

    write_plan(event_run, selected=("racer",))
    os.mkdir(event_lock_path)
    future_time = time.time() + 300  # Hold this test lock while two seat commands contend.
    os.utime(event_lock_path, (future_time, future_time))
    first = subprocess.Popen([BASH, CLI, "seat", "racer", "running", "agent=a", "--run", event_run],
                             cwd=event_repo, env=GIT_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace")
    seat_file = os.path.join(event_run, "seats.tsv")
    deadline = time.monotonic() + 8
    while "racer\trunning\t" not in read(seat_file) and time.monotonic() < deadline:
        time.sleep(0.05)
    first_wrote = "racer\trunning\t" in read(seat_file)
    second = subprocess.Popen([BASH, CLI, "seat", "racer", "done", "agent=a", "--run", event_run],
                              cwd=event_repo, env=GIT_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", errors="replace")
    time.sleep(0.5)
    second_waited = "racer\trunning\t" in read(seat_file)
    os.rmdir(event_lock_path)
    first_result = first.communicate(timeout=120)
    second_result = second.communicate(timeout=120)
    racer_events = [row[5] for row in events(event_run) if row[3:5] == ["seat.updated", "racer"]]
    check("run events: concurrent updates to one seat preserve state and event order",
          first_wrote and second_waited and first.returncode == 0 and second.returncode == 0 and
          racer_events == ["running", "done"] and "racer\tdone\t" in read(seat_file),
          str((first.returncode, first_result, second.returncode, second_result, racer_events, read(seat_file))),
          full=True)
    append(os.path.join(event_run, "events.tsv"), "1\t9\tbroken\n")
    code, out, _ = council(event_repo, "run", "events", "check", "--run", event_run)
    check("run events check: rejects a truncated or discontinuous row", code == 1 and "invalid row" in out, out)
    code, out, _ = council(event_repo, "doctor")
    check("doctor: flags a damaged event stream", "invalid event stream" in out, out)
    os.remove(os.path.join(event_run, "events.tsv"))
    code, _, err = council(event_repo, "run", "events", "check", "--run", event_run)
    check("run events check: a stamped run cannot silently lose its stream", code == 1 and "missing" in err, err)
    code, _, err = council(event_repo, "gate", "after-loss", "--run", event_run, "--", "true")
    check("run events: a later action reports a lost stream instead of silently recreating it",
          code == 0 and "not recorded" in err and not os.path.exists(os.path.join(event_run, "events.tsv")), err)


@part("timing")
def event_lock_stress(tmp):
    """Rounds of six records at once on one run. A call waiting for the events lock once died under set -u
    when the holder released between its look at the owner file and its read, and its event was lost."""
    stress = new_repo(tmp, "event-stress")
    write(os.path.join(stress, ".council", "council.config.md"), "# Council config — event stress\n")
    _, stress_run, _ = council(stress, "run", "open", "council-review")
    stress_run = stress_run.strip()
    trouble = []
    for r in range(4):   # about a second a round on Windows Git Bash; the old lock lost a record about one round in six
        names = [f"r{r}-g{i}" for i in range(6)]
        finished = events_together(stress, stress_run, names)
        got = sorted(e[4] for e in events(stress_run) if e[3] == "gate.finished" and e[4].startswith(f"r{r}-"))
        if got != names or any(rc != 0 or err.strip() for rc, _, err in finished):
            trouble.append("round %d recorded %s\n%s" % (r, got, gates_detail(finished)))
    code, out, err = council(stress, "run", "events", "check", "--run", stress_run)
    check("run events: four rounds of six records at once leave all 24 events; every writer exits 0 and is silent on stderr",
          not trouble and code == 0 and len(events(stress_run)) == 25, out + err + "\n".join(trouble), full=True)


@part("runs")
def python_launcher(tmp):
    """A ported command starts one Python and no probe: the entry refuses a Python older than 3.8 itself
    (exit 85), and bin/council then tries its next candidate, as it does when the Microsoft Store's stand-in
    answers (its 9009, which MSYS reports as 49). With none left it refuses as before (D24). The version
    probe once cost a Python start, and the stand-in 200 ms more, before every ported command."""
    repo = new_repo(tmp, "launcher")
    first, second = ("python", "python3") if os.name == "nt" else ("python3", "python")   # bin/council's order
    log = slash(os.path.join(tmp, "launcher-starts.log"))
    stubs = {
        "old": 'echo "%s old" >> "$LOG"; exit 85\n',
        "stand-in": 'echo "%s stand-in" >> "$LOG"; echo "Python was not found" >&2; exit 49\n',
        "real": 'echo "%%s real" >> "$LOG"; exec "%s" "$@"\n' % slash(sys.executable),
    }
    _, want, _ = council(repo, "home")

    def run(kinds):
        folder = os.path.join(tmp, "launcher-" + "-".join(kinds))
        os.makedirs(folder)
        for name, kind in zip((first, second), kinds):
            path = os.path.join(folder, name)
            write(path, "#!/bin/sh\n" + stubs[kind] % name)
            os.chmod(path, 0o755)
        if os.path.exists(log):
            os.remove(log)
        code, out, err = council(repo, "home", env={"PATH": folder + os.pathsep + GIT_ENV["PATH"], "LOG": log})
        return code, out, err, read(log).splitlines()

    for kind in ("old", "stand-in"):
        code, out, err, starts = run((kind, "real"))
        check("python launcher: a first Python that is %s hands the call to the next one; one start each, no probe"
              % ("older than 3.8" if kind == "old" else "the Microsoft Store's stand-in"),
              code == 0 and out == want and starts == ["%s %s" % (first, kind), "%s real" % second],
              "exit %d · %r · %r · starts %s" % (code, out, err, starts))
    code, out, err, starts = run(("old", "old"))
    check("python launcher: with no Python 3.8 or newer, a ported command refuses as before, naming what to install",
          code == 2 and out == "" and "council home needs Python 3.8 or newer, and none is on PATH" in err
          and starts == ["%s old" % first, "%s old" % second], "exit %d · %r · %r · starts %s" % (code, out, err, starts))


@part("timing")
def lock_unnamed_owner(tmp):
    """An owner line no process could have written (0, past the system's largest id) is no owner (D33): a
    young lock is waited for and the refusal says no holder is named; one 10 s old is taken. Before, Python
    read 0 as dead on Windows and raised a ctypes traceback for an id of 2^32 or more."""
    folder = os.path.join(tmp, "unnamed-lock")
    os.makedirs(folder)
    src = os.path.join(ROOT, "src")
    py_wait = ("import sys\nsys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\n"
               "from council.records import locks, owners\nlock = Path(sys.argv[2])\n"
               "if locks.acquire(lock, int(sys.argv[3])):\n    print('taken')\n    locks.release(lock)\n"
               "else:\n    print(owners.unavailable(lock))\n")
    seen = []
    for line in ("0", str(2 ** 32), "1" + "0" * 30):
        for age in ("young", "old"):
            lock = slash(os.path.join(folder, "%d-%s.lock" % (len(line), age)))
            os.mkdir(lock)
            write(os.path.join(lock, "owner"), line + "\n")
            if age == "old":
                old = time.time() - 30
                os.utime(lock, (old, old))
            p = subprocess.run([sys.executable, "-I", "-c", py_wait, src, lock, "5"], env=GIT_ENV,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            said = (p.stdout + p.stderr).strip()
            ok = (said == "taken" and not os.path.exists(lock) if age == "old"
                  else "(no holder named in it, age " in said and "taken" not in said and os.path.isdir(lock))
            seen.append("owner %s… · %s: %s%s" % (line[:12], age, "ok" if ok else "WRONG ", "" if ok else repr(said)))
    check("lock with an owner no process could have (0, 2^32, 10^30): a waiter waits for a young one, saying no "
          "holder is named, and takes one 10 s old", all(" ok" in s for s in seen), "\n".join(seen), full=True)


@part("timing")
def gate_lock(tmp):
    """One `council gate` per run at a time. A real run started `gate --all` twice: the second copy
    overwrote the first's saved output and was stopped, and its results became the run's events and
    baseline. A second call must refuse before it writes anything."""
    lk = new_repo(tmp, "gate-lock")
    waits = 'echo started; echo x >> ran.log; while [ ! -f go.flag ]; do sleep 0.2; done; echo finished'
    write(os.path.join(lk, ".council", "council.config.md"),
          "# Council config — gate lock\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Needs | Side effects |\n|---|---|---|---|---|---|---|\n"
          f"| tests | `{waits}` | grounding | yes | ok | — | none |\n"
          "| lint | `echo lint-ok` | grounding | yes | ok | — | none |\n")
    _, lrun, _ = council(lk, "run", "open", "council-review")
    lrun = lrun.strip()
    lock, saved = os.path.join(lrun, "gates.lock"), os.path.join(lrun, "gates", "tests.txt")

    def folder():
        """Every file under the run folder with its bytes — what a refused call must leave as it was."""
        seen = {}
        for base, _, names in os.walk(lrun):
            for name in names:
                with open(os.path.join(base, name), "rb") as f:
                    seen[slash(os.path.relpath(os.path.join(base, name), lrun))] = f.read()
        return seen

    first = subprocess.Popen([BASH, CLI, "gate", "--all", "--at", "grounding", "--run", lrun], cwd=lk, env=GIT_ENV,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    deadline = time.monotonic() + 60
    while not (os.path.isfile(os.path.join(lock, "owner")) and "started" in read(saved)) and time.monotonic() < deadline:
        time.sleep(0.1)
    held = read(os.path.join(lock, "owner")).splitlines()
    before = folder()
    second = [council(lk, "gate", "--run", lrun, *args) for args in (
        ("--all", "--at", "grounding"), ("--all", "--at", "verify"), ("tests",), ("lint",),
        ("adhoc", "--", "echo second-copy"))]
    after = folder()
    check("gate lock: while one gate call runs, its lock names the process and when it started",
          len(held) == 2 and held[0].isdigit() and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", held[1]) is not None,
          str(held))
    check("gate lock: a second gate call for the same run — the set again, another stage, the same gate, another gate, "
          "an ad-hoc one — is refused with exit 2 and says which run, since when, and that nothing was started",
          len(held) == 2 and all(code == 2 and out == "" and "checks are already running for this run" in err
                                 and os.path.basename(lrun) in err and "started " + held[1] in err
                                 and "wait for them to finish; nothing was started" in err for code, out, err in second),
          "\n".join("exit %d · stdout %r · stderr %r" % s for s in second), full=True)
    check("gate lock: a refused call writes nothing — no output file touched, no event, no baseline, no new file",
          after == before and sorted(n for n in after if n.startswith("gates/")) == ["gates/tests.txt"]
          and after.get("gates/tests.txt") == b"started\n" and len(events(lrun)) == 1,
          "changed: %s" % sorted(n for n in set(before) | set(after) if before.get(n) != after.get(n)), full=True)
    check("gate lock: the refusal names --wait as the way to queue behind the running call",
          all("council gate --wait" in err for _, _, err in second), "\n".join(err for _, _, err in second))
    waiter = subprocess.Popen([BASH, CLI, "gate", "--wait", "lint", "--run", lrun], cwd=lk, env=GIT_ENV,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    time.sleep(2)
    still_waiting = waiter.poll() is None and folder() == before
    write(os.path.join(lk, "go.flag"), "")
    try:
        outw, errw = waiter.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        waiter.kill()
        outw, errw = waiter.communicate()
        errw += " (still running after 120 s)"
    check("gate lock: `gate --wait` queues behind the running set — writes nothing while it waits, then runs its gate once the lock is free",
          still_waiting and waiter.returncode == 0 and "gate lint: pass" in outw and errw.strip() == "", "waiting=%s exit %s · %r · %r" % (still_waiting, waiter.returncode, outw, errw))
    try:
        out1, err1 = first.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        first.kill()
        out1, err1 = first.communicate()
        err1 += " (still running after 120 s)"
    done = [e[4:6] for e in events(lrun) if e[3] == "gate.finished"]
    check("gate lock: the first call finishes as if nobody had tried — each gate ran once, its own output is the saved "
          "one and the baseline, one event per gate (plus the queued --wait lint) — and its lock is gone",
          first.returncode == 0 and "gates: 2 ran — all pass" in out1 and err1.strip() == ""
          and read(os.path.join(lk, "ran.log")) == "x\n" and read(saved) == "started\nfinished\n"
          and read(os.path.join(lrun, "gates", "baseline", "tests.txt")) == "started\nfinished\n"
          and done == [["tests", "passed"], ["lint", "passed"], ["lint", "passed"]] and not os.path.exists(lock),
          "exit %s · stdout %r · stderr %r · events %s" % (first.returncode, out1, err1, done), full=True)
    code, out, err = council(lk, "gate", "lint", "--run", lrun)
    code2, out2, err2 = council(lk, "gate", "--all", "--at", "grounding", "--run", lrun)
    check("gate lock: gate calls one after another still run, and each leaves no lock behind",
          code == 0 and "gate lint: pass" in out and err.strip() == "" and code2 == 0 and "gates: 2 ran — all pass" in out2
          and err2.strip() == "" and len([e for e in events(lrun) if e[3] == "gate.finished"]) == 6
          and not os.path.exists(lock), out + err + out2 + err2)

    code, out, err = council(lk, "gate", "--wait=abc", "lint", "--run", lrun)
    code2, out2, err2 = council(lk, "gate", "--wait=5", "lint", "--run", lrun)
    check("gate --wait=<seconds>: a non-number is refused before anything runs; a number sets the queue's limit and the gate runs",
          code == 2 and "whole number of seconds" in err and code2 == 0 and "gate lint: pass" in out2, out + err + out2 + err2)
    # A lock whose process is gone is cleared by the next call, which says so in one line.
    os.mkdir(lock)
    write(os.path.join(lock, "owner"), "99999999\n2026-01-01 00:00:00\n")
    code, out, err = council(lk, "gate", "lint", "--run", lrun)
    check("gate lock: a lock left by a process that is gone is cleared, in one line, and the gate runs",
          code == 0 and "gate lint: pass" in out and not os.path.exists(lock)
          and [x for x in err.splitlines() if x.strip()] == [
              "council: cleared a gate lock left by a call that is no longer running "
              "(process 99999999, started 2026-01-01 00:00:00)"], out + err)
    os.mkdir(lock)                                   # a call stopped between taking the lock and signing it
    old_time = time.time() - 30
    os.utime(lock, (old_time, old_time))
    code, out, err = council(lk, "gate", "lint", "--run", lrun)
    check("gate lock: an old lock with no owner file is cleared too",
          code == 0 and "gate lint: pass" in out and "cleared a gate lock" in err and not os.path.exists(lock), out + err)

    # The holder stopped: by a signal it can catch, it releases the lock itself and records no verdict for
    # the stopped gate; killed outright, the next call clears what it left. The owner file names the
    # operating system's process (D33): on Windows a TERM from Git Bash ends a native process outright,
    # so the caught stop is checked where there is one to catch, and the outright kill is taskkill's.
    owner = slash(os.path.join(lock, "owner"))
    before_stop = len(events(lrun))
    if os.name != "nt":
        code, out, err = council(lk, "gate", "stopped", "--run", lrun, "--",
                                 "kill -TERM \"$(head -n 1 '%s')\"; sleep 1; echo went-on" % owner)
        check("gate lock: a gate call stopped by a signal releases its lock and records no result for the stopped "
              "gate", code == 143 and not os.path.exists(lock) and len(events(lrun)) == before_stop
              and not os.path.exists(os.path.join(lrun, "gates", "stopped.json")), "exit %d · %s%s" % (code, out, err))
    kill = "taskkill //F //PID" if os.name == "nt" else "kill -9"
    code, out, err = council(lk, "gate", "killed", "--run", lrun, "--", "%s \"$(head -n 1 '%s')\"" % (kill, owner))
    left = os.path.isdir(lock)
    code2, out2, err2 = council(lk, "gate", "lint", "--run", lrun)
    check("gate lock: a gate call killed outright leaves its lock, and the next call clears it and runs",
          code != 0 and left and len(events(lrun)) == before_stop + 1 and code2 == 0 and "gate lint: pass" in out2
          and "cleared a gate lock left by a call that is no longer running" in err2 and not os.path.exists(lock),
          "killed: exit %d · %s%s · lock left: %s · next: exit %d · %s%s" % (code, out, err, left, code2, out2, err2))

    # Started at the same moment: whichever wins runs; every other either ran after it or was refused
    # whole. Each gate that ran has exactly one event, and none is left half-recorded.
    names = [f"race-{i}" for i in range(4)]
    before_race = len(events(lrun))
    finished = gates_together(lk, lrun, names)
    ran = [name for name, (rc, _, _) in zip(names, finished) if rc == 0]
    raced = sorted(e[4] for e in events(lrun)[before_race:])
    code, out, err = council(lk, "run", "events", "check", "--run", lrun)
    check("gate lock: four gate calls at the same moment — at least one runs, every other runs or is refused whole, and "
          "only the ones that ran leave an event and files",
          ran and all(rc == 0 and "pass" in o and e.strip() == "" or rc == 2 and o == "" and "nothing was started" in e
                      for rc, o, e in finished)
          and raced == sorted(ran) and code == 0 and not os.path.exists(lock)
          and sorted(n[:-4] for n in os.listdir(os.path.join(lrun, "gates")) if n.startswith("race-") and n.endswith(".txt")) == sorted(ran),
          out + err + "\n" + gates_detail(finished), full=True)


@part("runs")
def runs_change_index(tmp):
    # Change index, with an earlier review on disk
    write(os.path.join(repo, ".council", "reviews", "2026-08-01-stats.md"),
          "---\ntitle: Stats review\nkind: review\nareas: src/**\ndate: 2026-08-01\nstatus: final\nrun: 2026-08-01-100000-review\n---\n"
          "# Review — stats\n1 · P2 · Principle 3 · src/stats.py:1 · average divides by zero on an empty list\n")
    write(os.path.join(repo, ".council", "reviews", "2026-08-02-scripts.md"),
          "---\ntitle: Scripts review\nkind: review\nareas:\n  - scripts/**\n  - tools/**\ndate: 2026-08-02\nstatus: final\n---\n"
          "# Review — scripts\nCompare old/src/stats.py with the new one.\n")
    code, out, err = council(repo, "index")
    idx = read(os.path.join(run, "index.md"))
    check("index: succeeds", code == 0 and "index: 5 files" in out, out + err)
    check("index: lists the changed files", all(f"## {f}  (" in idx for f in
          ["src/stats.py", "src/report.py", "scripts/deploy.sh", "README.md", "tests/test_stats.py"]), idx)
    check("index: never lists the council's own files", ".council" not in idx.split("\n", 3)[-1], idx)
    check("index: finds the new symbol", re.search(r"symbols: .*\bmedian\b", idx) is not None, idx)
    check("index: finds shell functions", "symbols: ship_it" in idx, idx)
    readme = idx.split("## README.md", 1)[-1].split("\n## ", 1)[0]
    check("index: text files get hunks but no symbols", "- hunks:" in readme and "- symbols:" not in readme, readme)
    check("index: finds its callers by name", re.search(r"callers: .*src/report\.py:\d+ \(median\)", idx) is not None, idx)
    check("index: finds the covering test", "tests: tests/test_stats.py" in idx, idx)
    check("index: knows a test file by its path", "tests: (this is a test file)" in idx, idx)
    check("index: notes uncommitted changes", "uncommitted" in idx, idx)
    check("index: records the base in the state", re.search(r"^base: [0-9a-f]{40}$", read(os.path.join(run, "session-state.md")), re.MULTILINE) is not None)
    check("index: lists earlier council work on the changed files", "earlier council work on these files: 3 mention(s)" in out
          and "- src/stats.py — reviews/2026-08-01-stats.md:10 — 1 · P2" in idx
          and "src/report.py — reviews/2026-08-01-stats.md — (its areas cover src/**)" in idx, out + idx)
    check("index: a deliverable's areas: may be a YAML list", "scripts/deploy.sh — reviews/2026-08-02-scripts.md — (its areas cover scripts/**)" in idx, idx)
    check("index: a path inside a longer path is not a mention", "reviews/2026-08-02-scripts.md:" not in idx, idx)
    code, out, _ = council(repo, "prior", "README.md")
    check("prior: says so when nothing earlier mentions a path", code == 0 and "no earlier council work" in out, out)
    code, out, _ = council(repo, "prior", "src/report.py")
    check("prior: a deliverable whose areas cover the path counts", "reviews/2026-08-01-stats.md" in out and "areas cover src/**" in out, out)
    pr = new_repo(tmp, "priors")
    write(os.path.join(pr, ".council", "council.config.md"), "# c\n")
    prtop = slash(git(pr, "rev-parse", "--show-toplevel"))
    prv = os.path.join(pr, ".council", "reviews")
    write(os.path.join(prv, "2026-09-01-brace.md"), "---\nareas: webapp/frontend/src/**/*.{js,jsx}\n---\n# r\n")
    write(os.path.join(prv, "2026-09-02-yaml.md"), "---\nareas:\n  - tests/**   # the suites\n---\n# p\n")
    with open(os.path.join(prv, "2026-09-03-bom.md"), "w", encoding="utf-8-sig", newline="\n") as f:
        f.write("---\nareas: docs/** lib/**; tools/**\n---\n# s\n")
    write(os.path.join(prv, "2026-09-04-cites.md"),
          "# m\n1 · P2 · ./scripts/deploy.sh:4 — q\n2 · P2 · api.py.bak shipped\n3 · P2 · res://scripts/ai/role_def.gd:3 — r\n"
          "4 · P3 · webapp\\backend\\main.py:7 — w\n" f"5 · P3 · {prtop}/core/x.py:5 — abs\n")
    code, out, _ = council(pr, "prior", "webapp/frontend/src/App.jsx", "tests/test_a.py", "lib/x.py", "tools/y.sh")
    check("prior: areas may be brace globs, a YAML list with comments, or blank- and semicolon-separated behind a BOM",
          "(its areas cover webapp/frontend/src/**/*.{js,jsx})" in out and "tests/test_a.py — reviews/2026-09-02-yaml.md — (its areas cover tests/**)" in out
          and "lib/x.py — reviews/2026-09-03-bom.md" in out and "tools/y.sh — reviews/2026-09-03-bom.md" in out and "prior: 4 mention(s)" in out, out)
    code, out, _ = council(pr, "prior", "scripts/deploy.sh", "scripts/ai/role_def.gd", "webapp/backend/main.py", "core/x.py")
    check("prior: a mention may start with ./, res:// or the repo's own path, and use backslashes",
          all(f"{q} — reviews/2026-09-04-cites.md:{n} —" in out for q, n in
              [("scripts/deploy.sh", 2), ("scripts/ai/role_def.gd", 4), ("webapp/backend/main.py", 5), ("core/x.py", 6)]), out)
    code, out, _ = council(pr, "prior", "api.py")
    check("prior: a path inside a longer name (api.py.bak) is not a mention", "no earlier council work" in out, out)
    write(os.path.join(prv, "2026-09-05-tab.md"), "# t\n6 · P3 · tabbed.py:2\tthen\tmore words\n")
    code, out, _ = council(pr, "prior", "tabbed.py")
    check("prior: a mentioned line that holds a tab is shown whole",
          "tabbed.py — reviews/2026-09-05-tab.md:2 — 6 · P3 · tabbed.py:2\tthen\tmore words\n" in out, out)
    for i in range(45):
        write(os.path.join(prv, f"2026-07-{i:02d}-many.md"), "---\nareas: src/**\n---\n# many\n")
    code, out, _ = council(pr, "prior", "src/a.py")
    check("prior: past 40 mentions it says how many it left out", out.count("src/a.py — ") == 40 and "prior: 40 of 45 mention(s) shown" in out, out)

@part("collect")
def index_limits(tmp):
    # The change index past its file cap (80 files; lowered here, since 80 take minutes on a busy Windows machine)
    big = new_repo(tmp, "bigchange")
    write(os.path.join(big, "a.txt"), "x\n")
    git(big, "add", "-A")
    git(big, "commit", "-q", "-m", "init")
    git(big, "checkout", "-q", "-b", "big")
    for i in range(1, 5):
        write(os.path.join(big, "core", f"mod_{i:02d}.txt"), f"core {i}\n")
    write(os.path.join(big, "package-lock.json"), "{}\n")
    for i in range(1, 6):
        write(os.path.join(big, "webapp", "backend", f"orders_{i}.py"), f"def place_order_{i}(req):\n    return req\n")
    git(big, "add", "-A")
    git(big, "commit", "-q", "-m", "big")
    write(os.path.join(big, ".council", "council.config.md"), "# Council config — big\n")
    code, brun, _ = council(big, "run", "open", "council-review")
    code, out, err = council(big, "index", env={"COUNCIL_INDEX_CAP": "4"})
    bidx = read(os.path.join(brun.strip(), "index.md"))
    check("index: past the file cap, every other changed file is still named, as a file in scope",
          code == 0 and "## Past the 4-file cap" in bidx
          and all(f"\n## webapp/backend/orders_{i}.py  (added" in bidx for i in range(1, 6)), out + err + bidx[-800:])
    check("index: files past the cap are counted apart from lockfiles, and the output line says so",
          "past the 4-file cap: 5" in bidx and "not indexed: 1 (lockfiles" in bidx and "5 more past the 4-file cap" in out,
          out + bidx[:400])
    # The list of names has a bound of its own: a repo-wide change must not flood the file every seat reads.
    code, out, err = council(big, "index", env={"COUNCIL_INDEX_CAP": "4", "COUNCIL_INDEX_NAMECAP": "2"})
    bidx = read(os.path.join(brun.strip(), "index.md"))
    check("index: past the cap, only the first few files are named one by one; the rest are counted",
          code == 0 and bidx.count("past the 4-file cap: not indexed") == 2
          and "… and 3 more, not named one by one: git diff --name-only" in bidx, out + err + bidx[-600:])

    # The change index: renames, non-ASCII names, untracked binaries, a nested worktree, a relative --run
    uni = new_repo(tmp, "unicode")
    write(os.path.join(uni, "big_module.py"), "".join(f"x_{i} = 1\n" for i in range(1, 301)) + "def load():\n    return 1\n")
    write(os.path.join(uni, "sub", "keep.txt"), "k\n")
    git(uni, "add", "-A")
    git(uni, "commit", "-q", "-m", "base")
    git(uni, "checkout", "-q", "-b", "feat")
    write(os.path.join(uni, "café.py"), "def cafe_price():\n    return 3\n")
    git(uni, "mv", "big_module.py", "core_module.py")
    append(os.path.join(uni, "core_module.py"), "def save():\n    return 2\n")
    git(uni, "add", "-A")
    git(uni, "commit", "-q", "-m", "rename")
    write(os.path.join(uni, "ünï new.py"), "def helper_new():\n    pass\n")
    with open(os.path.join(uni, "new_logo.png"), "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\n")
    git(uni, "worktree", "add", "-q", "-b", "feat-x", os.path.join(uni, ".claude", "worktrees", "feat-x"))
    write(os.path.join(uni, ".council", "council.config.md"), "# Council config — unicode\n")
    code, urun, _ = council(uni, "run", "open", "council-review")
    urun = urun.strip()
    code, out, err = council(uni, "index")
    uidx = read(os.path.join(urun, "index.md"))
    check("index: a non-ASCII file name is indexed as itself, with its lines and symbols",
          "## café.py  (added, +2/-0)" in uidx and "symbols: cafe_price" in uidx
          and "## ünï new.py  (new, untracked, +2/-0)" in uidx, out + err + uidx)
    moved = uidx.split("## core_module.py", 1)[-1].split("\n## ", 1)[0]
    check("index: a renamed file shows only its changed lines, and the path it came from",
          "  (renamed from big_module.py, +2/-0)" in moved and "- hunks: 303-304" in moved, uidx)
    check("index: an untracked binary file is marked binary, with no line count and no warning",
          "## new_logo.png  (new, untracked, binary)" in uidx and "null byte" not in err, err + uidx)
    check("index: a nested worktree's folder is not a changed file", ".claude/worktrees" not in uidx and "index: 4 files" in out, out + uidx)
    code, out, err = council(os.path.join(uni, "sub"), "index", "--run", "../.council/runs/" + os.path.basename(urun))
    check("index --run: a relative run path works from a subfolder", code == 0 and out.startswith("index: 4 files"), out + err)
    # An untracked file's lines are read as every other reader reads them (bytewise.records): a CR before a newline
    # goes on every OS; a last line with no newline keeps its CR, so `last_one()<CR>` defines no name.
    crl = new_repo(tmp, "crlast")
    write(os.path.join(crl, "a.txt"), "x\n")
    git(crl, "add", "-A")
    git(crl, "commit", "-q", "-m", "init")
    write(os.path.join(crl, ".council", "council.config.md"), "# Council config\n")
    with open(os.path.join(crl, "tools.sh"), "wb") as f:
        f.write(b"first() {\r\n  :\r\n}\r\nlast_one()\r")
    with open(os.path.join(crl, "braces.sh"), "wb") as f:
        f.write(b"next_line()\r\n{\r\n  :\r\n}\r\n")
    code, crun, _ = council(crl, "run", "open", "council-review")
    code, out, err = council(crl, "index")
    cidx = read(os.path.join(crun.strip(), "index.md"))
    check("index: an untracked file's unterminated last line keeps its CR, on every OS",
          code == 0 and "- symbols: first\n" in cidx and "last_one" not in cidx, out + err + cidx)
    check("index: a CRLF line `name()` with its brace on the next line names the function, on every OS (Linux and "
          "macOS kept the CR, and named nothing)", code == 0 and "- symbols: next_line\n" in cidx, out + err + cidx)
    staged = new_repo(tmp, "staged")
    write(os.path.join(staged, "a.py"), "a = 1\n")
    git(staged, "add", "-A")
    git(staged, "commit", "-q", "-m", "init")
    git(staged, "checkout", "-q", "-b", "work")
    write(os.path.join(staged, "a.py"), "a = 2\n")
    git(staged, "add", "a.py")
    write(os.path.join(staged, ".council", "council.config.md"), "# Council config — staged\n")
    code, srun, _ = council(staged, "run", "open", "council-review")
    council(staged, "index")
    check("index: a staged-only change is noted as uncommitted", "+ uncommitted changes" in read(os.path.join(srun.strip(), "index.md")),
          read(os.path.join(srun.strip(), "index.md")))

@part("runs")
def runs_gates_and_seats(tmp):
    # Gates
    gates = os.path.join(run, "gates")
    code, out, _ = council(repo, "gates")
    check("gates: lists the configured gates", code == 0 and all(f"\n{g} ·" in "\n" + out for g in ["ok", "bad", "must", "piped", "anytime"]), out)
    check("gates: an empty Run-at cell stays empty (no column shift)", "anytime · true · run at: - · mandatory: no" in out, out)
    check("gates: a pipe inside backticks stays in the command", 'piped · printf "a|b" · run at: manual' in out, out)
    check("gates: shows side effects", "ship · echo shipped · run at: verify · mandatory: no · side effects: deploy, network" in out, out)
    code, out, _ = council(repo, "gate", "ok")
    check("gate: a passing gate exits 0", code == 0 and "pass (exit 0" in out, out)
    code, out, _ = council(repo, "gate", "bad")
    verdict = json.loads(read(os.path.join(gates, "bad.json")) or "{}")
    check("gate: a failing gate returns its own exit code", code == 3 and "FAIL (exit 3" in out, out)
    check("gate: the verdict JSON records the exit code", verdict.get("exit") == 3 and verdict.get("gate") == "bad", str(verdict))
    gate_events = [e for e in events(run) if e[3] == "gate.finished"]
    check("gate: passing and failing commands leave sequenced verdict events",
          len(gate_events) >= 2 and gate_events[-2][4:6] == ["ok", "passed"] and
          gate_events[-1][4:6] == ["bad", "failed"] and "exit=3" in gate_events[-1][6],
          str(gate_events[-2:]))
    check("gate: a failure shows its error line", "Error: boom" in out, out)
    check("gate: saves the full output", "Error: boom" in read(os.path.join(gates, "bad.txt")))
    code, out, _ = council(repo, "gate", "noisy", "--", "for i in $(seq 1 60); do echo step $i; done; echo 'Error: boom at the end'; exit 3")
    check("gate: prints a failure excerpt, not the whole output",
          code == 3 and "Error: boom at the end" in out and "step 30" not in out
          and len(read(os.path.join(gates, "noisy.txt")).splitlines()) == 61, out)
    code, out, _ = council(repo, "gate", "piped")
    check("gate: a quoted pipe in a configured command runs as written", code == 0 and read(os.path.join(gates, "piped.txt")) == "a|b", out)
    code, out, _ = council(repo, "gate", "adhoc", "--", "echo hi")
    check("gate: runs an ad-hoc command after --", code == 0 and "gate adhoc: pass" in out, out)
    code, out, _ = council(repo, "gate", "quoted", "--", 'echo "a  b" && exit 5')
    verdict = json.loads(read(os.path.join(gates, "quoted.json")) or "{}")
    check("gate: one quoted command keeps its quotes and &&", code == 5 and read(os.path.join(gates, "quoted.txt")) == "a  b\n", out)
    check("gate: the verdict records the command as written", verdict.get("command") == 'echo "a  b" && exit 5', str(verdict))
    code, out, _ = council(repo, "gate", "controls", "--", "echo 'a\x1bb\x0cc\td'")
    try:
        verdict = json.loads(read(os.path.join(gates, "controls.json")) or "{}")
    except ValueError as failure:
        verdict = {"unreadable": str(failure)}
    check("gate: a command holding control characters still leaves a verdict of valid JSON, each one a space",
          code == 0 and verdict.get("command") == "echo 'a b c d'", str(verdict))
    code, out, _ = council(repo, "gate", "words", "--", "printf", "(%s)", "two words")
    check("gate: separate words stay separate arguments", code == 0 and read(os.path.join(gates, "words.txt")) == "(two words)",
          out + read(os.path.join(gates, "words.txt")))
    code, out, _ = council(repo, "gate", "--all", "--at", "verify", "--rerun")   # ok ran green above, on this tree (#68)
    check("gate --all: a failing optional gate doesn't fail the set", code == 0 and "gate bad: FAIL" in out and "gate must" not in out, out)
    check("gate --all --at: a gate with no Run-at value isn't run, and is never silent about it",
          "gate anytime: skipped \u2014 its Run at cell is empty" in out
          and not os.path.isfile(os.path.join(gates, "anytime.txt")), out)
    check("gate --all: skips a gate the config marks not runnable", "gate broken: skipped" in out, out)
    check("gate --all: skips a gate init never probed (it needs credentials)",
          "gate stripe: skipped" in out and not os.path.isfile(os.path.join(gates, "stripe.txt")), out)
    check("gate --all: never runs a gate with deploy, cost or hardware side effects",
          "gate ship: skipped — side effects" in out and not os.path.isfile(os.path.join(gates, "ship.txt")), out)
    check("gate --all: a row whose columns shifted never runs",
          "gate leaky: skipped — its row has" in out and not os.path.isfile(os.path.join(gates, "leaky.txt")), out)
    check("gate --all: runs only side effects on the safe list",
          "gate bill: skipped — side effects: billable API calls" in out and not os.path.isfile(os.path.join(gates, "bill.txt")), out)
    check("gate --all: the verdict line names the pass count, the failures and the skips",
          "gates: 2 ran \u2014 1 pass, 1 FAIL (bad, not mandatory) \u00b7 7 skipped" in out, out)
    check("gate --all --at: a row whose columns shifted is still reported, not filtered away",
          "gate leaky: skipped \u2014 its row has" in out, out)
    code2, out2, _ = council(repo, "gate", "--all", "--at=verify", "--rerun")
    check("gate --all --at=verify: the = form picks the same stage as --at verify",
          code2 == code and out2.strip().splitlines()[-1:] == out.strip().splitlines()[-1:], out2)
    code, out, _ = council(repo, "gate", "ship")
    check("gate <name>: runs a side-effect gate when named, with a warning", code == 0 and "side effects (deploy, network)" in out, out)
    code, out, _ = council(repo, "gate", "--all", "--at", "grounding")
    check("gate --all: a failing mandatory gate fails the set", code == 1 and "a mandatory gate failed" in out, out)
    check("gate --all: the verdict line marks a mandatory failure", "FAIL (must \u2014 mandatory)" in out, out)
    code, out, err = council(repo, "gate", "--all", "--at", "nobody-runs-here")
    check("gate --all --at: a stage that doesn't exist is refused, never a quietly empty set",
          code == 2 and "--at takes grounding or verify" in err, out + err)
    code, _, err = council(repo, "gate", "missing-gate")
    check("gate: an unknown gate name is an error", code == 2 and "no gate named" in err, err)

    # Seats and collect
    write(os.path.join(run, "brief.md"),
          "# Brief — eval\n## Seats\n"
          f"### fowler — Structure (Fowler)\n- ref: {ref('refactoring.md')}\n- out: seats/fowler.md\n- cap: 8 · budget: ~15 tool calls\n"
          f"### beck — Tests (Beck)\n- ref: {ref('quality-testing.md')}\n- out: seats/beck.md\n- cap: 2\n"
          "### gone — Missing\n- ref: none\n"
          "## Seats not called\n- ghost — nothing: no surface\n")
    write(os.path.join(run, "seats", "fowler.md"),
          f"# Fowler — Structure (council-review)\nref: {first_heading('refactoring.md')}\n## Index\n"
          "1 · P2 · Principle 3 · src/stats.py:7-9 · median has no empty guard\n")
    write(os.path.join(run, "seats", "beck.md"),
          "# Beck — Tests (council-review)\nref: not the real title\n## Index\n"
          "1 · P1 · Principle 5 · tests/test_stats.py:3 · no median test\n2 · P2 · Principle 5 · src/stats.py:1 · a\n"
          "3 · P3 · Principle 5 · src/stats.py:99 · a line that doesn't exist\n")
    code, out, _ = council(repo, "seat", "fowler", "running", "agent=a1")
    check("seat: records a running worker", code == 0 and "still working: fowler" in out, out)
    council(repo, "seat", "fowler", "done", "tokens=40000")
    council(repo, "seat", "beck", "running", "agent=a2")
    code, out, _ = council(repo, "seat", "beck", "done", "tokens=35500")
    check("seat: progress line counts done seats (not agents) and tokens", "seats: 2 of 2 done" in out and "~76k tokens so far" in out, out)
    code, out, _ = council(repo, "seat", "ghost", "skipped", "note=no surface")
    check("seat: skipped seats don't count", code == 0 and "seats: 2 of 2 done" in out, out)
    code, _, err = council(repo, "seat", "beck", "sleeping")
    check("seat: rejects an unknown state", code == 2, err)
    code, out, _ = council(repo, "seat", "gone", "failed", "note=timed out")
    check("seat: a failed worker shows in the progress line", "failed: gone" in out, out)
    write(os.path.join(run, "seats", "beck.md"),
          f"# Beck — Tests (council-review)\nref: {first_heading('quality-testing.md')}\n## Index\n"
          "1 · P1 · Principle 5 · tests/test_stats.py:3 · no median test\n")
    write(os.path.join(run, "seats", "gone.md"), "# Gone — Missing (council-review)\nref: none\n## Index\n(none) — nothing in scope\n")
    council(repo, "seat", "gone", "done")
    brief_before = read(os.path.join(run, "brief.md"))
    plan_before = read(os.path.join(run, "run-plan.tsv"))
    write(os.path.join(run, "brief.md"), brief_before.replace("## Seats not called",
          "### verify-1 — Blind verifier\n- ref: none\n- out: verify-1.md\n## Seats not called"))
    append(os.path.join(run, "run-plan.tsv"), "seat\tverify-1\trole\tverifier\tChallenge only\n")
    council(repo, "seat", "verify-1", "queued")
    write(os.path.join(run, "brief.md"), brief_before)
    write(os.path.join(run, "run-plan.tsv"), plan_before)
    council(repo, "seat", "verify-1", "skipped")
    council(repo, "seat", "beck", "running", "agent=a3")
    code, out, _ = council(repo, "seat", "beck", "done", "tokens=10000")
    check("seat: a re-dispatched worker adds its tokens instead of replacing them", "seats: 3 of 3 done" in out and "~86k tokens so far" in out, out)

@part("timing")
def seat_races(tmp):
    # Token counts as the UI shows them; several workers recorded at the same moment
    tk = new_repo(tmp, "tokens")
    write(os.path.join(tk, ".council", "council.config.md"), "# Council config — tokens\n")
    code, trun, _ = council(tk, "run", "open", "council-review")
    trun = trun.strip()
    write_plan(trun, selected=tuple(f"par{i}" for i in range(6)) + ("afterlock",))
    code_k, _, err_k = council(tk, "seat", "hunt", "done", "agent=a1", "tokens=74.3k")
    council(tk, "seat", "beck", "done", "agent=a2", "tokens=1,200")
    council(tk, "seat", "leach", "done", "agent=a3", "tokens=74,304")
    code, out, err = council(tk, "seat", "dodds", "done", "agent=a4", "tokens=lots")
    tseats = read(os.path.join(trun, "seats.tsv"))
    check("seat: a rounded 74.3k is refused (the notification's exact figure is wanted); 1,200 is 1,200 and 74,304 is 74,304",
          code_k == 2 and "rounded" in err_k and "\nhunt\t" not in tseats
          and "\nbeck\tdone\ta2\t1200\t" in tseats and "\nleach\tdone\ta3\t74304\t" in tseats, err_k + tseats)
    council(tk, "seat", "spaced", "done", "agent=a5", "tokens=74 304")
    tseats = read(os.path.join(trun, "seats.tsv"))
    check("seat: a space between digits is a thousands separator, not the end of the number",
          "\nspaced\tdone\ta5\t74304\t" in tseats, tseats)
    check("seat: a tokens= value with no number in it is refused", code == 2 and "tokens" in err and "\ndodds\t" not in tseats, out + err)
    workers = council_together(tk, *[("seat", f"par{i}", "running", f"agent=p{i}", "--run", trun) for i in range(6)])
    tlines = read(os.path.join(trun, "seats.tsv")).splitlines()
    check("seat: six workers recorded at the same moment all succeed and keep six rows, and the header stays first",
          all(code == 0 for code, _ in workers)
          and tlines[:1] == ["slug\tstate\tagent\ttokens\tupdated\tnote\tagents\treported"] and sum(1 for x in tlines if x.startswith("par")) == 6,
          workers_detail(workers) + "\n" + "\n".join(tlines), full=True)
    os.makedirs(os.path.join(trun, "seats.tsv.lock"), exist_ok=True)   # what a killed seat call leaves behind
    started = time.time()
    code, out, err = council(tk, "seat", "afterlock", "running", "agent=a9", "--run", trun)
    took = time.time() - started
    check("seat: a lock a killed call left behind is broken after about ten seconds, not a minute",
          code == 0 and took < 40 and "\nafterlock\t" in read(os.path.join(trun, "seats.tsv")),
          "%.1f s · %s%s" % (took, out, err))

    # The reminder to show the run's status comes once per run: which record is the run's first dispatch
    # is settled under the seat lock.
    fd = new_repo(tmp, "first-dispatch")
    write(os.path.join(fd, ".council", "council.config.md"), "# Council config — first dispatch\n")
    _, fd_run, _ = council(fd, "run", "open", "council-review")
    fd_run = fd_run.strip()
    write_plan(fd_run, selected=tuple(f"w{i}" for i in range(4)))
    workers = council_together(fd, *[("seat", f"w{i}", "running", f"agent=f{i}", "--run", fd_run) for i in range(4)])
    check("seat: of four workers first recorded at the same moment, exactly one call is told to show the run's status",
          all(code == 0 for code, _ in workers) and sum(err.count("first dispatch of this run") for _, err in workers) == 1,
          workers_detail(workers), full=True)

    # Once-only events: whether one is on record is checked under the events lock, so seat records that
    # pass the cap, the estimate and the ceiling together still record each passing once.
    race = new_repo(tmp, "cap-race")
    write(os.path.join(race, ".council", "council.config.md"), "# Council config — once-only events\n")
    _, race_run, _ = council(race, "run", "open", "council-review")
    race_run = race_run.strip()
    write_plan(race_run, selected=("wf", "r0", "r1", "r2", "late"), verification="self", estimated_tokens=505000)
    append(os.path.join(race_run, "run-plan.tsv"), "budget\trun\ttoken-ceiling\t515000\towner limit\n")
    council(race, "seat", "wf", "done", "agent=wf1", "agents=10", "tokens=500000")   # the whole cap, just under both token limits
    workers = council_together(race, *[("seat", f"r{i}", "done", f"agent=x{i}", "tokens=20000", "--run", race_run) for i in range(3)])
    once = ("run.cap_passed", "run.estimate_passed", "run.ceiling_passed")
    kinds = [e[3] for e in events(race_run)]
    check("seat: three workers that pass the cap, the estimate and the ceiling together record each passing once",
          [kinds.count(k) for k in once] == [1, 1, 1],
          "cap, estimate, ceiling events %s; %s" % ([kinds.count(k) for k in once],
                                                    workers_detail(workers, ("over its cap of 10", "over its ceiling of 515000"))),
          full=True)
    council(race, "seat", "late", "done", "agent=x9", "tokens=20000")
    code, out, err = council(race, "run", "events", "check")
    kinds = [e[3] for e in events(race_run)]
    check("seat: a later record past all three limits adds no second passing event, and the stream stays valid",
          [kinds.count(k) for k in once] == [1, 1, 1] and code == 0,
          "cap, estimate, ceiling events %s; %s%s" % ([kinds.count(k) for k in once], out, err))

@part("timing")
def state_races(tmp):
    """State updates at the same moment: session-state.md is rewritten under a lock, so none is lost. Before,
    six at once all said they had succeeded and one key survived."""
    sr = new_repo(tmp, "state-race")
    write(os.path.join(sr, ".council", "council.config.md"), "# Council config — state races\n")
    _, srun, _ = council(sr, "run", "open", "council-review")
    srun = srun.strip()
    workers = []
    for rnd in range(3):
        workers += council_together(sr, *[("state", f"k{rnd}{i}=v", "--run", srun) for i in range(6)])
    st = read(os.path.join(srun, "session-state.md"))
    kept = [f"k{rnd}{i}" for rnd in range(3) for i in range(6) if f"\nk{rnd}{i}: v\n" in st]
    check("state: eighteen updates made six at a time all succeed and all eighteen keys are kept",
          all(code == 0 for code, _ in workers) and len(kept) == 18,
          workers_detail(workers) + "\nkept %d: %s" % (len(kept), " ".join(kept)), full=True)
    lost = []
    for rnd, phase in enumerate(("prepare", "convene", "prepare", "convene")):
        pair = council_together(sr, ("state", f"phase={phase}", "--run", srun), ("state", f"focus=step {rnd}", "--run", srun))
        st = read(os.path.join(srun, "session-state.md"))
        if any(code != 0 for code, _ in pair) or f"\nphase: {phase}\n" not in st or f"\nfocus: step {rnd}\n" not in st:
            lost.append("round %d: %s · %s" % (rnd, workers_detail(pair), st.split("## ")[0].replace("\n", " | ")))
    last_phase = [e[5] for e in events(srun) if e[3] == "run.phase_changed"][-1:]
    code, out, err = council(sr, "run", "events", "check", "--run", srun)
    check("state: a stage change made together with another update keeps both, and the last stage event matches the file",
          not lost and last_phase == ["convene"] and code == 0, "\n".join(lost) + " · last phase event %s · %s%s" % (last_phase, out, err),
          full=True)


@part("timing")
def close_races(tmp):
    """Closes at the same moment (run 2's latent finding: each read "not closed yet" before any wrote, so all
    got through): one closes the run, the others find it closed — the same status says so, another is refused —
    and the stream and the state both hold the one close."""
    bad = []
    for rnd in range(3):
        cr = new_repo(tmp, "close-race-%d" % rnd)
        write(os.path.join(cr, ".council", "council.config.md"), "# Council config — close races\n")
        _, out, _ = council(cr, "run", "open", "council-review")
        run = out.strip().splitlines()[-1]
        name, st = os.path.basename(run), os.path.join(run, "session-state.md")
        write_plan(run, selected=("chair", "w1"))
        council(cr, "seat", "w1", "done", "agent=a1", "tokens=20000")
        to_deliver(cr)
        workers = council_together(cr, *[("run", "close", "--status", s, "--run", name)
                                         for s in ("complete", "abandoned", "complete", "abandoned")])
        closes = [e[5] for e in events(run) if e[3] == "run.closed"]
        status = (re.search(r"^status: (\w+)", read(st), re.MULTILINE) or [None, ""])[1]
        codes = sorted(code for code, _ in workers)
        if closes != [status] or codes != [0, 0, 2, 2] or os.path.exists(os.path.join(run, "close.lock")):
            bad.append("round %d: close events %s · status %s · lock left %s\n%s"
                       % (rnd, closes, status, os.path.exists(os.path.join(run, "close.lock")),
                          workers_detail(workers)))
    check("run close: four closes at once — one goes through; the one with its status says already closed, the others "
          "are refused; one close event, the state agrees with it, and no lock is left", not bad, "\n".join(bad),
          full=True)

@part("collect")
def agent_stop(tmp):
    # The agent stop: council cap says where a run stands, cap allow records the user's go in their words,
    # cap check is the agent gate's decision (hooks/agent-gate.sh) — exit 2 and the reason while stopped.
    stop = new_repo(tmp, "agent-stop")
    write(os.path.join(stop, ".council", "council.config.md"), "# Council config — the agent stop\n- agent cap: 2\n")
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: a council with no run — exit 0, nothing printed", code == 0 and not out and not err, out + err)
    _, stop_run, _ = council(stop, "run", "open", "council-review", env=session("s1"))
    stop_run = stop_run.strip()
    council(stop, "seat", "w1", "done", "agent=a1", "tokens=30000")
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: a run under its cap — exit 0, nothing printed", code == 0 and not out and not err, out + err)
    council(stop, "seat", "w2", "done", "agent=a2", "tokens=30000")
    code, out, err = council(stop, "cap")
    check("cap: the agent runs used against the cap, and that new agents are stopped now",
          code == 0 and "2 of 2 agent runs used" in out and "new agents: stopped" in out, out + err)
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: at the cap — exit 2, the reason on stdout, naming council cap allow",
          code == 2 and out.startswith("Small Council:") and "2 of its 2 agent runs" in out and "council cap allow" in out,
          out + err)
    code, out, err = council(stop, "cap", "check", "--session", "someone-else")
    check("cap check: a run another session drives is not this session's to stop — exit 0", code == 0 and not out, out + err)
    for args, want in ((("cap", "allow", "2"), "needs --user-said"),
                       (("cap", "allow", "2", "--user-said", "   "), "needs --user-said"),
                       (("cap", "allow", "two", "--user-said", "yes"), "a whole number from 1 to 1000"),
                       (("cap", "allow", "0", "--user-said", "yes"), "a whole number from 1 to 1000"),
                       (("cap", "allow", "1001", "--user-said", "yes"), "a whole number from 1 to 1000")):
        code, out, err = council(stop, *args)
        check(f"cap allow: refuses {' '.join(repr(a) for a in args[2:])}", code == 2 and want in err, out + err)
    code, out, err = council(stop, "cap", "allow", "3", "--user-said", "yes\tgo on, three more")
    rows = read(os.path.join(stop_run, "cap-allowances.tsv")).splitlines()
    cells = rows[1].split("\t") if len(rows) == 2 else []
    check("cap allow: records one row (the refused ones none) — used, n, until, and the user's words on one line",
          code == 0 and rows[:1] == ["at\tused\tn\tuntil\tsaid"] and cells[1:] == ["2", "3", "5", "yes go on, three more"],
          "\n".join(rows) + out + err)
    check("cap allow: says how many more agent runs may start, and up to what count",
          "3 more agent run(s) may start, up to 5" in out, out)
    allowed = [e for e in events(stop_run) if e[3] == "run.cap_allowed"]
    check("cap allow: records a run.cap_allowed event", len(allowed) == 1 and allowed[0][4:] == ["run", "3", "used=2;until=5"],
          allowed)
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: after the go — exit 0", code == 0 and not out, out + err)
    code, out, err = council(stop, "cap")
    check("cap: shows the go and how many more agent runs it covers",
          "the user's go allows up to 5" in out and "3 more under the user's go" in out, out + err)
    code, out, err = council(stop, "seat", "w3", "done", "agent=a3", "tokens=30000")
    check("seat: past the cap under the user's go, the note says the go covers it, not to ask again",
          "the user's go covers up to 5" in err and "ask before starting more" not in err, err)
    code, out, err = council(stop, "run", "events", "check")
    check("cap allow: the event stream holding run.cap_allowed stays valid", code == 0 and len(allowed) == 1, out + err)
    # The user's go past the cap lets the plan hold the agent runs it allowed: a real build jammed here, its
    # extra verifier refused by the plan check, and the run unable to move on.
    grow = new_repo(tmp, "agent-stop-plan-go")
    write(os.path.join(grow, ".council", "council.config.md"), "# Council config — plan under a go\n- agent cap: 3\n")
    _, grow_run, _ = council(grow, "run", "open", "council-review")
    grow_run = grow_run.strip()
    grow_plan = os.path.join(grow_run, "run-plan.tsv")
    write_plan(grow_run, selected=("w1", "w2"))                                  # w1, w2 and verify-plan: 3 agent runs
    three = read(grow_plan).replace("budget\trun\tagent-cap\t10", "budget\trun\tagent-cap\t3")
    extra = "".join(f"{k}\tverify-2\t{f}\t{v}\tthe extra check\n" for k, f, v in
                    (("seat", "disposition", "selected"), ("seat", "role", "verifier"), ("context", "level", "focused"),
                     ("budget", "tool-calls", "15")))
    write(grow_plan, three)
    write(os.path.join(grow_run, "verify-plan.md"), "# Verification — plan\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | a | CONFIRMED | a.py:1 |\n")                       # a verifier is done only with its file
    for slug in ("w1", "w2", "verify-plan"):
        council(grow, "seat", slug, "done", f"agent=g-{slug}", "tokens=20000")
    write(grow_plan, three + extra)
    code, out, _ = council(grow, "run", "plan", "check")
    check("run plan check: with no go on record, a fourth agent run past the cap of 3 is refused",
          code == 1 and "4 planned agent runs exceed the plan cap 3 (" in out, out)
    council(grow, "cap", "allow", "2", "--user-said", "yes, two more checks")
    code, out, _ = council(grow, "run", "plan", "check")
    check("run plan check: after the user's go for two more, the extra seat's plan rows pass, and the go is named",
          code == 0 and "4 agent run(s) of cap 3 — past the cap under the user's go, up to 5" in out, out)
    code, out, err = council(grow, "seat", "verify-2", "running", "agent=g-v2")
    code2, out2, err2 = to_deliver(grow)
    check("seat and state: under the go, the extra seat starts and the run moves on", code == 0 and code2 == 0,
          out + err + out2 + err2)
    write(grow_plan, three.replace("budget\trun\tagent-cap\t3", "budget\trun\tagent-cap\t5") + extra)
    code, out, _ = council(grow, "run", "plan", "check")
    check("run plan check: a plan cap raised to the user's go (5) passes", code == 0, out)
    write(grow_plan, three.replace("budget\trun\tagent-cap\t3", "budget\trun\tagent-cap\t6") + extra)
    code, out, _ = council(grow, "run", "plan", "check")
    check("run plan check: a plan cap past the go is refused, naming the configured cap and the go",
          code == 1 and "agent-cap 6 exceeds the configured cap 3 or the user's go up to 5 agent runs" in out, out)
    write(grow_plan, three + extra + extra.replace("verify-2", "verify-3") + extra.replace("verify-2", "verify-4"))
    code, out, _ = council(grow, "run", "plan", "check")
    check("run plan check: planned agent runs past the go are refused, naming the go",
          code == 1 and "6 planned agent runs exceed the plan cap 3 or the user's go up to 5" in out, out)
    old_stop = os.path.join(stop, ".council", "runs", "2026-09-01-100000-review")   # from before event streams and run plans
    write(os.path.join(old_stop, "session-state.md"), "status: in-progress\nmode: council-review\nphase: work\n")
    write(os.path.join(old_stop, "seats.tsv"), "slug\tstate\tagent\ttokens\tupdated\tnote\nhunt\tdone\ta1\t50000\t10:05\t\n"
                                               "beck\tdone\ta2\t50000\t10:07\t\n")
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: an older run opened before plans and agent limits, past its cap on this tree, never stops an agent",
          code == 0 and not out, out + err)
    code, out, err = council(stop, "cap", "--run", "2026-09-01-100000-review")
    check("cap: an older run past its cap says so, and that the stop does not hold for it",
          "2 of 2 agent runs used" in out and "not stopped" in out and "opened before plans and agent limits" in out, out + err)
    old_seats = os.path.join(old_stop, "seats.tsv")
    code, out, err = council(stop, "seat", "gamma", "done", "agents=1", "--run", "2026-09-01-100000-review")
    check("seat: past the cap, an older run's note warns — new agents are not stopped, tell the user",
          "more than the cap of 2" in err and "not stopped" in err and "refused" not in err, err)
    write(old_seats, "slug\tstate\tagent\ttokens\tupdated\tnote\nhunt\tdone\ta1\t50000\t10:05\t\nbeck\tdone\ta2\t50000\t10:07\t\n")
    os.remove(os.path.join(old_stop, "usage.tsv"))                                  # back to the two older rows
    code, out, err = council(stop, "cap", "allow", "1", "--run", "2026-09-01-100000-review", "--user-said", "fine, one more")
    rows = read(os.path.join(old_stop, "cap-allowances.tsv")).splitlines()
    check("cap allow: works on an older run with no events.tsv or run-plan.tsv, and adds no event file",
          code == 0 and len(rows) == 2 and rows[1].split("\t")[1:] == ["2", "1", "3", "fine, one more"]
          and not os.path.exists(os.path.join(old_stop, "events.tsv")), "\n".join(rows) + out + err)
    code, out, err = council(stop, "cap", "check", "--session", "s1")
    check("cap check: with both runs covered — exit 0", code == 0 and not out, out + err)
    # A count is plain digits (cells.leading): an older row's token cell of 5abc is no count, so a report of
    # 1000 writes 1000 (it wrote 1005, the 5 read off the front).
    write(old_seats, "slug\tstate\tagent\ttokens\tupdated\tnote\nhunt\tdone\ta1\t5abc\t10:05\t\nbeck\tdone\ta2\t50000\t10:07\t\n")
    code, out, err = council(stop, "seat", "hunt", "done", "tokens=1000", "--run", "2026-09-01-100000-review")
    hunt = [line.split("\t") for line in read(old_seats).splitlines() if line.startswith("hunt\t")]
    check("seat: an older row's token cell that is not plain digits (5abc) counts as nothing — a report of 1000 "
          "writes 1000", code == 0 and len(hunt) == 1 and hunt[0][3] == "1000", read(old_seats) + out + err)
    # A usage report repeated with no agent id (to add a note, say) is the same agent run, not a second one:
    # counted twice, it inflated the agent count the stop reads, and the cost line.
    rep = new_repo(tmp, "agent-stop-repeat")
    write(os.path.join(rep, ".council", "council.config.md"), "# Council config — repeated report\n- agent cap: 2\n")
    _, rep_run, _ = council(rep, "run", "open", "council-review")
    rep_run = rep_run.strip()
    council(rep, "seat", "beck", "done", "tokens=80000")
    code, out, err = council(rep, "seat", "beck", "done", "tokens=80000", "note=fixed the note")
    beck = next((line.split("\t") for line in read(os.path.join(rep_run, "seats.tsv")).splitlines() if line.startswith("beck\t")), [])
    check("seat: the same report repeated with no agent id counts once, says so, and still takes the note",
          code == 0 and "~80k tokens so far" in out and "not counted again" in err
          and beck[3:4] == ["80000"] and beck[5:8] == ["fixed the note", "1", "1"], out + err + str(beck))
    code, out, err = council(rep, "cap")
    check("cap: a repeated report does not bring the run to its cap", "1 of 2 agent runs used" in out, out + err)
    code, out, err = council(rep, "seat", "beck", "done", "tokens=60000")
    check("seat: a different figure with no agent id is another agent run, and adds", "~140k tokens so far" in out
          and "not counted again" not in err, out + err)
    absurd = new_repo(tmp, "agent-stop-absurd")        # a cap past 12 digits is no number: the configured cap holds
    write(os.path.join(absurd, ".council", "council.config.md"), "# Council config\n- agent cap: 3\n")
    _, absurd_run, _ = council(absurd, "run", "open", "council-review")
    absurd_plan = os.path.join(absurd_run.strip(), "run-plan.tsv")
    write(absurd_plan, read(absurd_plan).replace("budget\trun\tagent-cap\t3", "budget\trun\tagent-cap\t99999999999999999999999"))
    council(absurd, "seat", "w1", "done", "agent=a1", "tokens=5000")
    code, out, err = council(absurd, "cap", "check")
    code2, out2, err2 = council(absurd, "cap")
    check("cap check: a plan cap past 12 digits is not a number, so the configured cap (3) holds — exit 0 at 1 of 3",
          code == 0 and not out and "1 of 3 agent runs used" in out2, out + err + out2 + err2)
    # One way to read a plan row: lines end at LF (CRs before it cut), a value is trimmed of blanks at its ends
    # only, and the first row of a repeated key wins, in every reader (the cap, the seat's tool budget).
    rowsr = new_repo(tmp, "plan-row-rule")
    write(os.path.join(rowsr, ".council", "council.config.md"), "# Council config\n- agent cap: 9\n")
    _, rows_run, _ = council(rowsr, "run", "open", "council-review")
    with open(os.path.join(rows_run.strip(), "run-plan.tsv"), "wb") as f:
        f.write(b"kind\tid\tfield\tvalue\treason\r\nbudget\trun\tagent-cap\t 2 \tfirst\r\n"
                b"budget\trun\tagent-cap\t7\tlater\r\nbudget\trun\testimated-tokens\t1 000\tan inner blank\r\n"
                b"budget\thunt\ttool-calls\t3\tfirst\r\nbudget\thunt\ttool-calls\t30\tlater\r\n")
    code, out, err = council(rowsr, "seat", "hunt", "done", "agent=a1", "tokens=5000")
    code2, out2, err2 = council(rowsr, "cap")
    check("plan rows: a CRLF plan's first agent-cap and tool budget win, trimmed; '1 000' is no estimate",
          code == 0 and "tool budget of 3\n" in err and "1 of 2 agent runs used" in out2
          and "run.estimate_passed" not in read(os.path.join(rows_run.strip(), "events.tsv")), out + err + out2 + err2)

@part("runs")
def runs_memory(tmp):
    global ms, ms_conv, rs, rs_cfg, msec, msec_conv, msc   # later "runs" blocks carry on with these
    # Memory: scopes and anchors
    conv_text = ("# Conventions\n## Accepted Patterns (AP) — intentional; never flag these\n"
          "### AP-1: median returns the upper middle on purpose\n**Pattern:** even lists return the upper middle · **Why:** the spec\n"
          "**Scope:** src/stats.py, beck · **Anchor:** src/stats.py:7\n"
          "### AP-2: reports never round\n**Pattern:** raw numbers · **Why:** the users asked\n**Scope:** src/report.py · **Anchor:** summary\n"
          "### AP-3: sessions are re-read on every request\n**Pattern:** no session cache · **Why:** revocation\n**Scope:** **/auth/**, ghost\n"
          "### AP-4: an empty list raises on purpose\n**Pattern:** no empty guard · **Why:** callers check first\n"
          "**Scope:** src/stats.py · **Anchor:** src/stats.py:5, 8–9, summary\n"
          "## Enforced Conventions (EC) — always / never rules\n"
          "### EC-1: every module has a docstring\n**Rule:** always · **Why:** tooling\n"
          "### EC-2: no global caches\n**Rule:** never · **Why:** tests\n**Scope:** src/cache/** · **Anchor:** src/cache/store.py:3\n"
          # README.md has 2 lines, and 3 is a word in tests/test_stats.py: read as a symbol, line 3 would pass
          "### EC-3: the README names the robust statistic\n**Rule:** always · **Why:** users reach for the mean\n"
          "**Scope:** README.md · **Anchor:** README.md:1,3, robust_mean\n"
          "## Proposed — awaiting the user's yes/no\n")
    write(os.path.join(repo, ".council", "conventions.md"), conv_text)
    memonly = new_repo(tmp, "memonly")          # no run open: the paths given are the only keys
    write(os.path.join(memonly, ".council", "council.config.md"), CONFIG)
    write(os.path.join(memonly, ".council", "conventions.md"), conv_text)
    code, out, _ = council(repo, "memory")
    check("memory: prints a one-line index with scopes and anchors",
          "AP-1 · median returns the upper middle on purpose · scope: src/stats.py, beck · anchor: src/stats.py:7" in out
          and "AP-4 · an empty list raises on purpose · scope: src/stats.py · anchor: src/stats.py:5, 8–9, summary" in out
          and "EC-1 · every module has a docstring · every run" in out and sum(" · " in l for l in out.splitlines()) == 7, out)
    code, out, _ = council(memonly, "memory", "select", "src/stats.py")
    check("memory select: a path pulls its scoped entries plus the every-run ones",
          "AP-1" in out and "EC-1" in out and "AP-2" not in out and "EC-2" not in out and "2 scoped and 1 every-run entries of 7" in out, out)
    code, out, _ = council(memonly, "memory", "select", "auth/session.py")
    check("memory select: **/ also matches a path at the repo root", "AP-3" in out, out)
    code, out, _ = council(memonly, "memory", "select", "beck")
    check("memory select: a seat slug pulls its entries", "AP-1" in out and "AP-2" not in out, out)
    code, out, _ = council(memonly, "memory", "select", "src/cache/deep/x.py")
    check("memory select: ** globs reach into subfolders", "EC-2" in out, out)
    code, out, _ = council(repo, "memory", "select")
    check("memory select: defaults to the run's changed files and seats", "AP-1" in out and "AP-2" in out and "EC-2" not in out, out)
    mem8 = new_repo(tmp, "memory-evolution")
    write(os.path.join(mem8, ".council", "council.config.md"), "# c\n")
    # F-1's evidence: an observed failure is served only while the file it cites still shows its verdict.
    write(os.path.join(mem8, ".council", "reviews", "run-12.md"),
          "".join(f"line {n}\n" for n in range(1, 42)) + "| 4 | stale tokens | REFUTED — invalidated first | mw.py:3 |\n")
    write(os.path.join(mem8, ".council", "conventions.md"),
          "# Conventions\n## Accepted Patterns\n### AP-1: old title\n"
          "**Pattern:** read the cache after revocation · **Origin:** review-12, user accepted 2026-09-26\n"
          "**Scope:** src/auth/**\n"
          "## Observed Failures (F)\n### F-1: stale token finding\n"
          "**Failure:** a seat reported stale tokens, but middleware invalidates before lookup\n"
          "**Scope:** src/auth/**\n**Origin:** run-12, 2026-09-26\n"
          "**Evidence:** reviews/run-12.md:42\n**Verdict:** REFUTED\n"
          "### F-2: unsupported failure\n**Failure:** guessed cause\n**Scope:** src/auth/**\n"
          "**Origin:** run-13\n**Verdict:** INFERRED\n"
          "## Proposed\n### F-3: not approved\n**Failure:** a proposal only\n"
          "**Scope:** src/auth/**\n**Origin:** run-14\n**Evidence:** log.md\n**Verdict:** OBSERVED\n")
    code, out, err = council(mem8, "memory", "select", "src/auth/session.py")
    check("memory select: serves the rule itself and its origin, not only the title",
          code == 0 and "AP-1 · old title · scope: src/auth/** · read the cache after revocation" in out
          and "origin: review-12, user accepted 2026-09-26" in out, out + err)
    check("memory select: scoped failure history is labelled as evidence, not a rule",
          "F-1 · stale token finding · observed failure, not a rule" in out
          and "verdict: REFUTED" in out and "evidence: reviews/run-12.md:42" in out
          and "F-2" not in out and "F-3" not in out, out + err)
    code, out, err = council(mem8, "memory", "select", "src/other.py")
    check("memory select: failure history outside the touched scope stays out",
          code == 0 and "F-1" not in out and "AP-1" not in out, out + err)
    code, out, err = council(mem8, "memory")
    check("memory index: incomplete failure provenance is visible but never served",
          code == 0 and "F-2 · unsupported failure · NOT SERVED" in out
          and "F-3 · not approved · not served" in out, out + err)
    # A field hard-wrapped over several lines, as Chrollo's conventions.md had them, is served whole:
    # it runs on until a blank line, the next **Field:** or a heading, as a Markdown paragraph does.
    mwrap = new_repo(tmp, "memwrapped")
    write(os.path.join(mwrap, ".council", "council.config.md"), "# c\n")
    write(os.path.join(mwrap, ".council", "reviews", "run-12.md"), "line 1\n| 4 | stale tokens | REFUTED — invalidated first | mw.py:3 |\n")
    write(os.path.join(mwrap, ".council", "conventions.md"),
          "# Conventions\n## Enforced Conventions (EC)\n### EC-20: A telemetry lane never widens the blast radius\n"
          "**Convention:** Measure-only passengers (refusal telemetry, probes, shadow reads) get their own\n"
          "containment at EVERY layer they ride, and ordering\nthat puts the paying artifact first.\n"
          "**Origin:** Council Review 2026-07-26-2156 (engine/near-miss-lane,\nfindings 2/5/6); operator-delegated 2026-07-26\n"
          "**Principle:** a lane is a passenger,\nnever the driver\n"
          "### EC-21: wrapped scope\n**Rule:** never cache a session · **Why:** revocation must\nbite at once\n"
          "**Scope:** src/auth/**,\nsrc/session/**\n\nA paragraph after a blank line is not part of the rule.\n"
          "### EC-24: a sentence under a scope\n**Rule:** keep tokens short-lived\n**Scope:** src/auth/**\n"
          "A sentence under the scope is not one more path.\n"
          "## Accepted Patterns (AP)\n"
          "- **AP-1 — a bullet entry.** **Pattern:** every deadline is in seconds,\n  never a tick count\n  · **Why:** frame rates vary\n"
          "- **AP-2 — the next bullet.** **Pattern:** one line only\n"
          "## Observed Failures (F)\n### F-1: stale token finding\n"
          "**Observation:** a seat reported stale tokens,\nbut middleware invalidates before lookup\n"
          "**Scope:** src/auth/**\n**Origin:** run-12, 2026-09-26\n**Evidence:** reviews/run-12.md:2\n**Verdict:** REFUTED\n")
    code, out, err = council(mwrap, "memory", "select", "src/session/store.py", "src/auth/login.py")
    check("memory select: a hard-wrapped rule and origin are served whole, not cut at the first line's end",
          code == 0 and "EC-20 · A telemetry lane never widens the blast radius · every run · Measure-only passengers "
          "(refusal telemetry, probes, shadow reads) get their own containment at EVERY layer they ride, and ordering "
          "that puts the paying artifact first. · origin: Council Review 2026-07-26-2156 (engine/near-miss-lane, "
          "findings 2/5/6); operator-delegated 2026-07-26\n" in out, out + err)
    check("memory select: a wrapped scope still matches its second line, and a wrapped bullet rule reads whole",
          "EC-21 · wrapped scope · scope: src/auth/**, src/session/** · never cache a session\n" in out
          and "AP-1 · a bullet entry · every run · every deadline is in seconds, never a tick count\n" in out
          and "AP-2 · the next bullet · every run · one line only\n" in out
          and "2 scoped and 3 every-run entries of 5 apply" in out, out + err)
    check("memory select: the next field, a blank line or a '· **Why:**' ends a wrapped field — nothing else leaks in",
          not any(t in out for t in ["passenger,", "never the driver", "bite at once", "A paragraph after", "frame rates"]), out)
    check("memory select: a scope runs on only while its line ends in a comma — a sentence under it is not a path",
          "EC-24 · a sentence under a scope · scope: src/auth/** · keep tokens short-lived\n" in out and "one more path" not in out, out)
    check("memory select: a wrapped observation reads whole too",
          "F-1 · stale token finding · observed failure, not a rule · scope: src/auth/** · a seat reported stale tokens, "
          "but middleware invalidates before lookup · verdict: REFUTED" in out, out + err)
    code, out, err = council(mwrap, "memory")
    check("memory index: a wrapped origin shows whole",
          code == 0 and "origin: Council Review 2026-07-26-2156 (engine/near-miss-lane, findings 2/5/6); operator-delegated 2026-07-26\n" in out
          and "WARNING" not in out + err, out + err)
    code, out, _ = council(repo, "memory", "check")
    check("memory check: flags the anchors that no longer hold, and only those",
          code == 1 and "STALE  EC-2" in out and "AP-1" not in out and "AP-2" not in out and "3 stale anchor(s) across 7 entries" in out, out)
    check("memory check: an anchor may list lines, as a citation does; with every line there, it isn't stale",
          "AP-4" not in out, out)
    check("memory check: a listed line past the end is bad-line, even where its number is a word in the code",
          "STALE  EC-3 — anchor README.md:1,3: bad-line (the file has 2 lines)" in out, out)
    check("memory check: a name after the listed lines is an anchor of its own",
          "STALE  EC-3 — nothing in the code is named robust_mean any more" in out, out)

    # Memory check's one search: a whole word in one of the tree's files, the same in git and outside it
    mw = new_repo(tmp, "memwords")
    write(os.path.join(mw, ".council", "council.config.md"), "# c\n")
    write(os.path.join(mw, "src", "a.py"), "x = cfg.a.b.c\nkept_name = 1\n")
    write(os.path.join(mw, ".gitignore"), "build/\n")
    write(os.path.join(mw, "build", "out.py"), "ignored_name = 1\n")
    with open(os.path.join(mw, "data.bin"), "wb") as f:
        f.write(b"\0binary_only_name\n")
    write(os.path.join(mw, ".council", "conventions.md"), "# m\n## Enforced Conventions\n"
          "### EC-1: a dotted name inside a longer one\n**Anchor:** a.b\n### EC-2: a plain name\n**Anchor:** kept_name\n"
          "### EC-3: only in an ignored file\n**Anchor:** ignored_name\n### EC-4: only in a binary file\n**Anchor:** binary_only_name\n"
          "### EC-5: part of a word\n**Anchor:** ept_nam\n### EC-6: a name in its file\n**Anchor:** src/a.py::a.b\n")
    git(mw, "add", "-A")
    git(mw, "commit", "-q", "-m", "i")
    code, out, _ = council(mw, "memory", "check")
    want = ["STALE  EC-3 — nothing in the code is named ignored_name any more",
            "STALE  EC-4 — nothing in the code is named binary_only_name any more",
            "STALE  EC-5 — nothing in the code is named ept_nam any more", "3 stale anchor(s) across 6 entries"]
    check("memory check: a name is found as a whole word in a tracked or untracked file — a.b inside a.b.c too — and "
          "not in an ignored or a binary file, or inside a longer word",
          code == 1 and all(w in out for w in want) and "EC-1" not in out and "EC-2" not in out and "EC-6" not in out, out)
    mwn = os.path.join(tmp, "memwords-nogit")                # the same files, with no git and nothing ignored
    shutil.copytree(mw, mwn, ignore=shutil.ignore_patterns(".git", ".gitignore", "build"))
    code, out2, _ = council(mwn, "memory", "check")
    check("memory check: outside git the same search gives the same answer", out2 == out, out + "\n---\n" + out2)
    # A file over paths.MAX_FILE (4 MiB) is not searched, as no other council reader takes one: a name found only in
    # it reads as stale (before, the search read every byte of it).
    mbig = new_repo(tmp, "memwords-big")
    write(os.path.join(mbig, ".council", "council.config.md"), "# c\n")
    write(os.path.join(mbig, "bundle.js"), "function loadBundleZq(){}\n" + "var x = 1;\n" * (550 * 1024))
    write(os.path.join(mbig, ".council", "conventions.md"), "# m\n## Enforced Conventions\n"
          "### EC-1: a name in a big file\n**Anchor:** loadBundleZq\n"
          "### EC-2: the same name, its file named\n**Anchor:** bundle.js:loadBundleZq\n")
    git(mbig, "add", "-A")
    git(mbig, "commit", "-q", "-m", "i")
    code, out, _ = council(mbig, "memory", "check")
    check("memory check: a file over 4 MB is not searched: a name only there reads as stale",
          os.path.getsize(os.path.join(mbig, "bundle.js")) > 4 * 1024 * 1024 and code == 1
          and "STALE  EC-1" in out and "STALE  EC-2" in out and "2 stale anchor(s) across 2 entries" in out, out)

    # Memory: the entry shapes real projects write
    ms = new_repo(tmp, "memshapes")
    write(os.path.join(ms, ".council", "council.config.md"), "# c\n")
    ms_conv = os.path.join(ms, ".council", "conventions.md")
    write(ms_conv, "# m\n## Accepted Patterns\n### **AP-3**: bold id\n#### AP-4: four hashes\n### ap-7: lowercase\n### AP8: no dash\n"
          "### AP-2 — em dash title\n- **AP-6 — bullet entry.**\n### AP-5. period\n## AP-9: a level-two entry\n### **AP-10: all in bold**\n")
    code, out, _ = council(ms, "memory")
    check("memory: reads ## to #### headings, bold and lower-case ids, ids without a dash, and bold bullets",
          all(f"{e} · every run" in out for e in ["AP-3 · bold id", "AP-4 · four hashes", "AP-7 · lowercase", "AP-8 · no dash",
              "AP-2 · em dash title", "AP-6 · bullet entry", "AP-5 · period", "AP-9 · a level-two entry", "AP-10 · all in bold"])
          and out.count(" · every run") == 9, out)
    bullets = ("# Conventions — settled decisions\n\nProvenance: review 2026-07-28 (9 seats). Adopted 2026-07-28.\n\n"
               "**Accepted patterns — stop flagging these. They are deliberate.**\n\n"
               "- **AP-1 — `widget.ext` stays whole.** It is not a god object. It reads\n  top-to-bottom. *(Structure, unprompted.)*\n"
               "- **AP-2 — A whole-list scan is the right answer to \"who else is here\"** at\n  this scale. Do not propose an index.\n\n"
               "**Enforced conventions — always/never.**\n\n"
               "- **EC-1 — Never keep a handle across ticks without\n  `is_live`.** Prefer not keeping it. A released handle is\n  *not* null.\n"
               "- **EC-2 — Every deadline in a test is in seconds, never a tick\n  count.** Run suites with `--fixed-rate 60`.\n  **Scope:** tests/**\n\n"
               "---\n\n## Adopted 2026-07-30 — review 2026-07-30-2257\n\nProvenance: 11 seats, 98 raw findings.\n\n"
               "**Accepted patterns — stop flagging these.**\n\n"
               "- **AP-3 — Recast seats are the norm here, not an exception.** A seat whose\n  domain is absent is re-aimed.\n\n"
               "**Enforced conventions — always/never.**\n\n"
               "- **EC-3 — A CHECK THAT CANNOT FAIL PROVES NOTHING, AND ONE BUILT ON A CONSTANT\n"
               "  NEVER FAILS.** The run reported **+0.00 four times**, and **what hid it is\n  that it gave the expected answer**.\n\n"
               "- **EC-4 — EVERY `linked_asset` CARRIES AN `id://`.** Most lines were path-only.\n")
    write(ms_conv, bullets)
    code, out, _ = council(ms, "memory")
    check("memory: a file of bold bullet entries under bold labels and dated sections reads whole",
          all(e in out for e in ["AP-1 · `widget.ext` stays whole · every run",
                                 "AP-2 · A whole-list scan is the right answer to \"who else is here\" · every run",
                                 "EC-1 · Never keep a handle across ticks without `is_live` · every run",
                                 "EC-2 · Every deadline in a test is in seconds, never a tick count · scope: tests/**",
                                 "AP-3 · Recast seats are the norm here, not an exception · every run",
                                 "EC-3 · A CHECK THAT CANNOT FAIL PROVES NOTHING, AND ONE BUILT ON A CONSTANT NEVER FAILS · every run",
                                 "EC-4 · EVERY `linked_asset` CARRIES AN `id://` · every run"]) and "WARNING" not in out, out)
    code, out, _ = council(ms, "memory", "select", "tests/test_x.gd")
    check("memory select: ... and serves it", "1 scoped and 6 every-run entries of 7 apply" in out, out)
    write(ms_conv, "# m\n| Id | Rule |\n|---|---|\n| AP-1 | tables are not entries |\n")
    code, out, _ = council(ms, "memory")
    check("memory: a file that names entry ids but gives no entry says so loudly",
          "no entries yet" in out and "WARNING" in out and "names entry ids, but no entry could be read" in out, out)
    code, out, err = council(ms, "memory", "select", "x.py")
    check("memory select: ... and so does select", "no entry could be read" in err and "entries of 0 apply" in out, out + err)
    write(ms_conv, read(ref(os.path.join("templates", "conventions.md"))))
    code, out, _ = council(ms, "memory")
    check("memory: the blank template has no entries yet, and no warning", "no entries yet" in out and "WARNING" not in out, out)

    root_shape = ("# Project Conventions\n\nAccepted patterns and enforced conventions from council reviews. The council reads this file\n"
                  "before every review.\n\n---\n\n## Accepted Patterns\n\nThese are intentional — do not flag as findings.\n\n"
                  "### AP-1: `main_list` key vs `main_items` type split\n**Pattern:** The default key is `main_list`; its stored type is\n"
                  "`main_items`. Do NOT propose migrating.\n**Origin:** Review 2026-06-30\n**Rationale:** A live migration for cosmetic gain.\n\n"
                  "### AP-2: `load_rows` cold/incremental/repair state machine\n**Pattern:** a sequence of named helpers.\n**Origin:** Review 2026-06-30\n\n"
                  "---\n\n## Enforced Conventions\n\n### EC-1: One source for the default scope\n**Convention:** every caller reads one place.\n\n"
                  "### EC-2: Fold twin code paths, never copy\n**Convention:** one path.\n\n---\n\n"
                  "### AP-3: The two reads use DIFFERENT sources — by design\n**Pattern:** they may disagree.\n\n"
                  "### EC-3: `/status` degrades, never 500s\n**Convention:** an empty answer, not an error.\n")
    rs = new_repo(tmp, "rootmem")
    rs_cfg = os.path.join(rs, ".council", "council.config.md")
    write(rs_cfg, "# c\n## Stack\n- conventions: PEP 8 + ruff\n## Memory\n- conventions: .council/conventions.md\n")
    with open(os.path.join(rs, "conventions.md"), "w", encoding="utf-8", newline="\r\n") as f:
        f.write(root_shape)
    code, out, err = council(rs, "memory", "select", "core/pipeline/downloads.py")
    check("memory: a CRLF file at the repo root reads whole when the config names a memory file that doesn't exist — and says so",
          code == 0 and "0 scoped and 6 every-run entries of 6 apply" in out and "AP-3 · The two reads use DIFFERENT sources — by design · every run" in out
          and "doesn't exist — reading" in err and "PEP" not in out + err, out + err)
    write(rs_cfg, "# c\n## Memory\n- conventions: /conventions.md\n")
    code, out, err = council(rs, "memory")
    check("memory: a configured /conventions.md is the repo's root one", code == 0 and "EC-3 · `/status` degrades, never 500s" in out and not err.strip(), out + err)

    # Memory: only settled entries are served
    msec = new_repo(tmp, "memsections")
    write(os.path.join(msec, ".council", "council.config.md"), "# c\n")
    msec_conv = ("# m\n## Accepted Patterns (AP)\n### AP-1: live one\n**Scope:** webapp/**\n"
          "### AP-2: retired by a line\n**Pattern:** x · **Retired:** 2026-09-01 — superseded by AP-1\n**Scope:** webapp/**\n"
          "### ~~AP-3~~: struck out\n"
          "## Proposed — awaiting the user's yes/no\n### AP-9: proposed as a heading\n**Scope:** webapp/**\n"
          "- PROPOSED accepted pattern: stop flagging X — deliberate (evidence: a.py:1)\n"
          "## Rejected — never propose again\n### AP-10: the user said NO\n"
          "## Retired\n### EC-15: superseded\n"
          "## Backend notes\n### EC-20: under a section nobody named\n")
    write(os.path.join(msec, ".council", "conventions.md"), msec_conv)
    code, out, err = council(msec, "memory", "select", "webapp/frontend/src/App.jsx")
    check("memory select: serves only settled entries — never proposed, rejected or retired ones",
          code == 0 and "AP-1 · live one" in out and not any(i in out for i in ["AP-2", "AP-3", "AP-9", "AP-10", "EC-15", "EC-20"])
          and "1 scoped and 0 every-run entries of 1 apply" in out and "(5 retired or not yet accepted, left out)" in out, out)
    check("memory select: an entry under a section it can't place is left out, loudly", "EC-20" in err and "WARNING" in err, err)
    code, out, _ = council(msec, "memory")
    check("memory: lists what it doesn't serve, and why",
          "AP-2 · retired by a line · not served (marked retired)" in out and "AP-3 · struck out · not served (marked retired)" in out
          and "AP-9 · proposed as a heading · not served (under ## Proposed" in out and "EC-15 · superseded · not served (under ## Retired)" in out
          and "EC-20 · under a section nobody named · NOT SERVED" in out and "WARNING — 1 entry never reaches a brief" in out, out)

    # Memory: scope spellings, folder boundaries, and speed
    msc = new_repo(tmp, "memscopes")
    write(os.path.join(msc, ".council", "council.config.md"), "# c\n")
    write(os.path.join(msc, "webapp", "frontend", "src", "App.jsx"), "x\n")
    scopes = [("brace", "webapp/frontend/src/*.{js,jsx}"), ("all", "all"), ("dot", "./webapp/frontend/"), ("star", "*"),
              ("leading slash", "/webapp/**"), ("backslashes", "webapp\\frontend\\**"), ("semicolons", "docs/**; webapp/**"),
              ("brackets", "app/(group)/[id]/**"), ("none", "none"), ("elsewhere", "server/**, {api,worker}/**"),
              ("brace folders", "{webapp,mobile}/frontend/**"), ("a folder", "src/api"), ("a typo", "webapp/fronted/**")]
    write(os.path.join(msc, ".council", "conventions.md"), "# m\n## Enforced Conventions\n" +
          "".join(f"### EC-{i}: {t}\n**Scope:** {sc}\n" for i, (t, sc) in enumerate(scopes, 1)))
    code, out, _ = council(msc, "memory", "select", "webapp/frontend/src/App.jsx", "app/(group)/[id]/page.tsx", "src/api_v2/client.py")
    picked = sorted(int(m) for m in re.findall(r"^EC-(\d+) ", out, re.MULTILINE))
    check("memory select: brace globs, all, ./, a leading /, backslashes, semicolons and literal brackets all match",
          picked == [1, 2, 3, 4, 5, 6, 7, 8, 9, 11] and "7 scoped and 3 every-run entries of 13 apply" in out
          and "EC-2 · all · every run" in out and "EC-9 · none · every run" in out, out)
    check("memory select: a folder scope never reaches a sibling that shares its prefix (src/api, src/api_v2)", "EC-12" not in out, out)
    code, out, _ = council(msc, "memory", "select", "src/api/client.py")
    check("memory select: ... and does reach inside the folder", "EC-12 · a folder" in out, out)
    code, out, _ = council(msc, "memory")
    check("memory: flags a scope item that matches no file, seat or mode",
          '"webapp/fronted/**" (EC-13) matches no file, seat or mode' in out and not any(f"({e})" in out for e in ["EC-1", "EC-3", "EC-5", "EC-6"]), out)

@part("runs")
def memory_moves_by_the_parsers_rules(tmp):
    """council memory accept and reject find the entry they move by the memory parser's own rules: a heading of
    seven #s is a heading (it ends the entry above it), and a file that is not valid UTF-8 keeps every byte."""
    repo = new_repo(tmp, "memparser")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    mem = os.path.join(repo, ".council", "conventions.md")
    head = (b"# Conventions\n## Accepted Patterns (AP)\n### AP-1: caf\xc3\xa9 stays\n**Pattern:** x\n"
            b"## Proposed \xe2\x80\x94 awaiting the user's yes/no\n### F-1: a lesson\n**Failure:** f\n**Evidence:** a.md:1\n")
    with open(mem, "wb") as f:
        f.write(head + b"####### F-2: seven hashes\nkept\n")
    code, out, err = council(repo, "memory", "reject", "F-1", "--user-said", "no")
    with open(mem, "rb") as f:
        after = f.read()
    check("memory reject: a heading of seven #s ends the entry above it and stays, named as not read",
          code == 0 and b"### F-1" not in after and b"####### F-2: seven hashes\nkept\n" in after
          and b"was F-1, evidence a.md:1" in after, out + err + after.decode("utf-8", "replace"))
    with open(mem, "wb") as f:
        f.write(head.replace(b"caf\xc3\xa9", b"caf\xe9"))         # saved as Latin-1 by hand
    code, out, err = council(repo, "memory", "reject", "F-1", "--user-said", "no")
    with open(mem, "rb") as f:
        after = f.read()
    check("memory reject: a memory file that is not valid UTF-8 is moved in, every other byte kept",
          code == 0 and after.startswith(b"# Conventions\n## Accepted Patterns (AP)\n### AP-1: caf\xe9 stays\n")
          and b"### F-1" not in after and b"was F-1, evidence a.md:1" in after and "codec" not in err,
          out + err + after.decode("utf-8", "replace"))

@part("runs")
def memory_budget(tmp):
    """The memory budget (`- memory budget: <n> KB` under ## Memory, 25 KB by default) and the one sentence that says
    a memory file is over it: once per run, at run open, with one line on how to trim it, and in council doctor;
    never again at council status or the close (it repeated at every one of them in real runs)."""
    repo = small_council_repo(tmp, "memory-budget", "| tests | `true` | grounding, verify | yes | ok | `true` | none | - |\n")
    config = read(os.path.join(repo, ".council", "council.config.md"))
    write(os.path.join(repo, ".council", "conventions.md"), "x" * 30000)
    tail = (" the council expects — every run reads it; at Learn, propose a consolidation (council memory tidy lists "
            "the merges and retirements it finds)")
    for budget, want, why in (("40 KB", "", "a 40 KB budget holds a 30 KB memory: no note"),
                              ("20 KB", "conventions.md is 30 KB, over the ~20 KB" + tail,
                               "a 20 KB budget: the note names it"),
                              ("20kb <!-- trimmed in March -->", "conventions.md is 30 KB, over the ~20 KB" + tail,
                               "the unit in any case and a comment after it"),
                              ("lots", "conventions.md is 30 KB, over the ~25 KB the council expects (the config's "
                               "memory budget, 'lots', is not a whole number of KB from 1 to 1024, so the default "
                               "holds) — every run reads it", "words it can't read: the default, said so"),
                              ("2048 KB", "over the ~25 KB the council expects (the config's memory budget, "
                               "'2048 KB', is not a whole number of KB from 1 to 1024", "past 1024 KB: the default")):
        write(os.path.join(repo, ".council", "council.config.md"),
              config + "\n## Memory\n- memory budget: %s\n" % budget)
        code, run, err = council(repo, "run", "open", "council-review", "--alongside")
        check("memory budget: run open, " + why, code == 0 and (want in err if want else "KB, over" not in err), err)
        if want:
            check("memory budget: run open says how to trim it, in one line after the sentence, " + why,
                  err.count("council: to trim it: council memory tidy lists the entries to merge or retire") == 1
                  and err.index(want) < err.index("council: to trim it:"), err)
        council(repo, "run", "close", "--run", run.strip(), "--status", "abandoned")
    write(os.path.join(repo, ".council", "council.config.md"), config + "\n## Memory\n- memory budget: 20 KB\n")
    code, out, err = council(repo, "doctor")
    check("memory budget: doctor says the same sentence, rounded as run open rounds it (30,000 bytes is 30 KB)",
          "WARN  conventions.md is 30 KB, over the ~20 KB" + tail in out
          and "Fix: at the end of the next run, put council memory tidy's operations to the user, one at a time" in out,
          out + err)
    write(os.path.join(repo, ".council", "council.config.md"), config + "\n## Memory\n- memory budget: 40 KB\n")
    code, out, err = council(repo, "doctor")
    check("memory budget: doctor is quiet while the memory is inside the budget", "KB, over" not in out, out)
    write(os.path.join(repo, ".council", "council.config.md"), config)
    code, run, err = council(repo, "run", "open", "council-review")
    run = run.strip()
    code, out, err = council(repo, "status", "--run", run)
    check("memory budget: the open run's card does not say it again (run open said it once)",
          code == 0 and "KB, over" not in out + err and "Status:" in out, out + err)
    council(repo, "gate", "--all")
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — finished\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(repo)
    council(repo, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    code, out, err = council(repo, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("memory budget: a complete close does not say it again, and its event records no memory-over",
          code == 0 and "KB, over" not in err and closed and "memory-over" not in closed[-1][6], err + str(closed))
    code, run, err = council(repo, "run", "open", "council-review")
    code, out, err = council(repo, "run", "close", "--run", run.strip(), "--status", "abandoned")
    closed = [e for e in events(run.strip()) if e[3] == "run.closed"]
    check("memory budget: an abandoned close is not nagged", code == 0 and "KB, over" not in err
          and closed and "memory-over" not in closed[-1][6], err + str(closed))
    write(os.path.join(repo, ".council", "conventions.md"), "x" * 20000)
    code, run, err = council(repo, "run", "open", "council-review")
    run = run.strip()
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — finished\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(repo)
    council(repo, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    code, out, err = council(repo, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("memory budget: a memory inside the budget adds no close warning",
          code == 0 and "KB, over" not in err and closed and "memory-over" not in closed[-1][6], err + str(closed))


@part("runs")
def memory_tidy(tmp):
    """council memory tidy: the merges and retirements reading alone can find, numbered; it writes nothing."""
    repo = new_repo(tmp, "memory-tidy")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    mem = os.path.join(repo, ".council", "conventions.md")
    write(mem, "# Conventions\n## Accepted Patterns (AP)\n"
               "### AP-1: median returns the upper middle\n**Pattern:** even lists return the upper middle · **Why:** the spec\n"
               "### AP-2: reports never round\n**Pattern:** raw numbers\n"
               "### AP-3: Median  returns the upper middle.\n**Pattern:** Even lists return the upper middle. · **Why:** filed again\n"
               "### AP-4: migrations follow EC-2\n**Pattern:** run them in order\n"
               "### AP-5: an old flag stays\n**Retired:** 2026-10-30 — superseded by AP-2\n"
               "### AP-6: reports never round down\n**Pattern:** raw numbers\n"
               "## Enforced Conventions (EC)\n### EC-1: every module has a docstring\n**Rule:** always\n"
               "## Retired\n### EC-2: no global caches\n**Rule:** never\n**Retired:** 2026-10-30 — superseded by EC-9\n")
    before = open(mem, "rb").read()
    code, out, err = council(repo, "memory", "tidy")
    check("memory tidy: the same rule under two ids is a merge, an entry naming a retired id and one marked retired "
          "outside ## Retired are retirements, numbered; a near-duplicate and the retired entry itself are not",
          code == 0 and out.splitlines() == [
              "1. merge AP-3 into AP-1",
              "2. retire AP-4 — it names EC-2, which is retired",
              "3. retire AP-5 — marked retired, but it still sits under ## Accepted Patterns (AP); move it under "
              "## Retired",
              "memory tidy: 3 operation(s) for conventions.md, nothing written — put each to the user and apply it on "
              "their yes, one at a time",
              "memory tidy: rules now enforced by a hook are not looked for — nothing reads what the hooks enforce"],
          out + err)
    check("memory tidy: writes nothing — the memory file's bytes are unchanged", open(mem, "rb").read() == before)
    write(mem, "# Conventions\n## Accepted Patterns (AP)\n### AP-1: reports never round\n**Pattern:** raw numbers\n"
               "## Retired\n### AP-2: an old flag\n**Retired:** 2026-10-30 — superseded by AP-1\n")
    code, out, err = council(repo, "memory", "tidy")
    check("memory tidy: with nothing found it says so, and its last line says what it never looks for",
          code == 0 and out.splitlines() == [
              "memory tidy: nothing to merge or retire in conventions.md",
              "memory tidy: rules now enforced by a hook are not looked for — nothing reads what the hooks enforce"],
          out + err)
    code, out, err = council(repo, "memory", "tidy", "AP-1")
    check("memory tidy: takes no words — refused with the usage",
          code == 2 and "usage: council memory [index | select [path|slug …] | check | tidy | propose … | accept … "
          "| reject …]" in err, err)
    os.remove(mem)
    code, out, err = council(repo, "memory", "tidy")
    check("memory tidy: with no memory file it refuses as memory select does, naming council-init",
          code == 2 and "no memory file (" in err and "council-init creates .council/conventions.md" in err
          and not out, out + err)


@part("timing")
def memory_speed(tmp):
    # Scopes and keys as projects really write them: a folder with a blank in its name, a Godot
    # res:// path, the absolute path Git Bash prints, and "." for the whole tree.
    msp = new_repo(tmp, "memspaced")
    write(os.path.join(msp, ".council", "council.config.md"), "# c\n")
    write(os.path.join(msp, "docs", "My Notes", "a.md"), "x\n")
    write(os.path.join(msp, "scripts", "fighter.gd"), "x\n")
    write(os.path.join(msp, "scripts", "ai", "role_def.gd"), "x\n")
    write(os.path.join(msp, "webapp", "backend", "main.py"), "x\n")
    git(msp, "add", "-A")
    git(msp, "commit", "-q", "-m", "i")
    write(os.path.join(msp, ".council", "conventions.md"), "# m\n## Enforced Conventions\n"
          "### EC-1: a folder with a blank in its name\n**Scope:** docs/My Notes/**\n"
          "### EC-2: a res:// path\n**Scope:** res://scripts/fighter.gd\n"
          "### EC-3: a res:// glob\n**Scope:** `res://scripts/ai/**`\n"
          "### EC-4: two globs, blank-separated\n**Scope:** webapp/backend/** docs/**\n")
    code, out, _ = council(msp, "memory", "select", os.path.join("docs", "My Notes", "a.md"))
    check("memory select: a scope path with a blank in it still matches", "EC-1 ·" in out, out)
    code, out, _ = council(msp, "memory", "select", "scripts/fighter.gd", "scripts/ai/role_def.gd")
    check("memory select: a Godot res:// scope matches the file it names", "EC-2 ·" in out and "EC-3 ·" in out, out)
    code, out, _ = council(msp, "memory")
    check("memory: and none of those is called a spelling mistake", "matches no" not in out, out)
    write(os.path.join(msp, ".council", "reviews", "2026-09-01-r.md"), "---\nareas: res://scripts/ai/**\n---\n# r\n")
    code, out, _ = council(msp, "prior", "scripts/ai/role_def.gd")
    check("prior: a res:// area matches the file it names", "2026-09-01-r.md" in out, out)
    code, out, _ = council(msp, "memory", "select", ".")
    check("memory select: '.' is the whole tree — every scoped entry applies", "4 scoped" in out, out)
    if re.match(r"^[A-Za-z]:", slash(msp)):                  # Windows: the absolute form Git Bash prints
        unix = "/" + slash(msp)[0].lower() + slash(msp)[2:]
        code, out, _ = council(msp, "memory", "select", unix + "/webapp/backend/main.py")
        check("memory select: a /c/… absolute key is the same file as C:/…", "EC-4 ·" in out, out)
    mpf = new_repo(tmp, "memperf")
    write(os.path.join(mpf, ".council", "council.config.md"), "# c\n")
    pscopes = ["core/structure/**, mckinney", "webapp/backend/**/*.py, leach", "**/tests/**, beck"]
    write(os.path.join(mpf, ".council", "conventions.md"), "# m\n## Enforced Conventions\n" +
          "".join(f"### EC-{i}: rule {i}\n**Rule:** always · **Why:** x\n**Scope:** {pscopes[i % 3]}\n" for i in range(1, 71)))
    pkeys = [f"webapp/frontend/src/components/Panel{i}.jsx" for i in range(117)] + ["fowler", "hunt", "council-review"]
    t0 = time.time()
    try:
        code, out, _ = council(mpf, "memory", "select", *pkeys)
    except subprocess.TimeoutExpired:
        code, out = -1, "timed out after 120 s"
    took = time.time() - t0
    check("memory select: 70 scoped entries against 120 paths and slugs take seconds, not minutes",
          code == 0 and "0 scoped and 0 every-run entries of 70 apply" in out and took < 10, f"{took:.1f} s: {out}")

    # Memory: anchors as models write them, and a project without git
    man = new_repo(tmp, "anchors")
    write(os.path.join(man, ".council", "council.config.md"), "# c\n")
    write(os.path.join(man, "core", "x.py"), "class Universe:\n    def registry(self):\n        pass\n\ndef fetch_data(t, s):\n    return None\n")
    git(man, "add", "-A")
    git(man, "commit", "-q", "-m", "i")
    write(os.path.join(man, "core", "new.py"), "def new_helper():\n    pass\n")      # never committed
    live = ["Universe.registry", "fetch_data()", "core/x.py::fetch_data", "fetch_data in x.py", "x.py; fetch_data",
            "x.py:5 (fetch_data)", "x.py.", "[x.py](core/x.py)", "core/x.py#L5", "none", "n/a", "new_helper",
            "res://core/x.py", "Universe::registry", "core\\x.py"]
    write(os.path.join(man, ".council", "conventions.md"), "# m\n## Accepted Patterns\n" +
          "".join(f"### AP-{i}: live {i}\n**Anchor:** {a}\n" for i, a in enumerate(live, 1)) +
          "## Enforced Conventions\n### EC-1: gone\n**Anchor:** gone_helper()\n"
          "### EC-2: gone from its file\n**Anchor:** core/x.py::gone_helper\n### EC-3: past the end\n**Anchor:** x.py:99\n")
    code, out, _ = council(man, "memory", "check")
    check("memory check: anchors written as a.b, f(), path::name, name in path, short paths, links, #L5 or none hold while the code does",
          code == 1 and "AP-" not in out and "3 stale anchor(s) across 18 entries" in out, out)
    check("memory check: ... and the ones that moved are still caught",
          "STALE  EC-1 — nothing in the code is named gone_helper any more" in out
          and "STALE  EC-2 — nothing in core/x.py is named gone_helper any more" in out
          and "STALE  EC-3 — anchor x.py:99: bad-line (the file has 6 lines)" in out, out)
    nogit = os.path.join(tmp, "nogit")
    shutil.copytree(os.path.join(man, "core"), os.path.join(nogit, "core"))
    write(os.path.join(nogit, ".council", "council.config.md"), "# c\n")
    write(os.path.join(nogit, ".council", "conventions.md"),
          "# m\n## EC\n### EC-1: live\n**Anchor:** fetch_data\n### EC-2: gone\n**Anchor:** gone_helper\n")
    code, out, _ = council(nogit, "memory", "check")
    check("memory check: outside git, a name that is in the code is not stale", code == 1 and "EC-1" not in out
          and "STALE  EC-2" in out and "1 stale anchor(s) across 2 entries" in out, out)

    # Anchor forms real projects write. A dotted name that ends in something that looks like a file
    # extension (process.env), a method inside a file (path::Class.method), a pytest id, and a path
    # and a symbol joined by an arrow, a colon or a blank: each is checked, none is called gone.
    man2 = new_repo(tmp, "anchors2")
    write(os.path.join(man2, ".council", "council.config.md"), "# c\n")
    write(os.path.join(man2, "core", "x.py"), "class Universe:\n    def registry(self):\n        pass\n\ndef fetch_data(t, s):\n    return None\n")
    write(os.path.join(man2, "web", "src", "client.js"), "const url = import.meta.env.VITE_API;\nconst key = process.env.API_KEY;\n")
    write(os.path.join(man2, "api", "routes.py"), "from flask import request\ndef create():\n    body = request.json\n    return body\n")
    write(os.path.join(man2, "tests", "test_x.py"), "class TestFoo:\n    def test_bar(self):\n        pass\n")
    write(os.path.join(man2, "scripts", "fighter.gd"), "func _teardown_move():\n\tpass\n")
    git(man2, "add", "-A")
    git(man2, "commit", "-q", "-m", "i")
    live2 = ["core/x.py::Universe.registry", "tests/test_x.py::TestFoo::test_bar", "`Universe.registry()` in `core/x.py`",
             "`core/x.py` — `fetch_data`", "core/x.py → fetch_data", "core/x.py `fetch_data`",
             "scripts/fighter.gd:_teardown_move", "import.meta.env", "process.env", "request.json"]
    write(os.path.join(man2, ".council", "conventions.md"), "# m\n## Accepted Patterns\n" +
          "".join(f"### AP-{i}: live {i}\n**Anchor:** {a}\n" for i, a in enumerate(live2, 1)) +
          "## Enforced Conventions\n### EC-1: a method that is gone\n**Anchor:** core/x.py::Universe.vanished\n"
          "### EC-2: a dotted name that is gone\n**Anchor:** request.vanished\n")
    code, out, _ = council(man2, "memory", "check")
    check("memory check: path::Class.method, pytest ids, process.env and path → symbol hold while the code does",
          code == 1 and "AP-" not in out and "2 stale anchor(s) across 12 entries" in out, out)
    check("memory check: ... and the ones that really went are still named once each",
          "STALE  EC-1 — nothing in core/x.py is named Universe.vanished any more" in out
          and "STALE  EC-2 — nothing in the code is named request.vanished any more" in out, out)
    # Speed: one search for every name, not one per anchor — a real project's memory, with anchors on
    # every entry used to take minutes, past the 2-minute limit a tool call has.
    apf = new_repo(tmp, "anchorperf")
    write(os.path.join(apf, ".council", "council.config.md"), "# c\n")
    for d in range(1, 11):
        for f in range(1, 21):
            write(os.path.join(apf, "webapp", f"mod{d}", f"f{f}.py"),
                  f"class Thing{d}_{f}:\n    def run_{f}(self):\n        return {f}\n")
    git(apf, "add", "-A")
    git(apf, "commit", "-q", "-m", "i")
    write(os.path.join(apf, ".council", "conventions.md"), "# m\n## Enforced Conventions\n" + "".join(
        f"### EC-{i}: rule {i}\n**Anchor:** webapp/mod{(i % 10) + 1}/f1.py:2, Thing{(i % 10) + 1}_1.run_1, "
        f"services/f{(i % 10) + 1}.py::run_1\n" for i in range(1, 70)))
    t0 = time.time()
    try:
        code, out, _ = council(apf, "memory", "check")
    except subprocess.TimeoutExpired:
        code, out = -1, "timed out after 120 s"
    took = time.time() - t0
    check("memory check: a memory with an anchor on every entry is checked in seconds, not minutes",
          code == 1 and "69 stale anchor(s) across 69 entries" in out and took < 60, f"{took:.1f} s: {out}")

@part("runs")
def runs_citation_check(tmp):
    # Memory: with a run open, the paths given add to the run's own keys
    msel = new_repo(tmp, "memsel")
    write(os.path.join(msel, ".council", "council.config.md"), CONFIG)
    write(os.path.join(msel, "webapp", "backend", "main.py"), "x = 1\n")
    write(os.path.join(msel, ".council", "conventions.md"),
          "# m\n## Accepted Patterns\n### AP-1: bare except in the router\n**Scope:** webapp/backend/**\n"
          "### AP-2: the frontend polls\n**Scope:** webapp/frontend/**\n"
          "## Enforced Conventions\n### EC-1: plans that touch migrations include a rollback task\n**Scope:** council-plan\n"
          "### EC-2: credentials come from the keyring on purpose\n**Scope:** hunt\n")
    code, selrun, _ = council(msel, "run", "open", "council-plan")
    selrun = selrun.strip()
    write_plan(selrun, selected=("hunt",))
    council(msel, "seat", "hunt", "queued")
    code, out, _ = council(msel, "memory", "select", "webapp/backend")
    check("memory select: with a run open, the paths given add to the run's seats and mode",
          all(i in out for i in ["AP-1", "EC-1", "EC-2"]) and "AP-2" not in out and "3 scoped and 0 every-run entries of 4 apply" in out, out)
    code, selrun2, _ = council(msel, "run", "open", "council-research", "--alongside")
    code, out, err = council(msel, "memory", "select", "webapp/backend/")
    check("memory select: with several runs open, only the paths given count — and it says so",
          code == 0 and "AP-1" in out and "EC-1" not in out and "several runs are open" in err, out + err)
    council(msel, "run", "close", "--run", selrun2.strip(), "--status", "abandoned")
    council(msel, "run", "close", "--run", selrun, "--status", "abandoned")

    # Citation and origin check
    write(os.path.join(run, "synthesis.md"),
          "# Synthesis — eval\n## Kept\n1 · P2 · Principle 3 · src/stats.py:7-9 · median · from: fowler#1\n"
          "2 · P1 · Principle 5 · src/stats.py:1-2 · old lines · from: beck#1\n"
          "3 · P2 · Principle 1 · src/report.py:5 · the uncommitted line · from: x\n"
          "4 · P3 · Principle 2 · `src/stats.py:7–9` · a backticked cite with an en dash · from: z\n"
          "5 · P2 · Principle 3 · src/stats.py:1,7-9 · a list: a base line and branch lines · from: y\n"
          "6 · P3 · Principle 3 · src/stats.py:9, 7-8 · a list out of order, with a blank · from: y\n"
          "## Cut\nC1 · P3 · Principle 1 · src/report.py:99 · past the end · from: gone · why: repeats from: beck\n"
          "C2 · P3 · Principle 1 · src/stats.py:1,10,7-9 · a list with its middle piece past the end · from: y · why: x\n")
    code, out, _ = council(repo, "check")
    check("check: fails on a broken citation", code == 1 and "2 broken citation" in out, out)
    check("check: new lines on the branch are 'introduced'", re.search(r"synthesis#1\s+src/stats\.py:7-9\s+ok · introduced", out) is not None, out)
    check("check: lines from the base are 'pre-existing'", re.search(r"synthesis#2\s+src/stats\.py:1-2\s+ok · pre-existing", out) is not None, out)
    check("check: uncommitted lines are 'introduced'", re.search(r"synthesis#3\s+src/report\.py:5\s+ok · introduced", out) is not None, out)
    check("check: backticks and en-dash ranges resolve", re.search(r"synthesis#4\s+src/stats\.py:7–9\s+ok · introduced", out) is not None, out)
    check("check: a comma list of lines and ranges passes, and every piece is blamed (base + branch = 'touched')",
          re.search(r"synthesis#5\s+src/stats\.py:1,7-9\s+ok · touched", out) is not None, out)
    check("check: a list's pieces may come in any order, with blanks after the commas",
          re.search(r"synthesis#6\s+src/stats\.py:9, 7-8\s+ok · introduced", out) is not None, out)
    check("check: a list with one piece past the end is bad-line",
          re.search(r"synthesis#C2\s+src/stats\.py:1,10,7-9\s+bad-line \(the file has 9 lines\)", out) is not None, out)
    check("check: reads cut items too", re.search(r"synthesis#C1\s+src/report\.py:99\s+bad-line", out) is not None, out)
    check("check: writes check.md", os.path.isfile(os.path.join(run, "check.md")))

@part("citations")
def citation_shapes(tmp):
    # Citation shapes models really write: every place a field names is read and checked, a shape
    # the reader can't parse says so, and nothing it couldn't check is ever counted as fine.
    cites = new_repo(tmp, "cites")
    write(os.path.join(cites, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(cites, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(cites, "web", "main.py"), "".join(f"code {i}\n" for i in range(1, 701)))
    write(os.path.join(cites, "web", "db.py"), "".join(f"db {i}\n" for i in range(1, 31)))
    write(os.path.join(cites, "sub dir", "my file.py"), "a\nb\nc\n")
    write(os.path.join(cites, "Makefile"), "all:\n\ttrue\n")
    git(cites, "add", "-A")
    git(cites, "commit", "-q", "-m", "base")
    code, crun, _ = council(cites, "run", "open", "council-review")
    crun = crun.strip()
    shapes = [
        ("web/main.py:455/474", "ok"), ("web/main.py:254-268+", "ok"), ("web/main.py:148-150+170", "ok"),
        ("web/main.py:12:5", "ok"), ("web/main.py:L58", "ok"), ("web/main.py#L12", "ok"), ("web/main.py:328,", "ok"),
        ("web/main.py:335-341 (start_run before try)", "ok"), ("web/main.py:75, web/db.py:9-10", "ok"),
        ("web/main.py:533, :7", "ok"), ("web/main.py:40 and web/db.py:12", "ok"),
        ("[web/main.py:40](web/main.py#L40)", "ok"), ("**web/main.py:5**", "ok"), ("'web/main.py:5'", "ok"),
        ("web/main.py:5 → web/db.py:2", "ok"), ("web/main.py:5—7", "ok"), ("web/main.py:5..7", "ok"),
        ("web/main.py:5;25", "ok"), ("web/main.py:5.", "ok"), ("web/main.py: 2", "ok"), ("Makefile:2", "ok"),
        ("sub dir/my file.py:3", "ok"), ("web/main.py:5 (see web/db.py)", "ok"),
        ("`git grep -n TIMEOUT web/` → web/main.py:12: TIMEOUT = 30", "ok"),
        ("web/main.py:0", "bad-line (there is no line 0)"),
        ("web/main.py:20-10", "bad-line (20-10 runs backwards)"),
        ("web/main.py:40, web/db.py:99", "bad-line (web/db.py:99 — the file has 30 lines)"),
        ("web/main.py:12, web/ghost.py:3", "missing-file (web/ghost.py)"),
        ("web/main.py:5x", "unreadable (web/main.py:5x — write it as path:line)"),
        ("web/scaner.py", "missing-file"), ("web/ghost/", "missing-file"), ("web/missing.py:handle", "missing-file"),
        ("web/main.py::run_scan", "no-line (the path exists)"), ("web/", "no-line (the path exists)"),
        ("`curl -s localhost:8000/health` → 200", "n/a (command)"),
        ("https://example.com/docs/page.html#L5", "n/a (link)"),
        ("web/main.py:10 and 9999", "bad-line (the file has 700 lines)"),
        ("web/main.py:10, line 9999", "bad-line (the file has 700 lines)"),
        ("web/db.py:5 & 9999", "bad-line (the file has 30 lines)"),
        ("web/main.py:10 and 20", "ok"), ("web/main.py:10 or 12", "ok"), ("web/main.py: line 10", "ok"),
        ("web/main.py lines 10-12", "ok"), ("web/main.py:  12", "ok"),
        ("web/main.py:5 and 9 other callers", "ok"), ("web/main.py:40 (extract to web/lib/retry.py)", "ok"),
        ("ghost.py lines 10-12", "missing-file"),
        ("the auth layer", "no-citation (a review item needs a path:line)"),
        ("-", "no-citation (a review item needs a path:line)"),
        ("n/a", "no-citation (a review item needs a path:line)"),
    ]
    # The summary's own arithmetic, from the table above: broken, path-but-no-line, and not checked.
    n_broken = sum(1 for _, w in shapes if not w.startswith(("ok", "n/a", "no-line", "deleted"))) + 1
    n_noline = sum(1 for _, w in shapes if w.startswith("no-line"))
    n_unchecked = sum(1 for _, w in shapes if w.startswith("n/a"))
    write(os.path.join(crun, "synthesis.md"), "# Synthesis\n## Kept\n" + "".join(
        f"{i} · P2 · Principle 1 · {c} · shape {i} · from: x#{i}\n" for i, (c, _) in enumerate(shapes, 1))
        + f"{len(shapes) + 1} · P2 · OWASP A01 | Access control · web/db.py:99 · a pipe inside the principle\n")
    code, out, _ = council(cites, "check")
    lines = {l.split("  ", 1)[0]: l for l in out.splitlines()}
    wrong = [(i, c, lines.get(f"synthesis#{i}", "?")) for i, (c, want) in enumerate(shapes, 1)
             if not lines.get(f"synthesis#{i}", "").endswith("  " + want)]
    check("check: every citation shape models write gets the right verdict, never a false missing-file or bad-line",
          not wrong, "\n".join(f"{i} {c!r} -> {l}" for i, c, l in wrong))
    check("check: a pipe inside the principle doesn't shift the fields — the citation is still read",
          lines.get(f"synthesis#{len(shapes) + 1}", "").endswith("web/db.py:99  bad-line (the file has 30 lines)"), out)
    check("check: the summary counts broken, line-less and unchecked citations apart, and fails",
          code == 1 and f"check: {len(shapes) + 1} items, {n_broken} broken citation(s) · {n_noline} name a path but no line"
          f" · {n_unchecked} not checked (a command, a link, an area or no path)" in out, out)
    write(os.path.join(crun, "brief.md"), "# Brief\n## Seats\n### shapes — A\n- ref: none\n### map — B\n- ref: none\n"
          "### res — C\n- ref: none\n")
    write(os.path.join(crun, "seats", "shapes.md"), "# Shapes — x (council-review)\nref: none\n## Index\n"
          + "".join(f"{i} · P2 · Principle 1 · {shapes[i + 6][0]} · t\n" for i in range(1, 6)))
    write(os.path.join(crun, "seats", "map.md"), "# Map — x (council-init)\nref: none\n## Index\n"
          "1 · map · Where things live · web/scaner.py · a typo\n2 · map · Flows · web/main.py::run · a symbol\n"
          "3 · map · Flows · web/main.py: 2 · a blank after the colon\n")
    write(os.path.join(crun, "seats", "res.md"), "# Res — x (council-research)\nref: none\n## Index\n"
          "1 · strong · code · `git grep -n X web/` → web/main.py:12: X = 30 · t\n"
          "2 · moderate · runtime · `curl -s localhost:8000/health` → 200 · t\n")

    # A plan, research or post-game cites "<path or area>": a name that is on disk nowhere is an area,
    # or a file the work would still write — never a broken citation. A review item must name a place.
    areas = new_repo(tmp, "areas")
    write(os.path.join(areas, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(areas, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(areas, "src", "auth", "session.py"), "".join(f"l{i}\n" for i in range(1, 11)))
    git(areas, "add", "-A")
    git(areas, "commit", "-q", "-m", "base")
    code, arun, _ = council(areas, "run", "open", "council-plan")
    arun = arun.strip()
    write(os.path.join(arun, "brief.md"), "# Brief\n## Seats\n### fowler — Structure\n- ref: none\n")
    write(os.path.join(arun, "seats", "fowler.md"), "# Fowler — Structure (council-plan)\nref: none\n## Index\n"
          "1 · must · P2 · src/auth/tokens.py · a module still to write · t\n"
          "2 · should · P4 · src/auth/session.py:3 · one seam · t\n"
          "3 · could · P1 · n/a · name the flag once · t\n"
          "4 · could · P1 · CI/CD · the pipeline · t\n"
          "5 · could · P1 · tests/test_*.py · a glob · t\n"
          "6 · could · P1 · asyncio.gather · a library call · t\n")
    code, out, _ = council(areas, "check", os.path.join(arun, "seats", "fowler.md"))
    check("check: ... and check says what they are instead of missing-file",
          code == 0 and "nothing on disk by that name" in out and "5 not checked" in out and "missing-file" not in out, out)
    council(areas, "run", "close", "--status", "abandoned")
    nocite = new_repo(tmp, "nocite")
    write(os.path.join(nocite, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(nocite, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(nocite, "a.py"), "".join(f"l{i}\n" for i in range(1, 10)))
    git(nocite, "add", "-A")
    git(nocite, "commit", "-q", "-m", "base")
    code, nrun, _ = council(nocite, "run", "open", "council-review")
    nrun = nrun.strip()
    write(os.path.join(nrun, "brief.md"), "# Brief\n## Seats\n### hunt — Security\n- ref: none\n")
    write(os.path.join(nrun, "seats", "hunt.md"), "# Hunt — Security (council-review)\nref: none\n## Index\n"
          "1 · P1 · Principle 3 · Login has no rate limit\n2 · P2 · Principle 1 · n/a · Tokens never expire\n")
    code, out, _ = council(nocite, "check", os.path.join(nrun, "seats", "hunt.md"))
    check("check: ... and check names it: a review item needs a path:line",
          code == 1 and out.count("no-citation (a review item needs a path:line)") == 2, out)

    # A file the change only renamed: the diff calls every line new, blame knows better
    ren = new_repo(tmp, "renamed")
    write(os.path.join(ren, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(ren, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(ren, "app", "moved.py"), "".join(f"old line {i}\n" for i in range(1, 41)))
    git(ren, "add", "-A")
    git(ren, "commit", "-q", "-m", "base")
    git(ren, "checkout", "-q", "-b", "feature")
    git(ren, "mv", "app/moved.py", "app/renamed.py")
    git(ren, "commit", "-q", "-m", "move")
    code, rrun, _ = council(ren, "run", "open", "council-review")
    rrun = rrun.strip()
    council(ren, "index")
    write(os.path.join(rrun, "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P2 · Naming · app/renamed.py:10 · an old bug in a file the change only moved · from: hunt#1\n")
    code, out, _ = council(ren, "check")
    check("check: in a file the change only renamed, an untouched line stays 'pre-existing'",
          code == 0 and "app/renamed.py:10  ok · pre-existing" in out, out)
    if re.match(r"^[A-Za-z]:", slash(ren)):          # Windows: /c/… and a lower-case drive name one file
        unix = "/" + slash(ren)[0].lower() + slash(ren)[2:]
        write(os.path.join(rrun, "synthesis.md"), "# Synthesis\n## Kept\n"
              f"1 · P2 · Naming · {unix}/app/renamed.py:10 · the path as Git Bash prints it · from: hunt#1\n"
              f"2 · P2 · Naming · {slash(ren).lower()}/app/renamed.py:10 · a lower-case drive · from: hunt#2\n")
        code, out, _ = council(ren, "check")
        check("check: a citation written /c/… or with a lower-case drive keeps its origin",
              code == 0 and out.count("ok · pre-existing") == 2 and "origin unknown" not in out, out)

    # Code the change deleted or moved: a finding about it belongs to the change, never to the past
    moved = new_repo(tmp, "moved")
    write(os.path.join(moved, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(moved, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(moved, "app", "api.py"), "def delete_account(user, target):\n    \"\"\"Delete an account.\"\"\"\n"
          "    if not user.is_admin:\n        raise PermissionError(\"admins only\")\n    target.delete()\n")
    write(os.path.join(moved, "app", "guard.py"), "def check(token):\n    return token == EXPECTED\n")
    write(os.path.join(moved, "app", "bank.py"), "lock.acquire()\ncheck_balance()\nledger.debit()\nlock.release()\n")
    write(os.path.join(moved, "app", "old.py"), "a = 1\nb = 2\nc = 3\n")
    git(moved, "add", "-A")
    git(moved, "commit", "-q", "-m", "base")
    git(moved, "checkout", "-q", "-b", "feature")
    write(os.path.join(moved, "app", "api.py"), "def delete_account(user, target):\n    \"\"\"Delete an account.\"\"\"\n"
          "    target.delete()\n")
    write(os.path.join(moved, "app", "bank.py"), "lock.acquire()\nledger.debit()\ncheck_balance()\nlock.release()\n")
    git(moved, "rm", "-q", "app/guard.py")
    git(moved, "commit", "-q", "-am", "simplify")
    code, mrun, _ = council(moved, "run", "open", "council-review")
    council(moved, "index")
    write(os.path.join(mrun.strip(), "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P1 · Least privilege · app/api.py:1-3 · the change removed the admin check · from: hunt#1\n"
          "2 · P2 · Least privilege · app/api.py:3 · guard removed right before delete · from: hunt#2\n"
          "3 · P1 · Authentication · app/guard.py:2 · the change deleted the token check · from: hunt#3\n"
          "4 · P1 · Ordering · app/bank.py:2 · the debit now runs before the balance check · from: hunt#4\n"
          "5 · P3 · Naming · app/old.py:2 · an untouched file · from: hunt#5\n"
          "6 · P3 · Naming · app/api.py:1 · a line away from the removed ones · from: hunt#6\n"
          "7 · P3 · Naming · app/guard.py:9 · past the end of the deleted file · from: hunt#7\n")
    code, out, _ = council(moved, "check")
    check("check: lines next to code the change removed are 'touched', not 'pre-existing'",
          "synthesis#1  app/api.py:1-3  ok · touched" in out and "synthesis#2  app/api.py:3  ok · touched" in out, out)
    check("check: a line the change moved is 'touched'", "synthesis#4  app/bank.py:2  ok · touched" in out, out)
    check("check: a file the change deleted is its own verdict, checked against the base — never missing-file",
          re.search(r"synthesis#3  app/guard\.py:2  deleted \(.*\) · touched", out) is not None
          and "synthesis#7  app/guard.py:9  bad-line (the deleted file had 2 lines)" in out, out)
    check("check: lines away from the change stay 'pre-existing'",
          "synthesis#5  app/old.py:2  ok · pre-existing" in out and "synthesis#6  app/api.py:1  ok · pre-existing" in out
          and "7 items, 1 broken citation(s)" in out, out)
    # The run's own files, cited the way the helper names them: found in the run, never "missing-file"
    write(os.path.join(mrun.strip(), "gates", "tests.txt"), "1 passed\n2 failed: test_admin_only\n")
    write(os.path.join(mrun.strip(), "context", "note.md"), "# Note\nthe guard moved\n")
    write(os.path.join(mrun.strip(), "verify-1.md"), "# Verification\n\n| # | Item | Verdict | Evidence |\n")
    write(os.path.join(mrun.strip(), "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P1 · Tests · gates/tests.txt:2 · the admin test fails · from: gate:tests\n"
          "2 · P2 · Context · context/note.md:2 · the brief's note · from: hunt#1\n"
          "3 · P2 · Verifier · verify-1.md:3 · the verifier's table · from: hunt#2\n"
          "4 · P2 · Past the end · context/note.md:9 · a line the note hasn't · from: hunt#3\n"
          "5 · P2 · Nowhere · gates/lint.txt:1 · a file nobody wrote · from: hunt#4\n")
    code, out, _ = council(moved, "check")
    check("check: citations of the run's own files (gates/…, context/…, verify-1.md) are found in the run",
          "synthesis#1  gates/tests.txt:2  ok · run file" in out and "synthesis#2  context/note.md:2  ok · run file" in out
          and "synthesis#3  verify-1.md:3  ok · run file" in out, out)
    check("check: ... and a run file's lines are still checked, and a run file that isn't there is still missing",
          "synthesis#4  context/note.md:9  bad-line" in out and "synthesis#5  gates/lint.txt:1  missing-file" in out
          and "5 items, 2 broken citation(s)" in out, out)
    if os.path.isfile(os.path.join(moved, "APP", "OLD.PY")):         # a file system that ignores case
        write(os.path.join(mrun.strip(), "synthesis.md"), "# Synthesis\n## Kept\n"
              "1 · P3 · Naming · APP/OLD.PY:2 · the path in the wrong case · from: hunt#1\n")
        code, out, _ = council(moved, "check")
        check("check: a path cited in the wrong case keeps its real origin", "APP/OLD.PY:2  ok · pre-existing" in out, out)

    # Old lines never read as new for technical reasons: a SHA-256 repository, a line-ending rewrite
    sha = os.path.join(tmp, "sha256")
    os.makedirs(sha)
    try:                                    # git < 2.29 has no SHA-256 repositories: skip that one check
        git(sha, "init", "-q", "--object-format=sha256")
        sha256 = True
    except subprocess.CalledProcessError:
        sha256 = False
        print("[SKIP] check: origins hold in a SHA-256 repository (this git has no --object-format)")
    if sha256:
        git(sha, "symbolic-ref", "HEAD", "refs/heads/main")
        write(os.path.join(sha, ".council", "council.config.md"), "# Council config\n")
        write(os.path.join(sha, ".council", ".gitignore"), "runs/\n")
        write(os.path.join(sha, "a.py"), "l1\nl2\nl3\nl4\nl5\n")
        git(sha, "add", "-A")
        git(sha, "commit", "-q", "-m", "base")
        git(sha, "checkout", "-q", "-b", "feature")
        append(os.path.join(sha, "a.py"), "l6\nl7\n")
        git(sha, "commit", "-q", "-am", "more")
        code, srun, _ = council(sha, "run", "open", "council-review")
        council(sha, "index")
        write(os.path.join(srun.strip(), "synthesis.md"), "# Synthesis\n## Kept\n"
              "1 · P3 · P · a.py:2 · old · from: x#1\n2 · P3 · P · a.py:7 · new · from: x#2\n")
        code, out, _ = council(sha, "check")
        check("check: origins hold in a SHA-256 repository",
              "synthesis#1  a.py:2  ok · pre-existing" in out and "synthesis#2  a.py:7  ok · introduced" in out, out)
    eol = new_repo(tmp, "eol")
    write(os.path.join(eol, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(eol, ".council", ".gitignore"), "runs/\n")
    with open(os.path.join(eol, "a.py"), "wb") as f:
        f.write(b"l1\r\nl2\r\nl3\r\nl4\r\n")
    git(eol, "add", "-A")
    git(eol, "commit", "-q", "-m", "base")
    git(eol, "checkout", "-q", "-b", "feature")
    code, erun, _ = council(eol, "run", "open", "council-review")
    council(eol, "index")
    with open(os.path.join(eol, "a.py"), "wb") as f:
        f.write(b"l1\nl2\nl3 changed\nl4\n")
    write(os.path.join(erun.strip(), "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P3 · P · a.py:1-2 · old · from: x#1\n2 · P3 · P · a.py:3 · changed · from: x#2\n")
    code, out, _ = council(eol, "check")
    check("check: lines whose endings alone changed are never called 'introduced'",
          "synthesis#1  a.py:1-2  ok · origin unknown (only line endings changed)" in out
          and "synthesis#2  a.py:3  ok · introduced" in out, out)

    # A synthesis the check can't read is never a pass
    council(cites, "run", "close", "--status", "abandoned")
    code, urun, _ = council(cites, "run", "open", "council-review")
    usyn = os.path.join(urun.strip(), "synthesis.md")
    write(usyn, "# Synthesis — the first four citations are wrong\n## Kept\n"
          "| # | Sev | Principle | Cite | Title | From |\n|---|---|---|---|---|---|\n"
          "| 1 | P1 | Validation | web/ghost.py:40 | Missing check | hunt#1 |\n"
          "### 2 · P2 · Tests · web/db.py:999 · No test · from: beck#2\n"
          "3. P2 · Tests · web/db.py:500 · No test either · from: beck#3\n"
          "4 · P2 · just a title, no citation\n"
          "**5** · P2 · Tests · web/nope.py:1 · a bold number · from: beck#5\n"
          "6a · P2 · Tests · web/db.py:1 · a lettered number · from: beck#6\n## Cut\n")
    code, out, _ = council(cites, "check")
    check("check: item lines it can't read fail the check, and are counted apart from broken citations",
          code == 1 and "synthesis: 4 item line(s) check can't read" in out
          and "check: 2 items, 1 broken citation(s) · 4 item line(s) check can't read" in out, out)
    check("check: a bold or lettered item number is read",
          "synthesis#5  web/nope.py:1  missing-file" in out and "synthesis#6a  web/db.py:1  ok" in out, out)
    write(usyn, "# Synthesis\n## Kept\n## Cut\n")
    code, out, _ = council(cites, "check")
    check("check: a synthesis with no items and no (none) line is not a pass", code == 1 and "nothing was checked" in out, out)

    # Items grouped under a heading the worker chose — by area, by file, with an emoji — are still
    # items: they count towards the cap, and check reads them instead of saying nothing was checked.
    grp = new_repo(tmp, "grouped")
    write(os.path.join(grp, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(grp, ".council", ".gitignore"), "runs/\n")
    write(os.path.join(grp, "a.py"), "".join(f"l{i}\n" for i in range(1, 10)))
    git(grp, "add", "-A")
    git(grp, "commit", "-q", "-m", "base")
    code, grun, _ = council(grp, "run", "open", "council-review")
    grun = grun.strip()
    write(os.path.join(grun, "brief.md"), "# Brief\n## Seats\n### lens — Lane\n- ref: none\n- cap: 3\n")
    write(os.path.join(grun, "seats", "lens.md"), "# Lens — Lane (council-review)\nref: none\n## Index\n"
          "### Auth\n1 · P1 · P · a.py:1 · x\n2 · P1 · P · a.py:2 · y\n"
          "### `a.py` storage\n3 · P2 · P · a.py:3 · z\n"
          "### Nice to have\n4 · P3 · P · a.py:4 · w\n5 · P3 · P · a.py:5 · v\n\n### 1. x\nThe body · with a dot.\n")
    write(os.path.join(grun, "synthesis.md"), "# Synthesis\n## KEPT\n### Security\n"
          "1 · P1 · P · a.py:1 · a real one · from: lens#1\n"
          "   - 3 callers reach it · origin: introduced\n"
          "2 · P2 · P · a.py:2 · another · from: lens#2\n")
    code, out, _ = council(grp, "check")
    check("check: '## KEPT', a group heading and an indented note under an item are all read",
          code == 0 and "nothing was checked" not in out and "can't read" not in out
          and "check: 2 items, 0 broken citation(s)" in out, out)
    write(os.path.join(grun, "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P1 · P · a.py:1 · a real one · from: lens#1\n2) P2 — no separators at all\n")
    code, out, _ = council(grp, "check")
    check("check: a line it can't read is counted as that, never as a broken citation",
          code == 1 and "check: 1 items, 0 broken citation(s) · 1 item line(s) check can't read" in out, out)
    code, out, err = council(grp, "check", os.path.join(grun, "nope.md"))
    check("check: a named file that doesn't exist says so once (a refusal, exit 2), and never 'nothing to check'",
          code == 2 and (out + err).count("no such file") == 1 and "nothing to check" not in out + err, out + err)
    write(usyn, "# Synthesis\n## Kept\n(none) — the change only renames a file\n## Cut\n")
    code, out, _ = council(cites, "check")
    check("check: '(none)' under Kept is an honest empty result", code == 0 and "check: 0 items, 0 broken" in out, out)
    code, out, err = council(cites, "check", os.path.join(urun.strip(), "seats", "nobody.md"))
    check("check: a file named on the command line that doesn't exist is refused (exit 2), never a pass",
          code == 2 and "no such file" in err, out + err)
    council(cites, "run", "close", "--status", "abandoned")

@part("runs")
def runs_second_run(tmp):
    global run2   # later "runs" blocks carry on with these
    # A second run: refused, then alongside; never guessing
    code, _, err = council(repo, "run", "open", "council-research")
    check("run open: refuses a second in-progress run on this tree", code == 2 and "already in progress" in err and "--alongside" in err, err)
    code, run2, err = council(repo, "run", "open", "council-research", "--alongside")
    run2 = run2.strip()
    check("run open --alongside: opens it and says to pass --run", code == 0 and os.path.isdir(run2) and "--run" in err, run2 + err)
    code, out, _ = council(repo, "run", "status")
    check("run status: lists several open runs", out.count("· here") == 2 and "council-research" in out and "council-review" in out, out)
    code, out, err = council(repo, "state")
    check("state: never guesses between several open runs", code == 2 and "several runs are open" in err, out + err)
    code, out, err = council(repo, "state", "--run", run2)
    check("state --run: acts on the named run", code == 0 and "mode: council-research" in out, out + err)
    code, out, err = council(repo, "state", "--run", os.path.basename(run2))
    check("state --run: a bare folder name works too", code == 0 and "mode: council-research" in out, out + err)
    code, out, _ = council(repo, "memory", "select", "--run", run2)
    check("memory select: before any seat is recorded, an older config's roster no longer stands in (D76)",
          "AP-3" not in out and "AP-1" not in out, out)
    plan2 = read(os.path.join(run2, "run-plan.tsv"))
    append(os.path.join(run2, "run-plan.tsv"), "seat\tghost\tdisposition\tselected\tthis check's seat\n")
    code, out, _ = council(repo, "memory", "select", "--run", run2)
    check("memory select: ... the seats the run's plan selects do", "AP-3" in out and "AP-1" not in out, out)
    write(os.path.join(run2, "run-plan.tsv"), plan2)

    # Seat-file formats (in the second run)
    seats2 = os.path.join(run2, "seats")
    write(os.path.join(run2, "brief.md"),
          "# Brief — formats\n## Seats\n"
          f"### pair — Frontend and UX (Dodds, Norman)\n- ref: `{ref('quality-frontend.md')}`\n- ref: {ref('quality-ux.md')}\n- cap: 4\n"
          "### listy — A list-style index\n- ref: none\n"
          "### multi — Several lines in one citation\n- ref: none\n"
          "### hollow — Header only\n- ref: none\n"
          "### messy — Unreadable index lines\n- ref: none\n")
    write(os.path.join(seats2, "pair.md"),
          f"# Pair — Frontend and UX (council-research)\nref: {first_heading('quality-frontend.md')}\nref: {first_heading('quality-ux.md')}\n"
          "## Index\n1 · strong · Principle 1 · `src/stats.py:1–2` · a backticked path and an en-dash range\n")
    write(os.path.join(seats2, "listy.md"),
          "# Listy — list-style (council-research)\nref: none\n## Index\nMost important first:\n"
          "- 1 · moderate · inquiry · src/report.py:1 · written as a list item\n\n### 1. written as a list item\nThe body.\n")
    write(os.path.join(seats2, "multi.md"),
          "# Multi — several lines (council-research)\nref: none\n## Index\n"
          "1 · moderate · inquiry · src/stats.py:2,7-9 · one claim cites a line and a range\n")
    write(os.path.join(seats2, "hollow.md"), "# Hollow — header only (council-research)\nref: none\nquestion: q\n## Index\n")
    write(os.path.join(seats2, "messy.md"), "# Messy — x (council-research)\nref: none\n## Index\n1) P2 — no separators at all\n")

    # A section is read by what it calls itself, and an entry by its own marks: a heading's aside, a
    # title that happens to say "retired", or a **Deprecated:** line about the code never drop a
    # settled entry. The user settled these; silently withholding them is the failure this guards.
    write(os.path.join(msec, ".council", "conventions.md"),
          "# m\n## Accepted Patterns — intentional; never re-propose these\n"
          "### AP-1: live one\n"
          "### AP-2: Superseded verdict rows stay in the archive\n**Pattern:** kept for audit\n"
          "### AP-3: The (retired) v1 route still answers 410\n**Pattern:** on purpose\n"
          "## Enforced Conventions (replaces the deprecated STYLE.md)\n"
          "### EC-1: Retired flags stay registered in the manifest\n**Rule:** never delete a flag row\n"
          "### EC-2: Never call the old loader\n**Rule:** use load()\n"
          "**Deprecated:** `load_v1()` — kept only for the migration script\n"
          "### EC-3: accepted after a proposal\n**Status:** accepted (proposed 2026-07-01, approved 2026-07-02)\n"
          "### EC-4: a superseded field that says no\n**Pattern:** x · **Superseded:** no\n"
          "### Notes on the draft-flag protocol\nSome notes about EC-1.\n"
          "### EC-5: after a note sub-heading\n**Rule:** y\n"
          "## Decisions — each supersedes an older ADR\n### D-1: the user ruled\n")
    code, out, _ = council(msec, "memory", "select", "x.py")
    check("memory select: a settled section with 'propose' or 'deprecated' further along its heading still serves",
          code == 0 and all(f"{i} ·" in out for i in ["AP-1", "AP-2", "AP-3", "EC-1", "EC-2", "EC-3", "EC-4", "EC-5", "D-1"])
          and "9 every-run entries of 9 apply" in out and "retired or not yet accepted" not in out, out)
    write(os.path.join(msec, ".council", "conventions.md"),
          "# Accepted Patterns\n## AP-1: live\n# Rejected\n## AP-2: the user said no\n# Retired\n### EC-3: withdrawn rule\n")
    code, out, _ = council(msec, "memory", "select", "x.py")
    check("memory select: with #-level sections, a '# Rejected' or '# Retired' one is not served either",
          "AP-1 ·" in out and "AP-2" not in out and "EC-3" not in out
          and "1 every-run entries of 1 apply" in out, out)
    write(os.path.join(msec, ".council", "conventions.md"),
          "# m\n## Enforced Conventions\n### EC-32: An EC-17 cascade carries an assertion\n"
          "**Convention:** it extends two rules:\n- **EC-17 cascade** — the real flag path\n"
          "- **EC-9 verdicts** — stay pinned\n**Scope:** webapp/backend/**\n"
          "### EC-40: the old endpoint\n**Rule:** clients call /risk\n"
          "- **EC-41 replaces this** for batch callers\n**Retired:** 2026-09-10 — superseded by EC-41\n"
          "- **EC-13 — a rule of its own, written inside another entry.** never Z\n")
    code, out, _ = council(msec, "memory")
    check("memory: a bold-id bullet inside a heading entry is that entry's body, not an entry of its own",
          "EC-32 · An EC-17 cascade carries an assertion · scope: webapp/backend/**" in out
          and "EC-40 · the old endpoint · not served (marked retired)" in out
          and not any(f"{i} ·" in out for i in ["EC-17", "EC-9", "EC-41", "EC-13"]), out)
    check("memory: ... and a bullet written as an entry of its own inside one is named, not dropped in silence",
          "not read" in out and "EC-13" in out, out)
    write(os.path.join(msec, ".council", "conventions.md"),
          "# m\n## Enforced Conventions\n1. **EC-1 — a numbered entry.** never X\n"
          "2. **EC-2 — another.** never Y\n   **Scope:** src/**\n- EC-3: a plain bullet — never Z\n")
    code, out, err = council(msec, "memory", "select", "src/a.py")
    check("memory select: numbered bold entries are read like bullet ones",
          "EC-1 ·" in out and "EC-2 ·" in out and "1 scoped and 1 every-run entries of 2 apply" in out, out)
    check("memory select: ... and a plain bullet that names an id is warned about, never dropped in silence",
          "EC-3" in err and "not read" in err, err)
    write(os.path.join(msec, ".council", "conventions.md"), msec_conv)   # as the later doctor check expects
    write(os.path.join(seats2, "pair.md"),
          f"# Pair — Frontend and UX (council-research)\nref: {first_heading('quality-frontend.md')}\n"
          "## Index\n1 · strong · Principle 1 · src/stats.py:1 · x\n")


@part("collect")
def unbriefed_decisions(tmp):
    """#61: the step into Work warns, on stderr and without changing its line or exit, about each of the user's
    decisions recorded before brief.md was last written that the brief does not carry, word for word (line breaks,
    blanks and case aside); a brief written before the decision owes nothing."""
    repo = new_repo(tmp, "unbriefed")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(repo, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    write_plan(run, selected=("chair", "w1"))
    council(repo, "state", "decision=Go ahead with the Squad, four seats")
    seats = "## Seats\n### w1 — tests (Beck)\n- ref: none\n- out: seats/w1.md\n- cap: 8\n"
    brief = os.path.join(run, "brief.md")
    write(brief, "# Brief\n" + seats)
    council(repo, "state", "phase=prepare")
    code, out, err = council(repo, "state", "phase=work")
    check("state phase=work: a brief that leaves out the user's decision is warned about on stderr before any seat "
          "is dispatched, naming the words and the next step; the state line and the exit are as before",
          code == 0 and out.startswith("state: phase work · in-progress") and "WARNING brief.md (written " in err
          and '"Go ahead with the Squad, four seats"' in err and "quote it word for word in the brief before you "
          "dispatch" in err and "WARNING" not in out, out + err)

    def warned(words, stamp=None):
        write(brief, words)
        if stamp:
            os.utime(brief, (stamp, stamp))
        return council(repo, "state", "phase=work")[2]

    said = warned("# Brief\n- The user's decisions: \u201cgo ahead with the\n  Squad, four seats\u201d\n" + seats)
    check("state phase=work: a brief that carries the words, wrapped across a line, in curly quotes and another case, "
          "is not warned about", "WARNING" not in said, said)
    said = warned("# Brief\n- The user's decisions: go ahead with the Squad\n" + seats)
    check("state phase=work: a brief that carries only part of the words is warned about",
          "does not carry the user's decision" in said, said)
    said = warned("# Brief\n" + seats, 946684800)                          # 2000-01-01: before the decision
    check("state phase=work: a brief written before the decision owes it nothing", "WARNING" not in said, said)


@part("lifecycle")
def runs_found_by_session(tmp):
    # A run whose code root is a worktree is found from the main checkout by the session that drives it
    # (in run 2 every command needed --run) — never another session's run, and never one of several.
    main = new_repo(tmp, "by-session")
    write(os.path.join(main, "a.txt"), "a\n")
    write(os.path.join(main, ".council", "council.config.md"), "# Council config\n")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "init")
    wt, wt2 = os.path.join(main, ".claude", "worktrees", "feat"), os.path.join(main, ".claude", "worktrees", "feat2")
    git(main, "worktree", "add", "-q", "-b", "feat", wt)
    git(main, "worktree", "add", "-q", "-b", "feat2", wt2)
    me, other = session("sess-me"), session("sess-other")
    _, out, _ = council(main, "run", "open", "council-review", "--code-root", wt, env=me)
    run = out.strip().splitlines()[-1] if out.strip() else ""
    code, out, err = council(main, "state", "next=found by session", env=me)
    check("state: from the main checkout, the run this session drives is found though its code root is a worktree",
          code == 0 and run != "" and "next: found by session" in read(os.path.join(run, "session-state.md")), out + err)
    code, out, err = council(main, "state", "next=not mine", env=other)
    check("state: another session's run on another tree is never picked — the refusal still names --run",
          code == 2 and "--run" in err and "not mine" not in read(os.path.join(run, "session-state.md")), out + err)
    council(wt2, "run", "open", "council-review", env=me)
    code, out, err = council(main, "state", "next=which one", env=me)
    check("state: a session driving two runs on other trees is told to pass --run, and nothing is written",
          code == 2 and "--run" in err and "which one" not in read(os.path.join(run, "session-state.md")), out + err)

@part("lifecycle")
def runs_another_sessions_run(tmp):
    # Two sessions on one tree: a command that writes never acts on the run another session drives, unless --run
    # names it; a command that reads still finds it. A sub-agent shares its Chair's session id, so its calls are
    # the Chair's own. The header fields the open writes are never `council state`'s to change.
    two = new_repo(tmp, "two-sessions")
    write(os.path.join(two, ".council", "council.config.md"), "# Council config\n")
    a, b = session("sess-a"), session("sess-b")
    _, out, _ = council(two, "run", "open", "review", env=a)
    run = out.strip().splitlines()[-1] if out.strip() else ""
    st = os.path.join(run, "session-state.md")
    check("run open: the mode without council- is the same mode", "mode: council-review" in read(st), out)
    code, out, err = council(two, "state", "status=paused", env=b)
    check("state: another session's live run on this tree is refused to a command that writes, naming the takeover "
          "the user decides", code == 2 and "driven by another session (sess-a)" in err and "run resume --run" in err
          and "status: in-progress" in read(st), out + err)
    code, out, err = council(two, "status", "--line", env=b)
    code2, out2, err2 = council(two, "state", env=b)
    check("status and a bare state still read another session's run", code == 0 and code2 == 0 and
          "status: in-progress" in out2, out + err + out2 + err2)
    code, out, err = council(two, "state", "next=by name", "--run", os.path.basename(run), env=b)
    check("state: --run naming another session's run is honoured", code == 0 and "next: by name" in read(st), out + err)
    write_plan(run, selected=("chair", "w1"))
    code, out, err = council(two, "state", "decision=go on", env=a)
    code2, out2, err2 = council(two, "seat", "w1", "running", "agent=a1", env=a)
    check("state and seat: a sub-agent's call carries its Chair's session id, so it acts on the Chair's run",
          code == 0 and code2 == 0 and "go on" in read(st), out + err + out2 + err2)
    code, out, err = council(two, "run", "open", "council-plan", env=b)
    check("run open: refused beside another session's run, saying whose it is and to ask the user before resuming "
          "or abandoning it", code == 2 and "driven by another session (sess-a)" in err and "ask the user" in err,
          out + err)
    for word in ("plan-schema=", "mode=council-init", "session=sess-b", "start-head=x", "code-root=/x"):
        before = read(st)
        code, out, err = council(two, "state", word, env=a)
        check("state %s: refused, naming the command that writes it; the state unchanged" % word,
              code == 2 and "council run" in err and read(st) == before, out + err)
    code, out, err = council(two, "run", "open", "council-plan", "--alongside", "--session", "abc:plan-schema")
    check("run open --session: an id with a mark no id holds (a colon, a newline) is refused before any folder is "
          "made", code == 2 and "--session takes" in err
          and len(os.listdir(os.path.join(two, ".council", "runs"))) == 1, out + err)
    code, out, err = council(two, "run", "resume", "--session", "a b")
    check("run resume --session: an id with a space is refused", code == 2 and "--session takes" in err
          and "session: sess-a" in read(st), out + err)
    code, out, err = council(two, "run")
    check("run: its usage line names every run command, repair among them",
          code == 2 and "run events [show|check|repair]" in err and "run export" in err, err)


@part("lifecycle")
def runs_close_tail_and_closed_hints(tmp):
    # A close that dies after its state write leaves no close event; the next close adds it.
    tail = new_repo(tmp, "close-tail")
    write(os.path.join(tail, ".council", "council.config.md"), "# Council config\n")
    run = council(tail, "run", "open", "council-review")[1].strip().splitlines()[-1]
    write_plan(run, selected=("chair", "w1"))
    council(tail, "seat", "w1", "done", "agent=a1", "tokens=20000")
    to_deliver(tail)
    council(tail, "run", "close")
    stream = os.path.join(run, "events.tsv")
    write(stream, "".join(line for line in read(stream).splitlines(True) if "\trun.closed\t" not in line))
    code, out, err = council(tail, "run", "close", "--run", os.path.basename(run))
    check("run close: on a closed run whose close stopped after its state write, the close event is added, it says "
          "so, and no seat record (ledger.tsv) is written (D76)", code == 0 and "now done: the close event" in out
          and not os.path.exists(os.path.join(tail, ".council", "ledger.tsv"))
          and [e for e in events(run) if e[3] == "run.closed"], out + err)
    code, out, err = council(tail, "run", "close", "--run", os.path.basename(run))
    check("run close: once all is on record, a close again changes nothing",
          code == 0 and "nothing changed" in out and len([e for e in events(run) if e[3] == "run.closed"]) == 1,
          out + err)
    code, out, err = council(tail, "run", "close", "--status", "paused", "--run", os.path.basename(run))
    check("run close --status paused on a closed run: refused, naming a new run as the next step",
          code == 2 and "council run open council-review" in err, out + err)
    code, out, err = council(tail, "status", "--line")
    check("status: with no open run, the refusal names the newest closed run's --run",
          code == 2 and "--run " + os.path.basename(run) in err, out + err)
    bare = new_repo(tmp, "index-no-commit")
    write(os.path.join(bare, ".council", "council.config.md"), "# Council config\n")
    council(bare, "run", "open", "council-review")
    code, out, err = council(bare, "index")
    check("index: in a repo with no commit yet, the refusal says to commit once", code == 2 and "commit" in err
          and "unknown base" not in err, out + err)

@part("lifecycle")
def runs_reminders_last(tmp):
    # A reminder the Chair must act on is the last line a command prints: in run 2 the Chair cut helper
    # output with `2>&1 | tail -1` 26 times, and a reminder printed before the status line was lost.
    def merged(cwd, *args, env=None):
        p = subprocess.run([BASH, CLI, *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           encoding="utf-8", errors="replace", env=dict(GIT_ENV, **(env or {})), timeout=120)
        lines = [line for line in p.stdout.splitlines() if line.strip()]
        return p.returncode, (lines[-1] if lines else ""), p.stdout
    rem = new_repo(tmp, "reminders-last")
    write(os.path.join(rem, ".council", "council.config.md"), "# Council config\n- agent cap: 1\n")
    council(rem, "run", "open", "council-review", env=session("s-rem"))
    code, last, whole = merged(rem, "state", "waiting=Which option?")
    check("state waiting=: the alert reminder is the last line printed, so `2>&1 | tail -1` keeps it",
          code == 0 and "PushNotification" in last, whole)
    merged(rem, "seat", "w1", "done", "agent=a1", "tokens=20000")
    code, last, whole = merged(rem, "seat", "w2", "done", "agent=a2", "tokens=20000")
    check("seat: past the agent cap, the cap note is the last line printed, after the progress line",
          code == 0 and "over its cap" in last, whole)
    ro = new_repo(tmp, "reminders-open")
    write(os.path.join(ro, ".council", "council.config.md"), "# Council config\n")
    code, last, whole = merged(ro, "run", "open", "council-review")
    check("run open: the first step to take — save the request — is the last line, after the folder and the status hint",
          code == 0 and "ask.md before anything else" in last and "council status --run" in whole, whole)
    tb = new_repo(tmp, "reminders-tools")
    write(os.path.join(tb, ".council", "council.config.md"), "# Council config\n- agent cap: 1\n")
    _, out, _ = council(tb, "run", "open", "council-review")
    trun = out.strip().splitlines()[-1]
    write_plan(trun, selected=("chair", "w1", "w2"))
    write(os.path.join(trun, "run-plan.tsv"), read(os.path.join(trun, "run-plan.tsv")).replace(
        "budget\trun\tagent-cap\t10", "budget\trun\tagent-cap\t1"))
    merged(tb, "seat", "w1", "done", "agent=a1", "tokens=20000", "tools=5")
    code, last, whole = merged(tb, "seat", "w2", "done", "agent=a2", "tokens=20000", "tools=57")
    check("seat: past the cap on a plan with tool budgets, the cap note is still the last line, after the tool-call line",
          code == 0 and "over its cap" in last and "57 tool calls" in whole, whole)

@part("lifecycle")
def runs_records_all_or_nothing(tmp):
    # A damaged event stream refuses a write before anything changes, and the repair keeps a copy and drops
    # only the torn tail (helper-runs-6: the state was written, its event refused, and the close's own records were skipped).
    aon = new_repo(tmp, "all-or-nothing")
    write(os.path.join(aon, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(aon, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    st, ev = os.path.join(run, "session-state.md"), os.path.join(run, "events.tsv")
    with open(ev, "a", encoding="utf-8", newline="") as f:
        f.write("1\t2\t2026-10-01T00:00:00Z\trun.ph")              # a writer killed in the middle of a row
    before = read(st)
    code, out, err = council(aon, "state", "phase=prepare", "next=never")
    check("state: a torn event stream refuses the call before anything is written, and names the repair",
          code == 2 and "council run events repair" in err and read(st) == before, err)
    seats_before = read(os.path.join(run, "seats.tsv"))       # run open writes its header
    code, out, err = council(aon, "seat", "w1", "done", "tokens=20000")
    check("seat: the same refusal, with nothing written to seats.tsv or usage.tsv",
          code == 2 and "council run events repair" in err and read(os.path.join(run, "seats.tsv")) == seats_before
          and not os.path.exists(os.path.join(run, "usage.tsv")), err)
    code, out, err = council(aon, "correct", "w1", "tokens=30000", "agents=1", "evidence=the notification said 30000")
    check("correct: the same refusal, and no correction is written",
          code == 2 and "council run events repair" in err and not os.path.exists(os.path.join(run, "corrections.jsonl")), err)
    write(os.path.join(run, "ask.md"), "# Ask — x\nsource: said at the time\n## In your words\nfix it\n")
    code, out, err = council(aon, "ask", "save")
    check("ask save: a state write that records no event still works on a torn stream (it never said nothing was written)",
          code == 0 and "ask-saved:" in read(st), out + err)
    before = read(st)
    code, out, err = council(aon, "run", "close")
    check("run close: refused on a torn stream, and the run stays in progress",
          code == 2 and "council run events repair" in err and read(st) == before, err)
    raw = open(ev, "rb").read()
    code, out, err = council(aon, "run", "events", "repair")
    copies = [n for n in os.listdir(run) if n.startswith("events.tsv.bak")]
    code2, out2, _ = council(aon, "run", "events", "check")
    check("run events repair: keeps a byte copy, drops only the torn tail, records itself, and the stream checks valid",
          code == 0 and len(copies) == 1 and open(os.path.join(run, copies[0]), "rb").read() == raw
          and code2 == 0 and "run.events_repaired" in read(ev) and "run.opened" in read(ev), out + err + out2)
    code, out, err = council(aon, "state", "phase=prepare")
    check("state: after the repair, writes go through", code == 0 and "phase: prepare" in read(st), out + err)
    code, out, err = council(aon, "state", "phase=work", env={"EVENTS_LOST": "1", "CLOSING": "1"})
    check("state: the close's internal flags can't be inherited from the environment",
          code == 0 and "run.phase_changed\trun\twork" in read(ev), out + err)
    council(aon, "seat", "w1", "done", "tokens=20000")
    write_plan(run)
    to_deliver(aon)
    os.remove(ev)
    code, out, err = council(aon, "run", "events", "repair")
    check("run events repair: a missing stream is said not repairable, never rebuilt from guesses",
          code == 2 and "missing" in err and not os.path.exists(ev), err)
    code, out, err = council(aon, "run", "close")
    check("run close: with the stream lost, the run still closes, and says its events were not recorded",
          code == 0 and "status: complete" in read(st) and "not recorded" in err and not os.path.exists(ev), out + err)
    # A close whose status event fails at the moment of writing still writes the close line.
    late = new_repo(tmp, "late-event")
    write(os.path.join(late, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(late, "run", "open", "council-review")
    lrun = out.strip().splitlines()[-1]
    council(late, "seat", "w1", "done", "tokens=20000")
    write_plan(lrun)
    to_deliver(late)
    lst = os.path.join(lrun, "session-state.md")
    write(lst, read(lst).replace("events-schema: 1", "events-schema: 9"))     # every event write now fails
    code, out, err = council(late, "run", "close")
    check("run close: a status event that fails as it is written leaves the run closed, and a warning",
          code == 0 and "status: complete" in read(lst) and "closed " in out
          and "could not be recorded" in err, out + err)

@part("lifecycle")
def runs_closed_run_stays_closed(tmp):
    # A closed run keeps its record (helper-runs-8: a complete run could be re-closed as
    # abandoned and its seats changed) — but the writes its own close and the audit ask for still work, and
    # a late agent report goes through council correct, which keeps the original beside it.
    cl = new_repo(tmp, "closed-stays")
    write(os.path.join(cl, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(cl, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    write_plan(run, selected=("chair", "w1", "w2", "w3"))
    council(cl, "seat", "w1", "done", "agent=a1", "tokens=20000")
    council(cl, "seat", "w2", "running", "agent=a2")
    council(cl, "seat", "w3", "queued")
    to_deliver(cl)
    council(cl, "run", "close")
    closed_at, seats_before = re.search(r"^closed: (.+)$", read(st), re.MULTILINE).group(1), read(os.path.join(run, "seats.tsv"))
    code, out, err = council(cl, "run", "close", "--status", "abandoned", "--run", name)
    check("run close: a complete run can't be closed again as abandoned", code == 2 and "status: complete" in read(st), err)
    code, out, err = council(cl, "run", "close", "--run", name)
    check("run close: closing a complete run again as complete says when it closed and changes nothing",
          code == 0 and "already closed" in out and closed_at in out and f"closed: {closed_at}" in read(st), out + err)
    code, out, err = council(cl, "seat", "w1", "failed", "--run", name)
    check("seat: a closed run takes no seat change, and the refusal names council correct",
          code == 2 and "council correct" in err and read(os.path.join(run, "seats.tsv")) == seats_before, err)
    code, out, err = council(cl, "seat", "w2", "done", "agent=a2", "tokens=25000", "--run", name)
    check("seat: a late agent report on a closed run is refused, naming council correct", code == 2 and "council correct" in err, err)
    seats_now = read(os.path.join(run, "seats.tsv"))
    refused = [args for args in (("seat", "w2", "skipped"), ("seat", "verify-plan", "done", "agents=0"), ("seat", "ghost", "done", "agents=0"))
               if council(cl, *args, "--run", name)[0] != 2]
    check("seat: after close, skipped for a seat with an agent on record, and agents=0 for any seat but the plan's Chair, are refused",
          not refused and read(os.path.join(run, "seats.tsv")) == seats_now, str(refused))
    code, out, err = council(cl, "seat", "w3", "skipped", "--run", name)
    check("seat: a seat only queued at close, no agent started, can still be marked skipped", code == 0, out + err)
    code, out, err = council(cl, "seat", "w2", "failed", "note=interrupted", "--run", name)
    check("seat: a seat the close left running can still be marked failed, as the close's own warning asks",
          code == 0 and "w2\tfailed" in read(os.path.join(run, "seats.tsv")), out + err)
    code, out, err = council(cl, "seat", "chair", "done", "agents=0", "--run", name)
    check("seat chair done agents=0: the Chair's own record the audit asks for still goes in after close",
          code == 0 and "\nchair\tdone\t" in read(os.path.join(run, "seats.tsv")), out + err)
    refused = [args for args in (("gate", "late", "--run", name, "--", "true"), ("cap", "allow", "1", "--run", name, "--user-said", "go"),
                                 ("state", "next=more", "--run", name))
               if council(cl, *args)[0] != 2]
    check("gate, cap allow and state changes are refused on a closed run", not refused, str(refused))
    code, out, err = council(cl, "state", "deliverable=.council/reviews/x.md", "--run", name)
    check("state deliverable=: still allowed after close, as the close's own hint asks", code == 0, out + err)
    code, out, err = council(cl, "state", "decision=keep the review as it is", "--run", name)
    check("state decision=: a ruling the user gives after the close is still recorded, in their words",
          code == 0 and '"keep the review as it is"' in read(st).split("## Decisions so far", 1)[-1], out + err)
    code, out, err = council(cl, "correct", "w1", "tokens=30000", "agents=1", "evidence=the notification said 30000", "--run", name)
    check("correct: a late figure on a complete run is taken, the original and its evidence kept",
          code == 0 and "corrected w1 tokens: 20000 → 30000" in out, out + err)
    early = new_repo(tmp, "closed-early")
    write(os.path.join(early, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(early, "run", "open", "council-review")
    erun = out.strip().splitlines()[-1]
    ename = os.path.basename(erun)
    write_plan(erun, selected=("chair", "w1"))
    council(early, "seat", "w1", "done", "agent=a1", "tokens=20000")
    code, out, err = council(early, "run", "close")
    check("run close: a run that never reached Deliver is no longer closed as complete", code == 2 and "never reached Deliver" in err, err)
    to_deliver(early)
    council(early, "run", "close")                            # an older helper closed such a run complete from Prepare:
    est = os.path.join(erun, "session-state.md")              # its phase is all that differs
    write(est, read(est).replace("phase: deliver\n", "phase: prepare\n"))
    code, out, err = council(early, "run", "close", "--status", "abandoned", "--run", ename)
    check("run close: a run closed complete before Deliver can be closed again as abandoned, as its close says",
          code == 0 and "status: abandoned" in read(os.path.join(erun, "session-state.md"))
          and [e[5] for e in events(erun) if e[3] == "run.closed"][-1:] == ["abandoned"], out + err)
    hand = new_repo(tmp, "closed-by-hand")
    write(os.path.join(hand, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(hand, "run", "open", "council-review")
    hrun = out.strip().splitlines()[-1]
    hname = os.path.basename(hrun)
    write_plan(hrun, selected=("chair", "w1"))
    council(hand, "seat", "w1", "done", "agent=a1", "tokens=20000")
    code, out, err = council(hand, "state", "closed=2020-01-01 00:00")
    check("state closed=: the close's own stamp is refused from anywhere but the close",
          code == 2 and "closed:" not in read(os.path.join(hrun, "session-state.md")), out + err)
    to_deliver(hand)
    hst = os.path.join(hrun, "session-state.md")
    code, out, err = council(hand, "state", "status=complete")
    check("state status=complete: refused from anywhere but the close, even at Deliver — it would skip the close's checks and audit",
          code == 2 and "council run close" in err and "status: in-progress" in read(hst), out + err)
    write(hst, read(hst).replace("status: in-progress\n", "status: complete\n", 1))   # as an older helper or a hand edit left it
    code, out, err = council(hand, "run", "close", "--run", hname)
    check("run close: a run set complete by hand, never closed, still gets its real close — its time and close event",
          code == 0 and re.search(r"^closed: \S", read(os.path.join(hrun, "session-state.md")), re.MULTILINE) is not None
          and any(e[3] == "run.closed" for e in events(hrun)), out + err)

@part("lifecycle")
def runs_lost_hints(tmp):
    # Two hints the method lost when it shrank to pointers (run 2's follow-up): how a recorded wait is cleared,
    # and what to do when the status card fails to render. The helper says them where they apply.
    lh = new_repo(tmp, "lost-hints")
    write(os.path.join(lh, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(lh, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    write_plan(run, selected=("chair", "w1"))
    code, out, err = council(lh, "seat", "w1", "running", "agent=a1")
    check("seat (first dispatch): the reminder to show the card hands `council status --widget` to a show_widget tool, "
          "which may be a deferred tool, and says to give the text if the card fails to render",
          code == 0 and "fails to render" in err and "council status --widget" in err and "show_widget" in err
          and "deferred tool" in err, err)
    code, out, err = council(lh, "state", "waiting=which of the two plans?")
    check("state waiting=: the alert reminder says how the wait is cleared — a stage change, or council state waiting=",
          code == 0 and "council state waiting=" in err and "clears" in err, err)
    council(lh, "state", "waiting=")
    council(lh, "seat", "w1", "done", "agent=a1", "tokens=20000")
    to_deliver(lh)
    code, out, err = council(lh, "run", "close")
    check("run close: the closing card's reminder says the same about a card that fails to render",
          code == 0 and "fails to render" in err and "closing card" in err and "show_widget" in err, err)
    off = new_repo(tmp, "lost-hints-off")
    write(os.path.join(off, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- notifications: off\n")
    council(off, "run", "open", "council-review")
    code, out, err = council(off, "state", "waiting=which of the two plans?")
    check("state waiting=: with alerts off, the reminder still says how the wait is cleared, and asks for no alert",
          code == 0 and "council state waiting=" in err and "clears" in err and "PushNotification" not in err, err)

@part("lifecycle")
def runs_closed_seat_guard_fields(tmp):
    # The closed-run seat guard joined its fields with ":", which an agent id may hold (run 2's verify-3c:
    # `seat verify-1 failed agent=:running` passed for "a seat left running, no agent" on a done verifier,
    # turned it failed, doubled its agent count and made the verifier's cost unknown).
    sg = new_repo(tmp, "seat-guard-fields")
    write(os.path.join(sg, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(sg, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name = os.path.basename(run)
    write_plan(run, selected=("chair", "verify-1"))
    write(os.path.join(run, "verify-1.md"), "# Verification — x\n\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | x | CONFIRMED | a.py:1 |\n")
    council(sg, "seat", "verify-1", "done", "agent=a1", "tokens=94152")
    to_deliver(sg)
    council(sg, "run", "close")
    seats = read(os.path.join(run, "seats.tsv"))
    refused = []
    for spoof in ("agent=:running", "agent=:queued", "agent=::"):
        code, out, err = council(sg, "seat", "verify-1", "failed", spoof, "--run", name)
        if code != 2:
            refused.append("%s: exit %d · %s%s" % (spoof, code, out, err))
    check("seat: on a closed run, an agent id holding ':' can't pass for 'a seat left working, no agent' — refused, "
          "the record unchanged",
          not refused and read(os.path.join(run, "seats.tsv")) == seats, "\n".join(refused))

@part("lifecycle")
def runs_close_stamp_from_header(tmp):
    # The close stamp is a header key (run 2's latent finding: the reader took the first "closed:" line anywhere
    # in session-state.md, so a line in the notes below the header made a run set complete by hand read as
    # closed, and its real close never happened).
    nb = new_repo(tmp, "closed-in-body")
    write(os.path.join(nb, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(nb, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    write_plan(run, selected=("chair", "w1"))
    council(nb, "seat", "w1", "done", "agent=a1", "tokens=20000")
    append(st, "## Notes\nclosed: when the owner says so\n")
    to_deliver(nb)
    write(st, read(st).replace("status: in-progress\n", "status: complete\n", 1))   # as an older helper or a hand edit left it
    code, out, err = council(nb, "run", "close", "--run", name)
    header = read(st).split("\n## ", 1)[0]
    check("run close: a 'closed:' line in the notes is not the close stamp — the run still gets its real close",
          code == 0 and "already closed" not in out and re.search(r"^closed: \d", header, re.MULTILINE) is not None
          and any(e[3] == "run.closed" for e in events(run)),
          out + err)
    _, out, _ = council(nb, "run", "open", "council-review")
    run2 = out.strip().splitlines()[-1]
    write_plan(run2, selected=("chair", "w1"))
    append(os.path.join(run2, "session-state.md"), "## Notes\nclosed: never\nstatus: complete\n")
    code, out, err = council(nb, "seat", "w1", "running", "agent=a2")
    check("seat: an open run whose notes hold 'closed:' and 'status: complete' still takes seat changes",
          code == 0, out + err)

@part("lifecycle")
def runs_closed_index_refused(tmp):
    # A closed run's change index is on its record (run 2's latent finding: council index rewrote index.md, then
    # the state's refusal came last, so the refused call had already changed the record).
    ci = new_repo(tmp, "closed-index")
    write(os.path.join(ci, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(ci, "app.py"), "x = 1\n")
    git(ci, "add", "app.py")
    git(ci, "commit", "-q", "-m", "first")
    _, out, _ = council(ci, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    write_plan(run, selected=("chair", "w1"))
    write(os.path.join(ci, "app.py"), "x = 2\n")
    council(ci, "index", "--base", "HEAD")
    index_before = read(os.path.join(run, "index.md"))
    council(ci, "seat", "w1", "done", "agent=a1", "tokens=20000")
    to_deliver(ci)
    council(ci, "run", "close")
    state_closed = read(st)
    write(os.path.join(ci, "other.py"), "y = 1\n")
    code, out, err = council(ci, "index", "--run", name)
    check("index: a closed run is refused before anything is written — index.md and the state stay as they were",
          code == 2 and "is closed" in err and read(os.path.join(run, "index.md")) == index_before
          and read(st) == state_closed and "other.py" not in read(os.path.join(run, "index.md")),
          "exit %d · %s%s" % (code, out, err))
    check("index: the refused call leaves no scratch files in the run folder",
          not [f for f in os.listdir(run) if f.startswith(".index-")], str(os.listdir(run)))

@part("lifecycle")
def runs_decision_quotes(tmp):
    # The user's words keep their quote marks and backslashes, and the record still reads back exactly (run 2's
    # follow-up: a decision holding "…" wrote - <time>: "say "go" now", which no reader can take apart).
    dq = new_repo(tmp, "decision-quotes")
    write(os.path.join(dq, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(dq, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    st = os.path.join(run, "session-state.md")
    words = 'Say "go" now \\ and keep C:\\temp'
    code, out, err = council(dq, "state", "decision=" + words)
    body = read(st).split("## Decisions so far", 1)[-1]
    m = re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: "(.*)"$', body, re.MULTILINE)
    try:
        back = json.loads('"%s"' % m.group(1)) if m else None
    except ValueError:
        back = None
    check("state decision=: quote marks and backslashes are escaped, so the line reads back as the exact words",
          code == 0 and back == words, body)
    append(st, '- 2026-10-01 10:00: "keep "this" as it was"\n- 2026-10-01 10:01: "save to C:\\temp\\new"\n')
    code, out, err = council(dq, "status", "--json")
    try:
        said = json.loads(out).get("decisions", [])
    except ValueError:
        said = []
    check("status: the card shows the words as said — unescaped — and an older line as it was written",
          any(d.endswith('"%s"' % words) for d in said) and any(d.endswith('"keep "this" as it was"') for d in said),
          str(said) + err)
    check("status: an older line whose backslashes only look like escapes (C:\\temp\\new) is shown as it was written",
          any(d.endswith('"save to C:\\temp\\new"') for d in said), str(said) + err)

@part("lifecycle")
def runs_seat_files(tmp):
    # A seat is done only with its file (sessions-seats-1: a verifier out of turns was recorded done with
    # nothing written), and every verify file in the run folder is checked, a Workflow's too (sessions-seats-4).
    sf = new_repo(tmp, "seat-files")
    write(os.path.join(sf, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(sf, "run", "open", "council-implement")
    run = out.strip().splitlines()[-1]
    write_plan(run, selected=("chair", "w1", "verify-1"))
    write(os.path.join(run, "brief.md"), "# Brief\n## Seats\n### w1 — tests (Beck)\n- ref: none\n- out: seats/w1.md\n- cap: 8\n")
    code, out, err = council(sf, "seat", "w1", "done", "agent=a1", "tokens=20000")
    check("seat done: a briefed seat with no file is refused, naming the resume and failed",
          code == 2 and "SendMessage" in err and "failed" in err and "w1\tdone" not in read(os.path.join(run, "seats.tsv")), err)
    code, out, err = council(sf, "seat", "verify-1", "done", "agent=v1", "tokens=20000")
    check("seat done: a verifier with no verify file is refused the same way", code == 2 and "SendMessage" in err, err)
    write(os.path.join(run, "seats", "w1.md"), "# Tests — tests (implement)\nref: none\n## Index\n(none) — nothing\n")
    code, out, err = council(sf, "seat", "w1", "done", "agent=a1", "tokens=20000")
    check("seat done: with its file written, the seat is done", code == 0, out + err)
    code, out, err = council(sf, "seat", "w1", "failed", "note=interrupted")
    check("seat failed: needs no file", code == 0, out + err)
    write(os.path.join(run, "verify-9-a.md"), "Some notes a Workflow agent wrote, with no heading and no table.\n")
    write(os.path.join(run, "verify-10.md"), "# Verification — x\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n| 1 | a | OK | a.py:1 |\n")
    code, out, err = council(sf, "seat", "verify-1", "done", "agent=v1", "tokens=20000")
    check("seat done: verify-10.md is not verify-1's file", code == 2 and "SendMessage" in err, err)
    ok = new_repo(tmp, "seat-files-only-verify")
    write(os.path.join(ok, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(ok, "run", "open", "council-review")
    orun = out.strip().splitlines()[-1]
    write_plan(orun, selected=("chair", "w1"))
    write(os.path.join(orun, "brief.md"), "# Brief\n## Seats\n### w1 — tests (Beck)\n- ref: none\n- out: seats/w1.md\n- cap: 8\n")
    write(os.path.join(orun, "seats", "w1.md"), "# Tests — tests (review)\nref: none\n## Index\n(none) — nothing\n")
    council(ok, "seat", "w1", "done", "agent=a1", "tokens=20000")
    write(os.path.join(orun, "verify-2-a.md"), "Notes with no heading and no table.\n")
    write(os.path.join(orun, "verify-self.md"), "# Self-check — x\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n| 1 | a | CONFIRMED | a.py:1 |\n")
    to_deliver(ok)
    code, out, err = council(ok, "run", "close")
    check("run close: names the out-of-shape verify file and how to mend it, never a Solo run's verify-self.md",
          code == 0 and "verify-2-a.md is out of shape" in err and "verify-self.md" not in err and "council collect" not in line_of(err, "verify-2-a.md"),
          err)

@part("lifecycle")
def runs_tool_calls(tmp):
    # Tool-call budgets are measured, not only planned (sessions-seats-6: in run 2 a seat used 57 tool calls
    # against 40 and nothing noticed). A resumed agent's later figure is its running total, counted once.
    tc = new_repo(tmp, "tool-calls")
    write(os.path.join(tc, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(tc, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    write_plan(run, selected=("chair", "w1"))                     # tool-calls 15 for each selected seat
    write(os.path.join(run, "brief.md"), "# Brief\n## Seats\n### w1 — w (W)\n- ref: none\n- out: seats/w1.md\n- cap: 8\n")
    write(os.path.join(run, "seats", "w1.md"), "# W — w (review)\nref: none\n## Index\n(none) — nothing\n")
    code, out, err = council(tc, "seat", "w1", "done", "agent=a1", "tokens=20000", "tools=57")
    check("seat done tools=: a seat over its plan's tool-call budget is said on the progress line, with both numbers",
          code == 0 and "57 tool calls" in line_of(out, "seats:") and "budget of 15" in line_of(out, "seats:"), out + err)
    council(tc, "seat", "w2", "done", "tokens=20000", "tools=9")
    code, out, err = council(tc, "seat", "w2", "done", "tokens=20000", "tools=9")      # the same report again, no agent id
    check("seat tools=: a report not counted again (no agent id, same figures) adds no tool calls either",
          "already has this usage report" in err and len(read(os.path.join(run, "tools.tsv")).splitlines()) == 3, err)
    check("seat done: the duplicate line names the way through — a re-dispatch reports under its new agent id",
          "council seat w2 done agent=" in err, err)
    code, out, err = council(tc, "seat", "w2", "done", "agent=a9", "tokens=5000", "tools=4")
    check("seat done: a third report of one slug with a new agent id is counted, not dropped",
          code == 0 and "not counted again" not in err, out + err)
    code, out, err = council(tc, "seat", "w1", "done", "agent=a1", "tokens=30000", "tools=70")
    check("seat done tools=: a resumed agent's later figure is its running total, counted once (70, not 127)",
          code == 0 and "70 tool calls" in out + err and "127" not in out + err, out + err)
    bad = [args for args in (("seat", "w1", "done", "tokens=20000", "tools=lots"), ("seat", "w1", "running", "agent=a2", "tools=5"))
           if council(tc, *args)[0] != 2]
    check("seat tools=: a count that isn't digits, or tools= on a start, is refused", not bad, str(bad))
    # Four seats reporting at once (CODE-RECORDS-8): tools.tsv is appended under the seat lock, so no row is lost.
    before = len(read(os.path.join(run, "tools.tsv")).splitlines())
    finished = council_together(tc, *(("seat", "p%d" % n, "done", "agent=b%d" % n, "tokens=20000", "tools=3")
                                      for n in range(4)))
    rows = read(os.path.join(run, "tools.tsv")).splitlines()
    check("seat tools=: four seats reporting at once each keep their row", [c for c, _ in finished] == [0] * 4
          and len(rows) == before + 4 and all(len(r.split("\t")) == 4 for r in rows), workers_detail(finished), full=True)
    # seats.tsv saved once with a BOM (PowerShell 5.1) keeps one header (CODE-RECORDS-5).
    seats_file = os.path.join(run, "seats.tsv")
    with open(seats_file, "rb") as f:
        data = f.read()
    with open(seats_file, "wb") as f:
        f.write(b"\xef\xbb\xbf" + data)
    code, out, err = council(tc, "seat", "p0", "done")
    check("seat: a BOM on seats.tsv's header leaves one header, not a seat called slug",
          code == 0 and read(seats_file).count("slug\tstate") == 1 and "\nslug\t" not in read(seats_file), read(seats_file))

@part("lifecycle")
def runs_push_freeze(tmp):
    # The push freeze (issue 49): `- pushes: on | off | off until <date>`. council pushes shows how it reads
    # today and says where an unreadable value came from; council pushes check is the bash gate's decision;
    # a build's closing card says its push and PR are held, with the date.
    def config(name, line):
        repo = new_repo(tmp, name)
        write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n" + line)
        return repo

    frozen = config("push-freeze", "- pushes: off until 2999-12-31  <!-- the team's release freeze -->\n")
    for repo, want in ((new_repo(tmp, "push-freeze-none"), "pushes: on (default)"),
                       (config("push-freeze-on", "- pushes: on\n"), "pushes: on (config)"),
                       (config("push-freeze-off", "- pushes: Off\n"), "pushes: off (config) — push and PR held by the freeze"),
                       (frozen, "pushes: off until 2999-12-31 (config) — push and PR held by the freeze until 2999-12-31"),
                       (config("push-freeze-ended", "- pushes: off until 2000-01-01\n"),
                        "pushes: on (config: the freeze ended 2000-01-01)"),
                       (config("push-freeze-unread", "- pushes: off until Friday\n"),
                        "pushes: off until friday (read as off; 'off until Friday' is not a setting — on, off or off "
                        "until <YYYY-MM-DD>) — push and PR held by the freeze — council.config.md line 4 isn't on, off "
                        "or off until <YYYY-MM-DD>, so it counts as off")):
        code, out, err = council(repo, "pushes")
        check(f"pushes: shows {want!r}", code == 0 and out == want + "\n" and not err, out + err)
    # A freeze written a little differently is a freeze (CODE-RECORDS-1): a note after it, capitals, an aside the
    # reader can't take (that one fails safe, and the refusal names the line).
    for name, line in (("note", "- pushes: off  # release freeze"), ("paren", "- pushes: off (release)"),
                       ("caps", "- Pushes: OFF"), ("aside", "- pushes: off — release week")):
        code, out, err = council(config("push-freeze-" + name, line + "\n"), "pushes", "check", "git push")
        check(f"pushes check: {line!r} holds the push, exit 2", code == 2 and out.startswith(
            "Small Council: Push and PR held by the freeze") and (name != "aside" or "council.config.md line 4" in out),
              out + err)
    code, out, err = council(frozen, "pushes", "check", "git push")
    check("pushes check: while the freeze holds, exit 2 and the refusal on stdout, naming the freeze, its date and "
          "the escape", code == 2 and out.startswith("Small Council: Push and PR held by the freeze until 2999-12-31")
          and "COUNCIL_ALLOW_PUSH=1 git push" in out and not err, out + err)
    code, out, err = council(frozen, "pushes", "check", "gh", "pr", "create", env={"COUNCIL_ALLOW_PUSH": "1"})
    check("pushes check: COUNCIL_ALLOW_PUSH=1 lets it through, silently", code == 0 and not out and not err, out + err)
    code, out, err = council(config("push-freeze-check-on", "- pushes: on\n"), "pushes", "check", "gh pr create")
    check("pushes check: with pushes on, silent, exit 0", code == 0 and not out and not err, out + err)
    for args, want in ((("pushes", "check", "rm", "notes.md"), "pushes check takes the command the bash gate found"),
                       (("pushes", "lift"), "usage: council pushes")):
        code, out, err = council(frozen, *args)
        check(f"pushes: {' '.join(args)!r} is refused with what it takes", code == 2 and want in err and not out, out + err)

    # The closing card: a build's push and PR held, with the date; a review's card never says so.
    _, out, _ = council(frozen, "run", "open", "council-implement")
    build = os.path.basename(out.strip().splitlines()[-1])
    write_plan(out.strip().splitlines()[-1], selected=("chair",))
    council(frozen, "run", "close", "--status", "paused")
    held = "Push and PR held by the freeze until 2999-12-31 (`- pushes:` in the config)."
    code, out, err = council(frozen, "status", "--run", build)
    check("status: a build's closing card says its push and PR are held by the freeze, with the date",
          code == 0 and "- " + held in out, out + err)
    code, out, err = council(frozen, "status", "--widget", "--run", build)
    check("status --widget: the closing card shows the same line", code == 0 and "<li>" + held + "</li>" in out,
          out[-600:] + err)
    _, out, _ = council(frozen, "run", "open", "council-review")
    review = os.path.basename(out.strip().splitlines()[-1])
    write_plan(out.strip().splitlines()[-1], selected=("chair",))
    council(frozen, "run", "close", "--status", "paused")
    code, out, err = council(frozen, "status", "--run", review)
    check("status: a review's closing card says nothing about the freeze", code == 0 and "held by the freeze" not in out, out + err)

@part("lifecycle")
def runs_config_written_loosely(tmp):
    # One reader for every `- key: value` line (CODE-RECORDS-3): a key in any capitals and a note after the value
    # read as written plainly; a value still unreadable is never a silent default — the command says on stderr which
    # line it read and what it used, and council doctor lists the line as an error with the values allowed.
    def config(name, text):
        repo = new_repo(tmp, name)
        write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n" + text)
        return repo

    capped = config("cfg-capped", "- Agent cap: 3  # tight this sprint\n")
    council(capped, "run", "open", "council-review")
    code, out, err = council(capped, "cap")
    check("cap: `- Agent cap: 3  # note` caps the run at 3", code == 0 and "of 3 agent runs used" in out and not err,
          out + err)
    unread = config("cfg-unread", "- agent cap: three\n- build tier: heavy\n- open items: later\n"
                                  "- context packs: on\n- agent caps: 4\n- agent cap: 5\n- sharing = team\n")
    _, _, opened = council(unread, "run", "open", "council-review")
    code, out, err = council(unread, "cap")
    check("run open: an agent cap it can't read is 10, and stderr names the line and what it used; cap shows the 10",
          code == 0 and "of 10 agent runs used" in out and "council.config.md line 4, `- agent cap: three`, isn't a "
          "whole number of agents, such as 10 — 10 is used" in opened, out + opened)
    code, out, err = council(unread, "doctor")
    check("doctor: each setting it can't read is an ERROR naming the line and the values allowed",
          code == 1 and "ERROR  council.config.md line 4, `- agent cap: three`: agent cap takes a whole number of "
          "agents, such as 10" in out and "line 5, `- build tier: heavy`: build tier takes light or full" in out
          and "line 6, `- open items: later`: open items takes ask or fix now" in out, out + err)
    check("doctor: a line no longer read, a key no setting has, a repeat and a line that isn't key: value are WARNs",
          "line 7, `- context packs:`, is no longer read: context packs were removed" in out
          and "line 8, `- agent caps:`, is not a setting the council reads" in out
          and "line 9 writes `- agent cap:` again; only the first line counts" in out
          and "line 10, `- sharing = team`, isn't a `- key: value` line" in out and not err, out + err)
    old = config("cfg-old", "- build tier: full\n")
    write(os.path.join(old, ".council", "map.md"), "# Codebase map\nmap-commit: 0123456\n")
    write(os.path.join(old, ".claude", "settings.local.json"),
          '{"permissions": {"allow": ["Edit(.council/**)", "Bash(council run:*)", "Bash(council state:*)"]}}')
    code, out, err = council(old, "doctor")
    check("doctor: `build tier: full` with no `checking:` line says how a 2.0 build is checked, and what settles it",
          "says `- build tier: full` and has no `- checking:` line" in out and "by a reader and a runner" in out
          and "add `- checking: one per batch`" in out and "a build sends one verifier" not in out,
          out + err)
    check("doctor: a map with no One way per job table says what it is for and that a council-init refresh adds it",
          "map.md has no `## One way per job` table" in out and "a council-init refresh adds it" in out, out + err)
    check("doctor: permission rules from an older setup are named, as lines to paste, patch and tree among them",
          '"Bash(council patch:*)"' in line_of(out, "Fix: add to permissions.allow")
          and '"Bash(council tree:*)"' in out and '"Bash(council run:*)"' not in line_of(out, "Fix: add to"), out)

    def edit_rule(path):       # as Claude Code matches an absolute path: //, a Windows drive as /c/
        path = path.replace("\\", "/")
        return "Edit(/%s/**)" % ("/" + path[0].lower() + path[2:] if re.match(r"[A-Za-z]:/", path) else path)
    home_dir = os.path.realpath(os.path.join(old, ".council")).replace("\\", "/")
    copies_dir = os.path.join(GIT_ENV["TMP"], "council-copies").replace("\\", "/")
    check("doctor: the rules for the council home and the builders' copies folder by absolute path are named when "
          "missing, and both folders as working folders (additionalDirectories)",
          edit_rule(home_dir) in line_of(out, "Fix: add to permissions.allow")
          and edit_rule(copies_dir) in line_of(out, "Fix: add to permissions.allow")
          and '"%s"' % copies_dir in line_of(out, "Fix: add to permissions.additionalDirectories")
          and '"%s"' % home_dir in line_of(out, "Fix: add to permissions.additionalDirectories"), out)
    code, out, err = council(config("cfg-new", "- build tier: full\n- checking: one per batch\n"), "doctor")
    check("doctor: a current config and no permission rules at all say none of it",
          "checking:" not in out and "permission rules" not in out and "ERROR  council.config.md" not in out, out)
    code, out, err = council(old, "doctor", "permissions")
    rules = json.loads(out)["permissions"]["allow"] if code == 0 else []
    check("doctor permissions: prints the whole list council-init offers, as JSON to paste",
          "Bash(council patch:*)" in rules and "Bash(council context:*)" in rules and "Edit(.council/**)" in rules
          and "Bash(council book:*)" in rules and "Bash(council restore:*)" in rules
          and not any("council gate:" in rule or "council cap" in rule for rule in rules), out + err)
    check("doctor permissions: the block also allows the council home and the copies folder by absolute path, and "
          "names both as working folders",
          edit_rule(home_dir) in rules and edit_rule(copies_dir) in rules and code == 0
          and json.loads(out)["permissions"]["additionalDirectories"] == [home_dir, copies_dir], out + err)
    write(os.path.join(old, ".claude", "settings.local.json"), out)
    code, out, err = council(old, "doctor")
    check("doctor: with the whole block pasted, no permission rule and no working folder is named",
          "permission rules" not in out and "additionalDirectories" not in out, out + err)


@part("lifecycle")
def state_size_at_the_go(tmp):
    # The audit's "size and cost before the first dispatch" failed on nearly every real run: the Chair told the owner
    # the cost in the chat and never ran council state size=…. The owner's go (council state decision=…) now records
    # the plan's size and cost when no size is on record, and says so in a line the audit reads.
    repo = new_repo(tmp, "size-at-go")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(repo, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    st = os.path.join(run, "session-state.md")

    def size():
        m = re.search(r"^size:[ \t]*(.*)$", read(st), re.MULTILINE)
        return m.group(1).strip() if m else ""

    plan = os.path.join(run, "run-plan.tsv")
    code, out, err = council(repo, "state", "decision=leave cancelled orders out")
    check("state decision: an early ruling (Convene, before the cost is quoted at Prepare) records no size — the "
          "owner has approved no cost yet", code == 0 and size() == "" and "size recorded" not in out, out + err)
    council(repo, "state", "phase=prepare")
    write(plan, re.sub(r"(?m)^(budget\trun\testimated-tokens\t)[^\t\n]*", r"\g<1><pending>", read(plan)))
    code, out, err = council(repo, "state", "decision=yes, go ahead")
    check("state decision: a plan whose cost is not set yet (<pending>) records no size — nothing is made up",
          code == 0 and size() == "" and "size recorded" not in out, out + err)
    write_plan(run, selected=("chair", "w1", "w2"), size="squad", estimated_tokens=260000)
    code, out, err = council(repo, "state", 'decision=yes, two agents is fine', "task=2")
    check("state decision: a task's own decision is no go-ahead for the run, so no size", code != 0 or size() == "",
          out + err)
    code, out, err = council(repo, "state", "decision=yes, go ahead at that cost")
    want = "squad — 3 seats, est. ~260k tokens (from the run plan)"
    check("state decision: the owner's go on a run with no size records the plan's size and cost, in the form the "
          "audit asks for, and says so on its own line",
          code == 0 and size() == want
          and "state: size recorded from the run plan at the owner's go: " + want in out, out + err)
    write_plan(run, selected=("chair", "w1"), size="full", estimated_tokens=500000)
    code, out, err = council(repo, "state", "decision=and one more thing")
    check("state decision: a size already on record is never overwritten by a later go",
          code == 0 and size() == want and "size recorded" not in out, out + err)
    council(repo, "state", "size=")
    code, out, err = council(repo, "state", "decision=go", "size=solo — just me")
    check("state decision: a size= given beside the go is the one recorded", code == 0 and size() == "solo — just me"
          and "size recorded" not in out, out + err)
    council(repo, "run", "close", "--status", "abandoned")
    _, out, _ = council(repo, "run", "open", "council-plan")     # /council: its quote and go come before Prepare
    run = out.strip().splitlines()[-1]
    st = os.path.join(run, "session-state.md")
    write_plan(run, selected=("chair", "designer"), size="squad", estimated_tokens=300000)
    code, out, err = council(repo, "state", "decision=yes, by date")
    check("state decision: /council's step-1 answer, in Convene, records no size", code == 0 and size() == "", out + err)
    code, out, err = council(repo, "state", "phase=prepare", "decision=yes, build it at that cost")
    check("state decision: /council's go, recorded with the step into Prepare, records the plan's size and cost",
          code == 0 and size().startswith("squad — ") and "size recorded from the run plan" in out, out + err)
    code, out, err = council(repo, "state", "phase=prepare")
    check("state phase=prepare: council-plan's own step into Prepare, after /council's go took it, is no error",
          code == 0, out + err)


@part("lifecycle")
def runs_helper_carries_next_steps(tmp):
    # What the status board shows is the helper's to keep (method-vs-helper-9: the card read "size the run
    # and ask for the go-ahead" to the end, and no command recorded a decision; promised-6: no stage ever
    # ran outcomes or tune; promised-8: the card hint was printed only when a run was already open).
    nx = new_repo(tmp, "next-steps")
    write(os.path.join(nx, ".council", "council.config.md"), "# Council config\n")
    code, out, err = council(nx, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    check("run open: says how to show the user the run's status card", f"council status --run {name}" in err, err)
    write_plan(run, selected=("chair", "w1"))

    def nxt():
        m = re.search(r"^next:[ \t]*(.*)$", read(st), re.MULTILINE)
        return m.group(1).strip() if m else ""

    council(nx, "state", "phase=prepare")
    at_prepare = nxt()
    council(nx, "state", "phase=prepare", "next=ask the owner about the scope")
    mine = nxt()
    check("state phase=: every stage change records that stage's next step, naming its page's section — unless the "
          "call names its own", "council-review" in at_prepare and ".md" not in at_prepare
          and mine == "ask the owner about the scope", str((at_prepare, mine)))
    pn = new_repo(tmp, "next-steps-plan")
    write(os.path.join(pn, ".council", "council.config.md"), "# Council config\n")
    prun = council(pn, "run", "open", "council-postgame")[1].strip().splitlines()[-1]
    council(pn, "state", "phase=prepare")
    plan_next = re.search(r"^next:[ 	]*(.*)$", read(os.path.join(prun, "session-state.md")), re.MULTILINE).group(1)
    council(nx, "state", "phase=work")
    check("state phase=: a review's next after phase=work names council-review and no doctrine file; a post-game "
          "run's names its own page's section too since D71 (a plan's since D60: the design group)",
          "council-review" in nxt() and "doctrine" not in nxt() and ".md" not in nxt()
          and "(council-postgame, section 2)" in plan_next and "doctrine" not in plan_next, str((nxt(), plan_next)))
    code, out, err = council(nx, "state", "decision=Go ahead with the Squad, four seats")
    council(nx, "state", "decision=Use the key token=abc123notarealvalue for the test server")
    body = read(st).split("## Decisions so far", 1)[-1]
    check("state decision=: the user's words go under Decisions so far, with the time, never as a header key",
          code == 0 and re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: "Go ahead with the Squad, four seats"$', body, re.MULTILINE)
          is not None and "\ndecision:" not in read(st), read(st))
    check("state decision=: a secret-looking value in the words is redacted", "abc123notarealvalue" not in read(st), body)
    code, out, err = council(nx, "status")
    check("status: the card shows the decisions", code == 0 and "Decisions:" in out and "Go ahead with the Squad" in out, out + err)
    code, out, err = council(nx, "status", "--widget")
    check("status --widget: the card's widget shows them too", code == 0 and "Go ahead with the Squad" in out, err)
    refused = council(nx, "state", "decision=   ")[0]
    check("state decision=: blank words are refused", refused == 2, str(refused))
    to_deliver(nx)
    council(nx, "seat", "w1", "done", "agent=a1", "tokens=20000")
    code, out, err = council(nx, "run", "close")
    check("run close: with nothing in the record to report, no follow-up line", code == 0 and "from the record" not in err, err)
    # Five completed runs whose agents spent 150k each against an 80k estimate: before 2026-11-15 the close named
    # a tuning proposal from them ("from the record"). Tuning is cut: no such line, and an old project's
    # tuning.md and runs/.follow-said are left where they are, read by nothing.
    tn = new_repo(tmp, "close-followup")
    write(os.path.join(tn, ".council", "council.config.md"), "# Council config\n")
    for i in range(5):
        past = os.path.join(tn, ".council", "runs", "2026-09-{:02d}-100000-review".format(i + 1))
        write(os.path.join(past, "session-state.md"), "status: complete\nmode: council-review\nphase: deliver\n## Decisions so far\n")
        write(os.path.join(past, "run-plan.tsv"), "kind\tid\tfield\tvalue\treason\nrun\trun\tsize\tsquad\tr\n"
              "budget\trun\testimated-tokens\t260000\tr\n")
        write(os.path.join(past, "seats.tsv"), "slug\tstate\tagent\ttokens\tupdated\tnote\tagents\treported\n" + "".join(
            "{}\tdone\ta\t150000\t-\t-\t1\t1\n".format(slug) for slug in ("hunt", "beck", "verify-1")))
    old = {os.path.join(tn, ".council", "tuning.md"): "# Tuning log\n",
           os.path.join(tn, ".council", "runs", ".follow-said"): "an old follow-up line\n"}
    for path, text in old.items():
        write(path, text)

    _, out, _ = council(tn, "run", "open", "council-review")
    write_plan(out.strip().splitlines()[-1], selected=("chair", "w1"))
    to_deliver(tn)
    council(tn, "seat", "w1", "done", "agent=a1", "tokens=20000")
    code, out, err = council(tn, "run", "close")
    check("run close: a record that once gave a tuning proposal gives no follow-up line now; the closing card is "
          "still the last line", code == 0 and "from the record" not in err and "council tune" not in out + err
          and "closing card" in err.strip().splitlines()[-1], err)
    check("run close: an old tuning.md and runs/.follow-said are left as they were",
          all(read(path) == text for path, text in old.items()))
    dirs = [os.path.dirname(shutil.which(t)) for t in ("bash", "git") if shutil.which(t)]
    bare_path = os.pathsep.join(dict.fromkeys(dirs))
    if len(dirs) == 2 and not (shutil.which("python", path=bare_path) or shutil.which("python3", path=bare_path)):
        code, out, err = council(tn, "run", "close", env={"PATH": bare_path})
        check("run close: with no Python on PATH, it refuses with its label, exit 2", code == 2 and out == ""
              and "council run close needs Python 3.8 or newer, and none is on PATH" in err, err)
    else:
        print("note: python sits beside bash or git here, so the no-Python close is not checked on this system")

@part("lifecycle")
def runs_card_says_what_is_known(tmp):
    # The card says what the records support, from runs the helper made (run 2's setup card read "no checks
    # run yet" after ten probes and "usage not known yet against estimated 0k" with no agent at all; its plan
    # card counted eight skipped seats as "0 of 13" and named them by slug; the plan check said each error twice).
    su = new_repo(tmp, "card-setup")
    write(os.path.join(su, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(su, "run", "open", "council-init")
    srun = out.strip().splitlines()[-1]
    for probe in ("probe-tests", "probe-lint"):
        council(su, "gate", probe, "--", "true")
    council(su, "run", "close")
    code, out, err = council(su, "status", "--run", os.path.basename(srun))
    check("status: a setup run with probes and no agents reads 'dry runs only, no check yet' and 'no agent ran'",
          code == 0 and "dry runs only, no check yet" in out and "no agent ran" in out
          and "no checks run yet" not in out and "usage not known yet" not in out, out + err)
    sk = new_repo(tmp, "card-skipped")
    write(os.path.join(sk, ".council", "council.config.md"),
          "# Council config\n## Roster\n| Seat | Slug | Lens | Surface | Reference | Recast note |\n|---|---|---|---|---|---|\n"
          "| Troy Hunt | s1 | Security | `hooks/**` | references/security.md | kept |\n"
          "| **Kent Beck** | s2 | *Tests* | `tests/**` | - | kept |\n| Docs Seat | s3 |  | `docs/**` | - | kept |\n")
    _, out, _ = council(sk, "run", "open", "council-plan")
    krun = out.strip().splitlines()[-1]
    write_plan(krun, selected=("chair", "w1", "w2", "w3", "w4", "w5"), skipped=tuple("s%d" % i for i in range(1, 9)),
               verification="self")
    for i in range(1, 9):
        council(sk, "seat", "s%d" % i, "skipped", "note=no surface")
    code, out, err = council(sk, "status")
    check("status: eight skipped seats are not counted — five selected, none started, read '0 of 5'",
          code == 0 and "0 of 5 done" in out and "0 of 13" not in out, out + err)
    code, out, err = council(sk, "status", "--json")
    try:
        names = {s["slug"]: s["name"] for s in json.loads(out)["seats"]}
    except (ValueError, KeyError, TypeError):
        names = {}
    check("status: a seat no brief names is named by its slug made readable; an older config's roster names none "
          "(D76)", names.get("s1") == "S1" and names.get("s2") == "S2" and "Troy Hunt" not in out, str(names))
    rows = read(os.path.join(krun, "run-plan.tsv")).splitlines(True)
    write(os.path.join(krun, "run-plan.tsv"), "".join(r for r in rows if not r.startswith("seat\ts8\trole\t")))
    code, out, err = council(sk, "run", "plan", "check")
    check("run plan check: one missing role row is one error, said once", code == 1 and "plan: 1 error(s)" in out
          and out.count("seat s8 has no role row") == 1, out + err)
    write(os.path.join(krun, "run-plan.tsv"), "".join(rows) + "seat\tw!x\trole\t<pending>\tr\n")
    code, out, err = council(sk, "run", "plan", "check")
    check("run plan check: two different problems on one line are both said", code == 1 and "id must use letters" in out
          and "replace the placeholder value for seat/w!x/role" in out, out + err)
    solo = new_repo(tmp, "card-solo")
    write(os.path.join(solo, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(solo, "run", "open", "council-review")
    write_plan(out.strip().splitlines()[-1], selected=("chair",), skipped=("s1", "s2"), size="solo", verification="self")
    for slug in ("s1", "s2"):
        council(solo, "seat", slug, "skipped", "note=no surface")
    code, out, err = council(solo, "status")
    check("status: a run whose only recorded seats are skipped says so, not 'no seats recorded yet'",
          code == 0 and "2 skipped" in out and "no seats recorded yet" not in out, out + err)

@part("lifecycle")
def runs_cost_like_with_like(tmp):
    # Run 1's real record, the owner's complaint (tests-real-7): the plan's 120k was ~40k for the Chair and
    # ~80k for the one verifier, which spent 94,152 — over its share, though under the whole estimate. The
    # expected words come from those numbers, written here before the code.
    share, spent = 120000 - 40000, 94152
    over = ((spent - share) * 100 + share // 2) // share                    # 18
    want = "about {}% over the agents' 80k share".format(over)
    cr = new_repo(tmp, "cost-like-with-like")
    write(os.path.join(cr, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(cr, "run", "open", "council-review")
    run = out.strip().splitlines()[-1]
    name = os.path.basename(run)
    write_plan(run, selected=("chair", "verify-1"), estimated_tokens=120000)
    append(os.path.join(run, "run-plan.tsv"), "budget\trun\tchair-tokens\t40000\tthe Chair's own reading and judging\n")
    code, out, err = council(cr, "run", "plan", "check")
    check("run plan: the Chair's share of the estimate is a plan row of its own", code == 0, out + err)
    write(os.path.join(run, "verify-1.md"), "# Verification — run 1\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | the finding | CONFIRMED | notes.md:5 |\n")              # a seat is done only with its file (task 6)
    council(cr, "seat", "verify-1", "done", "agent=v1", "tokens=94152")
    check("seat: passing the agents' share, not the whole estimate, is the event",
          any(e[3] == "run.estimate_passed" and "estimate=80000" in e[6] for e in events(run)), str(events(run)[-3:]))
    to_deliver(cr)
    code, out, err = council(cr, "run", "close")
    check("close: run 1's record reads " + want + " — the verifier against the agents' share, not the whole 120k",
          code == 0 and want in out, out + err)
    code, out, err = council(cr, "status", "--run", name)
    check("status: the closing card says the same, and its note is about the agents' share",
          code == 0 and want in out and "over the agents' share of the estimate" in out and "over the run's estimate" not in out,
          out + err)
    write(os.path.join(run, "run-plan.tsv"), read(os.path.join(run, "run-plan.tsv")).replace("chair-tokens\t40000", "chair-tokens\t130000"))
    code, out, err = council(cr, "run", "plan", "check", "--run", name)
    check("run plan: a Chair share larger than the whole estimate is refused", code == 1 and "more than the whole estimate" in out, out + err)
    # A check that failed, then passed, read through the helper's own records (tests-real-6).
    gr = new_repo(tmp, "recovered-gate")
    write(os.path.join(gr, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(gr, "run", "open", "council-review")
    write_plan(out.strip().splitlines()[-1], selected=("chair", "w1"))
    council(gr, "gate", "lint", "--", "exit 1")
    council(gr, "gate", "lint", "--", "true")
    code, out, err = council(gr, "status")
    check("status: a check the helper ran red, then green, reads as recovered", "1 passing (1 recovered after failing)" in out, out + err)

@part("runs")
def runs_worktrees_close_and_find(tmp):
    global fresh   # later "runs" blocks carry on with these
    # A linked worktree
    wt = os.path.join(tmp, "wt")
    git(repo, "worktree", "add", "-q", "-b", "other", wt)
    code, out, _ = council(wt, "home")
    check("home: a linked worktree uses the main checkout's council", slash(out).lower().endswith("/repo/.council"), out)
    code, out, _ = council(wt, "run", "status")
    check("run status: runs from the main checkout show as elsewhere in a worktree", "elsewhere:" in out, out)
    # One test of "this run is on this tree": its code-root is this tree, blank or '-' (runs.here), everywhere.
    dash = new_repo(tmp, "code-root-dash")
    write(os.path.join(dash, ".council", "council.config.md"), "# Council config\n")
    _, dash_run, _ = council(dash, "run", "open", "council-review")
    dash_state = os.path.join(dash_run.strip(), "session-state.md")
    write(dash_state, re.sub(r"(?m)^code-root: .*$", "code-root: -", read(dash_state)))
    code, out, _ = council(dash, "run", "status")
    code2, out2, err2 = council(dash, "run", "open", "council-plan")
    check("run status: a run whose code-root is '-' is here, as every other reader takes it",
          code == 0 and " · here" in out and "elsewhere" not in out and code2 == 2 and "already in progress" in err2,
          out + out2 + err2)
    # A run's fields are its state's header: a status line under a heading never opens a run.
    write(dash_state, read(dash_state).replace("status: in-progress", "status: complete") + "## Notes\nstatus: paused\n")
    code, out, _ = council(dash, "run", "status")
    check("run status: a status line below the state's first heading does not make a run open",
          code == 0 and "no open council runs" in out, out)

    # A bare repository with worktrees: the council lives in the worktree that holds the config
    bsrc = new_repo(tmp, "bare-src")
    write(os.path.join(bsrc, "a.txt"), "x\n")
    git(bsrc, "add", "-A")
    git(bsrc, "commit", "-q", "-m", "init")
    bare = os.path.join(tmp, "proj.git")
    git(tmp, "clone", "-q", "--bare", bsrc, bare)
    main_wt = os.path.join(tmp, "main-wt")
    git(bare, "worktree", "add", "-q", main_wt, "main")
    write(os.path.join(main_wt, ".council", "council.config.md"), "# Council config — bare\n")
    git(bare, "worktree", "add", "-q", "-b", "f1", os.path.join(tmp, "aa-feature"), "main")
    code, out, _ = council(os.path.join(tmp, "aa-feature"), "home")
    code2, out2, _ = council(main_wt, "home")
    check("home: in a bare repository's worktrees, the one holding the config, whatever their names",
          slash(out).lower().endswith("/main-wt/.council") and slash(out2).lower().endswith("/main-wt/.council"), out + out2)

    # Map and doctor
    code, out, _ = council(repo, "map", "status")
    check("map status: no map yet, naming the template Prepare writes it from and council-init",
          code == 0 and "no map yet" in out and "references/templates/map.md" in out and "council-init" in out, out)
    prev = git(repo, "rev-parse", "HEAD~1")
    write(os.path.join(repo, ".council", "map.md"), f"# Codebase map\nmap-commit: {prev}\nupdated: 2026-09-15\n")
    code, out, _ = council(repo, "map", "status")
    check("map status: counts commits behind and changed areas", "1 commits behind" in out and "src/" in out, out)
    code, out, _ = council(os.path.join(repo, "src"), "map", "status")
    check("map status: from a subfolder, still lists every changed area",
          all(a in out for a in ("src/", "scripts/", "tests/", "README.md")), out)
    write(os.path.join(repo, ".council", "cards", "fowler.md"),
          "# Fowler — Structure card for eval\nsource: references/nope.md · written: 2026-09-15 @ abc1234\n## Principles, applied here\n1. x — here: y\n")
    code, out, _ = council(repo, "doctor")
    unused = line_of(out, "WARN  council.config.md still carries the expert seats")
    check("doctor: an older config's roster and cards are read and unused (D72): one WARN names the section and the "
          "card files, its fix a council-init refresh that deletes no card; no roster row or card is checked",
          "its ## Roster section (3 seat(s))" in unused and "1 seat card(s) under .council/cards/ are unused too: "
          "fowler.md" in unused and "run a council-init refresh" in out and "it deletes none" in out
          and "does-not-exist.md" not in out and "repeats a slug" not in out and "the card for" not in out
          and os.path.isfile(os.path.join(repo, ".council", "cards", "fowler.md")), out)
    check("doctor: flags a gate row whose columns shifted", "columns have shifted" in out, out)
    check("doctor: flags stale memory anchors", "3 memory anchor(s) point at code" in out, out)
    check("doctor: notices a config without a stack fingerprint", "has no stack-fingerprint" in out, out)
    check("doctor: every finding carries a fix", out.count("Fix:") == out.count("ERROR") + out.count("WARN "), out)
    gone_map = new_repo(tmp, "maphistory")
    write(os.path.join(gone_map, "a.txt"), "x\n")
    git(gone_map, "add", "-A")
    git(gone_map, "commit", "-q", "-m", "init")
    write(os.path.join(gone_map, ".council", "council.config.md"), "# Council config — map\n")
    write(os.path.join(gone_map, ".council", "map.md"), "# Map\nmap-commit: 0123456789abcdef0123456789abcdef01234567\n")
    code, out, _ = council(gone_map, "doctor")
    check("doctor: a map-commit that isn't in this repo's history is flagged", "isn't in this repo's history" in out, out)
    no_cards = new_repo(tmp, "nocards")
    old = ("# Council config\n\n## Roster\n"
           "| Seat | Slug | Lens | Surface | Reference | Recast note |\n|---|---|---|---|---|---|\n"
           "| Martin Fowler | fowler | Structure | `src/**` | references/refactoring.md | kept |\n"
           "| Godot loop | godot | Frame loop | `scenes/**` | .council/refs/godot.md | project-local |\n\n"
           "## Memory\n- conventions: .council/conventions.md\n- cards: .council/cards/\n- ledger: .council/ledger.tsv\n")
    write(os.path.join(no_cards, ".council", "council.config.md"), old)
    code, out, _ = council(no_cards, "doctor")
    unused = line_of(out, "WARN  council.config.md still carries the expert seats")
    check("doctor: an old roster with its - cards: and - ledger: lines and no cards folder: the WARN names the "
          "section, both lines and the project's own page, now a watch list, and no card file",
          "its ## Roster section (2 seat(s)), its `- cards:` line, its `- ledger:` line" in unused
          and "the project's own page(s) it points at are watch lists now: .council/refs/godot.md" in unused
          and "under .council/cards/" not in unused and "Martin Fowler" not in out, out)
    write(os.path.join(no_cards, ".council", "council.config.md"),
          "# Council config\n\n## Memory\n- conventions: .council/conventions.md\n")
    code, out, _ = council(no_cards, "doctor")
    check("doctor: once a refresh has removed them, nothing about the expert seats is said",
          "expert seats" not in out and ".council/cards/" not in out,
          "\n".join(line for line in out.splitlines() if "expert seats" in line or ".council/cards/" in line))
    code, out, _ = council(msec, "doctor")
    check("doctor: counts a proposal written as a heading, and flags entries under a section it can't place",
          "2 memory proposal(s) await" in out and "1 memory entr" in out and "never reach a brief" in out, out)
    write(ms_conv, "# m\n| Id | Rule |\n|---|---|\n| AP-1 | tables are not entries |\n")
    code, out, _ = council(ms, "doctor")
    check("doctor: flags a memory file whose entries can't be read", "no entry could be read" in out, out)
    write(rs_cfg, "# c\n## Memory\n- conventions: .council/conventions.md\n")
    code, out, _ = council(rs, "doctor")
    check("doctor: a configured memory path that doesn't exist points at the real file, never at creating an empty one",
          "doesn't exist — reading" in out and "council-init creates" not in out and "no memory file" not in out, out)
    write(os.path.join(rs, ".council", "conventions.md"), read(ref(os.path.join("templates", "conventions.md"))))
    code, out, _ = council(rs, "doctor")
    check("doctor: a second memory file with entries the council never reads is flagged", "holds 6 entries the council never reads" in out, out)
    code, out, _ = council(msc, "doctor")
    check("doctor: flags memory scope items that match nothing, and says the entry still reaches a brief through its others",
          "memory scope item(s) match no file, seat or mode" in out and "through its other scope items" in out
          and "drop the ones whose folder is gone" in out, out)
    nomem = new_repo(tmp, "nomem")
    write(os.path.join(nomem, ".council", "council.config.md"), "# c\n## Memory\n- conventions: docs/memory.md\n")
    code, out, _ = council(nomem, "doctor")
    check("doctor: a configured memory path with no file anywhere names that path", "the config names" in out and "docs/memory.md" in out, out)
    code, _, err = council(nomem, "memory")
    check("memory: ... and memory says the same", code == 2 and "docs/memory.md" in err and "doesn't exist" in err, err)

    # A blank .council/conventions.md beside a memory file full of entries: every command says so, so
    # a project's settled decisions can never sit unread in silence.
    two = new_repo(tmp, "twomem")
    write(os.path.join(two, ".council", "council.config.md"), "# c\n")
    write(os.path.join(two, ".council", "conventions.md"), read(ref(os.path.join("templates", "conventions.md"))))
    write(os.path.join(two, "conventions.md"), "# m\n## Accepted Patterns\n### AP-1: the real one\n### AP-2: and another\n")
    code, out, err = council(two, "memory")
    check("memory: a second memory file with entries the council never reads is called out",
          "a second memory file" in err and "2 entries" in err, out + err)
    code, out, err = council(two, "memory", "select", "x.py")
    check("memory select: ... and select says it too, where a brief would see it",
          "a second memory file" in err, out + err)
    code, out, _ = council(two, "doctor")
    check("doctor: ... and so does doctor", "a second memory file" in out, out)
    # The same file, named in the config the other way round, is not a second file
    write(os.path.join(two, ".council", "conventions.md"), "# m\n## Accepted Patterns\n### AP-1: the only one\n")
    os.remove(os.path.join(two, "conventions.md"))
    conf_path = slash(os.path.join(two, ".council", "conventions.md"))
    if re.match(r"^[A-Za-z]:", conf_path):
        conf_path = "/" + conf_path[0].lower() + conf_path[2:]
    write(os.path.join(two, ".council", "council.config.md"), f"# c\n## Memory\n- conventions: {conf_path}\n")
    code, out, _ = council(two, "doctor")
    check("doctor: the same file named as /c/… is not 'a second memory file'",
          "a second memory file" not in out and "AP-1" not in out, out)
    spaced = os.path.join(tmp, "My Notes Project")
    os.makedirs(spaced)
    git(spaced, "init", "-q")
    git(spaced, "symbolic-ref", "HEAD", "refs/heads/main")
    write(os.path.join(spaced, "conventions.md"), "# m\n## Accepted Patterns\n### AP-1: one\n")
    write(os.path.join(spaced, ".council", "council.config.md"),
          f"# c\n## Memory\n- conventions: \"{slash(spaced)}/conventions.md\"\n")
    code, out, err = council(spaced, "memory")
    check("memory: a configured absolute path with a blank in it is read whole, not cut at the blank",
          code == 0 and "AP-1 · one" in out and "doesn't exist" not in err, out + err)

    # Close, and the legacy pointer
    write(os.path.join(run, "verify-1.md"), "# Verification — eval\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | median | CONFIRMED | traced; the guard does not make it REFUTED |\n| 2 | old lines | REFUTED | guarded upstream |\n")
    write(os.path.join(repo, ".council", "active-run"), run2 + "\n")
    code, out, _ = council(repo, "run", "close", "--run", run2, "--status", "abandoned")
    check("run close: abandons a run", code == 0 and "abandoned" in out, out)
    check("run close: an old active-run pointer naming the run is read by nothing and left as it is",
          read(os.path.join(repo, ".council", "active-run")) == run2 + "\n")
    to_deliver(repo)
    code, out, _ = council(repo, "run", "close")
    st = read(os.path.join(run, "session-state.md"))
    check("run close: marks complete and stamps the actual cost — a re-dispatch is an agent run, a skipped seat is none, "
          "and a seat with no agent on record makes the figure a lower bound, never a zero",
          "status: complete" in st and "actual: at least ~86k tokens across at least 3 agent run(s) — 1 seat(s) with no agent on record" in st, st)
    final_events = events(run)
    code_ev, out_ev, err_ev = council(repo, "run", "events", "check", "--run", run)
    check("run events: seat updates and completion survive with a continuous sequence",
          code_ev == 0 and any(e[3] == "seat.updated" for e in final_events) and
          not any(e[3] == "collect.finished" for e in final_events) and
          any(e[3] == "verification.finished" for e in final_events) and
          final_events[-1][3:6] == ["run.closed", "run", "complete"] and
          [int(e[1]) for e in final_events] == list(range(1, len(final_events) + 1)),
          out_ev + err_ev + str(final_events[-3:]))
    check("run close: prints the actual cost", "at least ~86k tokens across at least 3 agent run(s)" in out, out)
    check("run close: writes no seat record — no ledger line in the close and no ledger.tsv (D76)",
          "ledger" not in out and not os.path.exists(os.path.join(repo, ".council", "ledger.tsv")), out)

    code, out, _ = council(repo, "run", "status")
    check("run status: nothing open after closing", "no open council runs" in out, out)
    code, out, _ = council(repo, "run", "status", "--all")
    check("run status --all: shows closed runs with their cost", "complete" in out and "~86k tokens" in out, out)
    closed_state = read(os.path.join(run, "session-state.md"))
    code, _, err = council(repo, "run", "close", "--run", run, "--status", "finished")
    check("run close: rejects an unknown status, and leaves the run as it was",
          code == 2 and "--status must be" in err and read(os.path.join(run, "session-state.md")) == closed_state, err)

    # --flag=value works for every flag, the same as --flag value
    flags = new_repo(tmp, "flags")
    write(os.path.join(flags, "a.py"), "a = 1\n")
    write(os.path.join(flags, ".council", "council.config.md"), "# Council config — flags\n")
    git(flags, "add", "-A")
    git(flags, "commit", "-q", "-m", "init")
    write(os.path.join(flags, "m.py"), "def f():\n    return 1\n")
    git(flags, "add", "-A")
    git(flags, "commit", "-q", "-m", "work")
    code, frun, _ = council(flags, "run", "open", "council-review")
    code, out, err = council(flags, "run", "close", "--status=paused")
    check("run close --status=paused: pauses the run, as --status paused does",
          code == 0 and "status: paused" in read(os.path.join(frun.strip(), "session-state.md")), out + err)
    code, frun, _ = council(flags, "run", "open", "council-postgame")
    code, out, err = council(flags, "index", "--base=HEAD~1")
    check("index --base=<ref>: diffs against that ref, as --base <ref> does", code == 0 and "index: 1 files" in out, out + err)
    council(flags, "run", "close", "--run=" + frun.strip(), "--status=abandoned")
    check("run close --run=<folder> --status=abandoned: both = forms are read",
          "status: abandoned" in read(os.path.join(frun.strip(), "session-state.md")))

    # An old open run behind many newer closed ones
    runs_dir = os.path.join(repo, ".council", "runs")
    write(os.path.join(runs_dir, "2020-01-01-000000-review", "session-state.md"),
          f"status: in-progress\nmode: council-review\nphase: work\nupdated: 2020-01-01 00:00\ncode-root: {top}\n")
    for i in range(25):
        write(os.path.join(runs_dir, f"2026-01-01-0000{i:02d}-plan", "session-state.md"), "status: complete\nmode: council-plan\n")
    code, out, _ = council(repo, "run", "status")
    check("run status: finds an old open run behind many newer closed ones", "2020-01-01-000000-review" in out, out)
    code, out, _ = council(repo, "run", "close", "--run", "2020-01-01-000000-review", "--status", "abandoned")
    check("run close: takes a bare folder name", code == 0 and "abandoned" in out, out)

    # Many open runs in other working trees never hide this tree's run
    crowd = new_repo(tmp, "crowd")
    write(os.path.join(crowd, ".council", "council.config.md"), "# Council config — crowd\n")
    ctop = slash(git(crowd, "rev-parse", "--show-toplevel"))
    cruns = os.path.join(crowd, ".council", "runs")
    write(os.path.join(cruns, "2026-01-01-000000-review", "session-state.md"),
          f"status: in-progress\nmode: council-review\nphase: work\nupdated: 2026-01-01 00:00\ncode-root: {ctop}\n")
    write(os.path.join(cruns, "2026-01-01-000000-review", "brief.md"), "# Brief\n")   # a run of today's (D77, D85)
    for i in range(55):
        write(os.path.join(cruns, f"2026-09-17-1{i:05d}-plan", "session-state.md"),
              f"status: in-progress\nmode: council-plan\nphase: work\nupdated: 2026-09-17 10:00\ncode-root: C:/p/.claude/worktrees/w{i}\n")
    code, out, err = council(crowd, "state")
    check("state: finds this tree's run behind 55 newer open runs from other working trees", code == 0 and "mode: council-review" in out, out + err)
    code, out, err = council(crowd, "run", "open", "council-review")
    check("run open: behind 55 other trees' runs, still refuses a second run on this tree", code == 2 and "already in progress" in err, out + err)
    code, out, _ = council(crowd, "run", "status")
    check("run status: lists this tree's run first, however many other trees' runs are open",
          out.startswith("2026-01-01-000000-review · council-review") and "more" in out.strip().splitlines()[-1], out)

    # A byte-order mark at the top of session-state.md (PowerShell's utf8)
    bom = new_repo(tmp, "bom")
    write(os.path.join(bom, ".council", "council.config.md"), "# Council config — bom\n")
    code, bomrun, _ = council(bom, "run", "open", "council-review")
    bomrun = bomrun.strip()
    write_plan(bomrun)
    bom_state = os.path.join(bomrun.strip(), "session-state.md")
    body = read(bom_state)
    with open(bom_state, "w", encoding="utf-8-sig", newline="\n") as f:
        f.write(body)
    code, out, _ = council(bom, "run", "status")
    check("run status: a byte-order mark at the top of session-state.md doesn't hide the run", os.path.basename(bomrun.strip()) in out, out)
    code, out, err = council(bom, "run", "open", "council-plan")
    check("run open: a byte-order mark doesn't let a second run open on this tree", code == 2 and "already in progress" in err, out + err)
    code, out, err = council(bom, "state", "phase=prepare", "status=paused")
    body = read(bom_state)
    check("state: updates a state file that starts with a byte-order mark, in place",
          code == 0 and "phase prepare · paused" in out and os.path.basename(bomrun.strip()) in out
          and not body.startswith("﻿") and body.count("status:") == 1 and "status: paused" in body,
          out + err + body)
    # A CR right before a newline is dropped as the file is read, on every OS: a CRLF state comes back all LF.
    with open(bom_state, "rb") as f:
        crlf = f.read().replace(b"\n", b"\r\n")
    with open(bom_state, "wb") as f:
        f.write(crlf)
    code, out, err = council(bom, "state", "focus=one rule for line ends", "--run", bomrun)
    with open(bom_state, "rb") as f:
        body = f.read()
    check("state: a CRLF state file is rewritten with LF line ends, on every OS",
          code == 0 and b"\r" not in body and b"focus: one rule for line ends\n" in body, out + err + repr(body))

    # --run as a Windows path (backslashes, a trailing one) names the same run as its folder name
    wp = new_repo(tmp, "winpath")
    write(os.path.join(wp, ".council", "council.config.md"), "# Council config — winpath\n")
    code, wrun, _ = council(wp, "run", "open", "council-init")
    wname = os.path.basename(wrun.strip())
    council(wp, "seat", "engine", "done", "agent=a1", "tokens=74304")
    code, out, err = council(wp, "run", "close", "--run", wrun.strip().replace("/", "\\") + "\\")
    council(wp, "run", "close", "--run", wname)
    check("run close --run with backslashes: the run closes, named by its folder",
          code == 0 and out.startswith(f"closed {wname} "), out + err)

    # A repo with no council yet; paused runs
    fresh = new_repo(tmp, "fresh")
    write(os.path.join(fresh, "app.txt"), "v1\n")
    git(fresh, "add", "-A")
    git(fresh, "commit", "-q", "-m", "init")
    code, _, err = council(fresh, "run", "open", "council-review")
    check("run open council-review: with no council home, the next step is the quick setup",
          code == 2 and "council init scaffold --quick" in err and "then open the run again" in err, err)
    code, _, err = council(fresh, "run", "open", "council-plan")
    check("run open: another mode than init or review needs a council home, from /council-init",
          code == 2 and "run /council-init first" in err and "--quick" not in err, err)
    code, init_run, err = council(fresh, "run", "open", "council-init")
    init_run = init_run.strip()
    check("run open council-init: creates the council home and its .gitignore (runs/ and asks/)",
          code == 0 and os.path.isdir(init_run)
          and {"runs/", "asks/"} <= set(read(os.path.join(fresh, ".council", ".gitignore")).split()), init_run + err)
    code, out, _ = council(fresh, "gate", "--all")
    check("gate --all: a project with no configured check says NOTHING WAS CHECKED and exits 4",
          code == 4 and "NOTHING WAS CHECKED" in out and "no automated check" in out, out)
    council(fresh, "state", "status=paused")
    code, plan_run, err = council(fresh, "run", "open", "council-plan", "--session=explicit")
    plan_run = plan_run.strip()
    check("run open: a paused run doesn't block a new one", code == 0 and "paused run is also open" in err, plan_run + err)
    check("run open --session: records the given id", "session: explicit" in read(os.path.join(plan_run, "session-state.md")))
    code, out, _ = council(fresh, "state")
    check("state: acts on the in-progress run, never the paused one", code == 0 and "mode: council-plan" in out, out)
    council(fresh, "run", "close", "--status", "abandoned")
    code, _, err = council(fresh, "state")
    check("state: with only a paused run left, asks for --run", code == 2 and "paused" in err and "--run" in err, err)

@part("runs")
def runs_map_touch(tmp):
    # council map touch: the user's line for each top-level area, under a dated ## Changes section at the end of
    # the map; map-commit moves to HEAD only once every area changed since it has a line. A complete close of a
    # run that changed tracked files names the areas the map has no line for yet: a warning, never a refusal.
    repo = new_repo(tmp, "maptouch")
    for name in ("src/a.py", "docs/x.md", "README.md"):
        write(os.path.join(repo, name), "a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    built, mapf = git(repo, "rev-parse", "HEAD"), os.path.join(repo, ".council", "map.md")
    code, out, err = council(repo, "map", "touch", "src/=x")
    check("map touch: with no map, refused, naming both ways to make one: the template, as Prepare says, or "
          "council-init (PROSE-15)",
          code == 2 and "council: no map yet — write .council/map.md from the plugin's references/templates/map.md, "
          "as Prepare says, or run council-init, which builds it; map touch adds to it" in err
          and not os.path.exists(mapf), out + err)
    table = ("## One way per job\n| Job | Owner | The one way | Anchor path |\n|---|---|---|---|\n"
             "| Parse | src/ | the reader | src/a.py |\n")
    write(mapf, "# Codebase map — x\nupdated: 2026-09-15\n\n" + table)
    code, out, err = council(repo, "map", "touch", "src/=x")
    check("map touch: a map with no map-commit stamp is refused, naming the refresh",
          code == 2 and "map.md has no map-commit stamp — refresh the map and stamp it (council-init's Refresh)" in err,
          out + err)
    write(mapf, "# Codebase map — x\nmap-commit: 0123456789abcdef0123456789abcdef01234567\n\n" + table)
    code, out, err = council(repo, "map", "touch", "src/=x")
    check("map touch: a stamp that isn't in this repo's history is refused, naming the rebuild",
          code == 2 and "isn't in this repo's history — rebuild the map (council-init's Refresh)" in err, out + err)
    original = "# Codebase map — x\nmap-commit: %s (built)\nupdated: 2026-09-15\n\n%s" % (built, table)
    write(mapf, original)
    for name in ("src/a.py", "docs/x.md"):
        write(os.path.join(repo, name), "b\n")
    git(repo, "commit", "-q", "-am", "two")
    head = git(repo, "rev-parse", "HEAD")
    shape = 'council map touch <dir>="<line>" …'
    for words, want in ((("map", "touch"), 'usage: council map status | map touch <dir>="<line>" …'),
                        (("map", "touch", "src"), "map touch takes <dir>=\"<line>\" pairs, and 'src' isn't one — for "
                                                  "example: council map touch src/=\"the parser moved into records/\""),
                        (("map", "touch", "src/=", "docs/=x"),
                         "the line for src/ is empty — give one line, in the user's words: council map touch "
                         "src/=\"<line>\""),
                        # On Windows Git Bash hands the helper a native command line, where a newline separates
                        # words: the helper gets src/=a and b, and refuses b as no pair (the map is unchanged either way)
                        (("map", "touch", "src/=a\nb"),
                         "map touch takes <dir>=\"<line>\" pairs, and 'b' isn't one" if os.name == "nt" else
                         "the line for src/ spans more than one line — give it as one: council map touch src/=\"<line>\""),
                        (("map", "touch", "nope/=x"), "nope/ is not a top-level area of this repo — name a top-level "
                                                      "folder (src/) or a root file, as council map status lists them: "
                                                      + shape),
                        (("map", "touch", ".council/=x"), ".council/ is not a top-level area of this repo"),
                        (("map", "touch", "src/=a", "src=b"), "src/ is named twice — give each area one line: " + shape),
                        (("map", "touch", "src/=a", "--status", "x"), "map doesn't take --status")):
        code, out, err = council(repo, *words)
        check("map touch %s: refused — %s" % (" ".join(words).replace("\n", "\\n"), want),
              code == 2 and want in err and not out and read(mapf) == original, out + err)
    code, out, err = council(repo, "map", "touch", "src/=the reader moved to src/a.py")
    section = re.search(r"\n\n## Changes (\d{4}-\d\d-\d\d)\n", read(mapf))
    check("map touch: the line goes under a dated ## Changes section at the end, and the rest of the map stays byte "
          "for byte",
          code == 0 and section is not None and read(mapf) == original + section.group(0)[1:] +
          "- src/: the reader moved to src/a.py (at %s)\n" % head[:12] and out.startswith("Wrote ") and "map.md — 1 line(s) under ## "
          "Changes " in out, out + err + read(mapf))
    check("map touch: map-commit stays while an area changed since it (docs/) has no line, and it says which",
          ("map-commit stays at %s: no line here yet for docs/, changed since it — give each a line too (%s), or "
           "refresh the map" % (built[:9], shape)) in out and "map-commit: %s (built)" % built in read(mapf), out)
    code, out, _ = council(repo, "map", "status")
    check("map status: an area touched since map-commit, with nothing changed under it after the touch, is not stale; "
          "an area with no line is", code == 0 and "docs/" in out and "src/" not in out, out)
    code, out, err = council(os.path.join(repo, "src"), "map", "touch", "docs=the guide grew", "src=the reader too",
                             "README.md=a root file is an area")
    check("map touch: from a subfolder, docs is read as docs/; a touch covering every area changed since the stamp "
          "moves map-commit to HEAD, and joins today's section",
          code == 0 and read(mapf).count("## Changes") == 1 and read(mapf).endswith(
              "- src/: the reader moved to src/a.py (at {0})\n- docs/: the guide grew (at {0})\n"
              "- src/: the reader too (at {0})\n- README.md: a root file is an area (at {0})\n".format(head[:12]))
          and "map-commit: %s (built)" % head in read(mapf)
          and "map-commit now at %s (HEAD): every area changed since the stamp has a line" % head[:9] in out, out + err)
    code, out, _ = council(repo, "map", "status")
    check("map touch: map status reads the touched map as up to date", "map: up to date" in out, out)
    git(repo, "checkout", "-q", built)                 # HEAD behind the map's commit (CODE-PROOF-11)
    code, out, _ = council(repo, "map", "status")
    check("map status: with HEAD behind the map's commit, the map is from another line of history, not up to date",
          code == 0 and "map: from another line of history — map-commit %s has 1 commit(s) HEAD doesn't" % head[:9]
          in out and "map: up to date" not in out, out)
    code, out, _ = council(repo, "doctor")
    check("doctor: ... and doctor says the same", "the map is from another line of history" in out, out)
    git(repo, "checkout", "-q", "main")

    # At close: the areas a run changed (tracked files, since the commit it opened on) that the map has no line for
    repo = new_repo(tmp, "mapclose")
    for name in ("src/a.py", "docs/x.md"):
        write(os.path.join(repo, name), "a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    write(os.path.join(repo, ".council", "map.md"), "# Codebase map — x\nmap-commit: %s\n\n%s"
          % (git(repo, "rev-parse", "HEAD"), table))
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config — map\n")
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — x\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(repo)
    council(repo, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    for name in ("src/a.py", "docs/x.md", "lib/new.py"):          # lib/ is new and untracked: not the map's business
        write(os.path.join(repo, name), "c\n")
    council(repo, "map", "touch", "docs/=the guide moved")
    code, out, err = council(repo, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("run close: a run that changed tracked files names the areas with no map line yet, and the next step",
          code == 0 and ('council: the run changed src/ since it opened, with no line in the map yet — say what '
                         'changed in each, in the user\'s words: council map touch <dir>="<line>" …') in err
          and "docs/" not in line_of(err, "with no line in the map") and "lib/" not in err, err)
    check("run close: the map warning is in the close event's warnings=, and the run closes complete",
          closed and closed[-1][6].endswith("warnings=map-touched")
          and "status: complete" in read(os.path.join(run, "session-state.md")), str(closed))
    git(repo, "commit", "-q", "-am", "three")
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — x\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(repo)
    council(repo, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    code, out, err = council(repo, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("run close: a review that changed no file says nothing about the map",
          code == 0 and "map" not in err and closed and "warnings=" not in closed[-1][6], err + str(closed))
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    write(os.path.join(repo, "src", "a.py"), "d\n")
    code, out, err = council(repo, "run", "close", "--status", "abandoned")
    check("run close --status abandoned: a run that changed files is never asked for map lines",
          code == 0 and "map" not in err, err)
    # The close asks what map status asks (map_file.stale): a line under today's ## Changes written before the run
    # opened doesn't cover what the run then changed and committed — map status calls src/ stale, and so does the close.
    repo = new_repo(tmp, "mapclose-same-day")
    for name in ("src/a.py", "docs/x.md"):
        write(os.path.join(repo, name), "a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    write(os.path.join(repo, ".council", "map.md"), "# Codebase map — x\nmap-commit: %s\n\n%s"
          % (git(repo, "rev-parse", "HEAD"), table))
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config — map\n")
    council(repo, "map", "touch", "src/=the reader, as it was this morning")
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — x\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(repo)
    council(repo, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    write(os.path.join(repo, "src", "a.py"), "changed by the run\n")
    git(repo, "commit", "-q", "-am", "the run's change")
    _, status, _ = council(repo, "map", "status")
    code, out, err = council(repo, "run", "close")
    check("run close: an area touched the same day before the run opened, then changed by the run, is named — as "
          "map status names it",
          code == 0 and "src/" in status and "council: the run changed src/ since it opened" in err, status + err)


@part("lifecycle")
def runs_init_plan(tmp):
    """A setup run opens with a plan that fits setup; doctor judges only open runs' plans."""
    ip = new_repo(tmp, "initplan")
    write(os.path.join(ip, "a.py"), "x = 1\n")
    git(ip, "add", "-A")
    git(ip, "commit", "-q", "-m", "init")
    _, irun, _ = council(ip, "run", "open", "council-init")
    irun = irun.strip()
    code, out, err = council(ip, "run", "plan", "check")
    check("run open council-init: its plan is valid as it opens — solo, the Chair only, self-verified",
          code == 0 and "plan: valid · solo · 1 selected, 0 skipped · 0 agent run(s)" in out, out + err)
    plan = read(os.path.join(irun, "run-plan.tsv"))
    rows = {tuple(x.split("\t")[:3]): x.split("\t") for x in plan.splitlines() if x and not x.startswith("#")}
    chosen = [("run", "run", "size"), ("assessment", "run", "risk"), ("assessment", "run", "complexity"),
              ("assessment", "run", "uncertainty"), ("budget", "run", "estimated-tokens"), ("verification", "run", "level")]
    check("run open council-init: every value the helper chose says in its reason that it is setup's default",
          all(len(rows.get(k, [])) == 5 and rows[k][4].startswith("setup default:") for k in chosen)
          and rows.get(("run", "run", "id"), ["", "", "", ""])[3] == os.path.basename(irun), plan)
    st = read(os.path.join(irun, "session-state.md"))
    check("run open council-init: its next step is setup's, not Convene's",
          "next: follow council-init" in st and "size the run and ask" not in st, st)
    # A large repo's mapping squad, as council-init Phase D says: the worker rows at the plan's foot
    mapping = [x[2:].replace("<area>", "src").replace("<the area's paths>", "src/**")
               for x in plan.splitlines() if x.startswith("# ") and "\tmap-<area>\t" in x]
    squad = re.sub(r"^run\trun\tsize\tsolo\t.*$", "run\trun\tsize\tsquad\ta large repo: one mapping worker per area",
                   plan, flags=re.MULTILINE).replace("\testimated-tokens\t0\t", "\testimated-tokens\t80000\t")
    write(os.path.join(irun, "run-plan.tsv"), squad + "\n".join(mapping) + "\n")
    code, out, err = council(ip, "run", "plan", "check")
    check("council-init plan: the mapping rows at its foot make a valid squad",
          code == 0 and "squad · 2 selected" in out, out + err + "\n".join(mapping))
    code, out, err = council(ip, "seat", "map-src", "running", "agent=a1")
    code2, out2, err2 = council(ip, "state", "phase=work")
    check("council-init: a mapping worker is recorded and the run moves on, with no plan error",
          code == 0 and code2 == 0 and "ERROR" not in out + err + out2 + err2, out + err + out2 + err2)
    council(ip, "seat", "map-src", "done", "agent=a1", "tokens=30000")
    council(ip, "run", "close")

    # Doctor judges only open runs' plans: a closed run's plan is the record of what was decided then
    write(os.path.join(ip, ".council", "council.config.md"), "# Council config — initplan\n\n## Run preferences\n- agent cap: 10\n")
    _, done, _ = council(ip, "run", "open", "council-review")
    done = done.strip()
    write_plan(done, selected=("hunt", "beck"))
    to_deliver(ip)
    council(ip, "state", "phase=learn")
    council(ip, "run", "close")
    _, left, _ = council(ip, "run", "open", "council-review")
    left = left.strip()
    council(ip, "run", "close", "--status", "abandoned")
    write(os.path.join(ip, ".council", "council.config.md"), "# Council config — initplan\n\n## Run preferences\n- agent cap: 2\n")
    _, live, _ = council(ip, "run", "open", "council-review")
    live = live.strip()
    write_plan(live, selected=("hunt", "beck"))
    write(os.path.join(live, "session-state.md"), read(os.path.join(live, "session-state.md")).replace("phase: convene", "phase: work"))
    code, out, _ = council(ip, "doctor")
    # Whole names only: runs opened in the same second are <ts>-review, <ts>-review-2, …, so a closed run's
    # name is part of the open one's (a fast CI runner did exactly that).
    named = [os.path.basename(r) for r in (irun, done, left)
             if re.search(re.escape(os.path.basename(r)) + r"(?![\w-])", out)]
    check("doctor: never judges a closed run's plan — setup's, an unfinished abandoned one, or one made under a higher agent cap",
          not named, out)
    check("doctor: an open run's plan past Assign is still checked against today's agent cap",
          f"run {os.path.basename(live)} has an invalid run plan" in out, out)

@part("gates")
def resume(tmp):
    # Carrying on with a run: council run resume
    rs = new_repo(tmp, "resume")
    write(os.path.join(rs, ".council", "council.config.md"), "# Council config — resume\n")
    code, rrun, _ = council(rs, "run", "open", "council-review", env=session("sess-old"))
    rrun = rrun.strip()
    write_plan(rrun, selected=("hunt", "beck"))
    rname, rstate = os.path.basename(rrun), os.path.join(rrun, "session-state.md")
    council(rs, "seat", "hunt", "running", "agent=a1")
    council(rs, "run", "close", "--status", "paused")
    code, _, err = council(rs, "state")
    check("state: with only a paused run left, the error names council run resume",
          code == 2 and f"council run resume --run {rname}" in err, err)
    council(rs, "state", "--run", rname, "phase=prepare", env={"CLAUDE_CODE_SESSION_ID": "sess-new"})
    council(rs, "seat", "--run", rname, "beck", "done", env={"CLAUDE_CODE_SESSION_ID": "sess-new"})
    check("state and seat never take a run over from the session that drives it", "session: sess-old" in read(rstate), read(rstate))
    code, out, err = council(rs, "run", "resume", env={"CLAUDE_CODE_SESSION_ID": "sess-new"})
    st = read(rstate)
    check("run resume: the one open run (paused) is in progress again, driven by this session, its closed: stamp gone",
          code == 0 and rname in out and "status: in-progress" in st and "session: sess-new" in st and "closed:" not in st, out + err + st)
    check("run resume: names the session that drove it and the seats still marked running",
          "sess-old" in out + err and "still working: hunt" in out, out + err)
    code, out, err = council(rs, "state", "phase=work")
    check("run resume: plain commands act on the run again", code == 0 and "phase work · in-progress" in out, out + err)
    if os.name != "nt":
        os.chmod(rstate, 0o640)
    council(rs, "state", "phase=work")
    left = [n for n in os.listdir(rrun) if n.startswith(".state.") or ".tmp" in n]
    check("state: the state file is swapped in whole — no temporary file left, and a mode the user set is kept",
          not left and (os.name == "nt" or os.stat(rstate).st_mode & 0o7777 == 0o640),
          f"{left} · {oct(os.stat(rstate).st_mode)}")
    to_deliver(rs)
    council(rs, "run", "close")
    code, _, err = council(rs, "run", "resume", "--run", rname)
    check("run resume: a completed run is refused, with the way forward", code == 2 and "complete" in err and "council run open" in err, err)
    code, _, err = council(rs, "run", "resume")
    check("run resume: with no open run here, says so", code == 2 and "no open run" in err, err)
    code, p1, _ = council(rs, "run", "open", "council-plan")
    council(rs, "run", "close", "--status", "paused")
    code, p2, _ = council(rs, "run", "open", "council-research")
    council(rs, "run", "close", "--status", "paused")
    code, _, err = council(rs, "run", "resume")
    check("run resume: with several open runs, asks which (--run), never guesses", code == 2 and "several" in err and "--run" in err, err)
    code, out, err = council(rs, "run", "resume", "--run", os.path.basename(p1.strip()))
    check("run resume --run: resumes the named run only",
          code == 0 and "status: in-progress" in read(os.path.join(p1.strip(), "session-state.md"))
          and "status: paused" in read(os.path.join(p2.strip(), "session-state.md")), out + err)
    # From a linked worktree, the run's usual relative path (.council/runs/<name>, written from the main
    # checkout) names the same run: the worktree's council home is the main checkout's.
    write(os.path.join(rs, "a.txt"), "x\n")
    git(rs, "add", "a.txt")
    git(rs, "commit", "-q", "-m", "init")
    rwt = os.path.join(tmp, "resume-wt")
    git(rs, "worktree", "add", "-q", "-b", "resume-wt", rwt)
    council(rs, "run", "close", "--run", os.path.basename(p1.strip()), "--status", "paused")
    p2name = os.path.basename(p2.strip())
    code, out, err = council(rwt, "run", "resume", "--run", ".council/runs/" + p2name)
    check("run resume --run .council/runs/<name>: works from a linked worktree too",
          code == 0 and f"resumed {p2name}" in out and "status: in-progress" in read(os.path.join(p2.strip(), "session-state.md")),
          out + err)
    code, out, err = council(rwt, "state", "--run", ".council\\runs\\" + os.path.basename(p1.strip()) + "\\")
    check("--run .council\\runs\\<name>\\ (backslashes) from a linked worktree names the same run",
          code == 0 and "mode: council-plan" in out, out + err)
    code, _, err = council(rwt, "state", "--run", ".council/runs/2020-01-01-000000-review")
    check("--run: a relative path that names no run is still refused", code == 2 and "not a run folder" in err, err)
    code, _, err = council(rwt, "state", "--run", "c:.council/runs/" + os.path.basename(p1.strip()))
    check("--run: a drive path (c:…, no slash after the drive) is absolute, never a name looked up under runs/",
          code == 2 and "not a run folder" in err, err)

@part("runs")
def runs_fingerprint_and_far_close(tmp):
    # The stack fingerprint
    code, out, _ = council(fresh, "fingerprint")
    fp = out.strip()
    check("fingerprint: prints a hash and what it's made of",
          re.match(r"^stack-fingerprint: [0-9a-f]{12} — manifests: none · languages: none$", fp) is not None, fp)
    write(os.path.join(fresh, ".council", "council.config.md"),
          "# Council config — fresh\nlast-verified: 2026-09-15 @ x\n" + fp + "\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked |\n|---|---|---|---|---|\n| t | `true` | verify | yes | ok |\n")
    code, out, _ = council(fresh, "fingerprint", "check")
    check("fingerprint check: an unchanged stack passes", code == 0 and "unchanged" in out, out)
    write(os.path.join(fresh, "go.mod"), "module x\n")
    for name in ("a", "b", "c"):
        write(os.path.join(fresh, "cmd", f"{name}.go"), "package main\n")
    git(fresh, "add", "-A")
    git(fresh, "commit", "-q", "-m", "go")
    code, out, _ = council(fresh, "fingerprint", "check")
    check("fingerprint check: a new language or build file is a changed stack", code == 1 and "added: go.mod, go" in out, out)
    code, out, _ = council(fresh, "doctor")
    check("doctor: notices a changed stack", "the stack changed since council-init" in out, out)
    check("doctor: flags an older Gates table without side effects", "no Side effects column" in out, out)
    write(os.path.join(fresh, "Makefile"), "all:\n")
    git(fresh, "add", "-A")
    git(fresh, "commit", "-q", "-m", "make")
    _, fp_top, _ = council(fresh, "fingerprint")
    _, fp_sub, _ = council(os.path.join(fresh, "cmd"), "fingerprint")
    other_locale = next((loc for loc in ("en_US.UTF-8", "en_GB.UTF-8", "C.UTF-8")
                         if subprocess.run([BASH, "-c", "printf 'B\\na\\n' | sort"], capture_output=True, text=True,
                                           env=dict(GIT_ENV, LC_ALL=loc)).stdout == "a\nB\n"), "")
    _, fp_loc, _ = council(fresh, "fingerprint", env={"LC_ALL": other_locale or "C"})
    check("fingerprint: the same from a subfolder and under another locale"
          + ("" if other_locale else " (no second locale here: only the subfolder is proved)"),
          fp_top == fp_sub == fp_loc and "Makefile, go.mod" in fp_top, fp_top + fp_sub + fp_loc)

    # A run closes in its own council home, wherever the close runs from
    code, r4, _ = council(fresh, "run", "open", "council-review")
    r4 = r4.strip()
    council(fresh, "seat", "hunt", "done", "tokens=1000", "--run", r4)
    write_plan(r4, selected=("hunt",))
    to_deliver(fresh, "--run", r4)
    code, out, err = council(plain, "run", "close", "--run", r4)
    check("run close from another folder: the run closes in its own council home, and nothing is written in the other",
          code == 0 and "status: complete" in read(os.path.join(r4, "session-state.md"))
          and not os.path.exists(os.path.join(plain, ".council", "runs")), out + err)

@part("requests")
def requests_proof_test_modules(tmp):
    """FR-6: council check finds the test a proof ran when its command names a module (`python -m unittest
    tests.test_cli`, a test case or method in it) or a pytest node (`tests/test_node.py::test_a`)."""
    repo, run = revert_build(tmp, "modules")
    write(os.path.join(repo, "tests", "test_cli.py"), "import unittest\n")
    write(os.path.join(repo, "tests", "test_node.py"), "def test_a():\n    pass\n")
    for n, command in ((1, "python -m unittest tests.test_cli"), (2, "python -m pytest -q tests/test_node.py::test_a"),
                       (3, "python -m unittest -v tests.test_cli.CliTest.test_a")):
        for side, code in (("before", 1), ("after", 0)):
            write(os.path.join(run, "gates", "%s-%d.json" % (side, n)), '{"gate": "%s-%d", "command": "%s", '
                  '"exit": %d, "seconds": 1, "when": "2026-09-16 10:00:0%d"}\n' % (side, n, command, code, code))
    code, out, err = council(repo, "check")
    check("check: a unittest module, a test method in one and a pytest node each name the test file they ran",
          "task 1  proof  ok · test saved: tests/test_cli.py" in out
          and "task 2  proof  ok · test saved: tests/test_node.py" in out
          and "task 3  proof  ok · test saved: tests/test_cli.py" in out
          and "3 left a test behind in the project" in out, out + err)


@part("requests")
def requests_and_proofs(tmp):
    global req, asks, filed   # later "requests" blocks carry on with these
    # 0.6 — the user's request word for word, the post-game
    req = new_repo(tmp, "req")
    write(os.path.join(req, "a.txt"), "one\ntwo\n")
    git(req, "add", "-A")
    git(req, "commit", "-q", "-m", "a")
    write(os.path.join(req, ".council", "council.config.md"), "# Council config\n## Memory\n- conventions: .council/conventions.md\n")
    write(os.path.join(req, ".council", "conventions.md"), "# Conventions\n## Enforced Conventions (EC)\n"
          "### EC-1: plans that touch migrations get a rollback task\n**Rule:** always · **Why:** x\n**Scope:** council-plan\n")
    code, prun, err = council(req, "run", "open", "council-plan")
    prun = prun.strip()
    check("run open: stdout is the folder alone; the request reminder goes to stderr",
          code == 0 and os.path.isdir(prun) and "ask.md before anything else" in err, prun + err)
    code, _, err = council(req, "ask", "save")
    check("ask save: refuses without an ask.md", code == 2 and "no ask.md" in err, err)
    write(os.path.join(prun, "ask.md"), "# Ask — Empty\nsource: said at the time\n## In your words\n\n## Later, in your words\n")
    code, _, err = council(req, "ask", "save")
    check("ask save: refuses an ask.md with no words", code == 2 and "no words" in err, err)
    words = ("We need CSV export,  filterable by `date` and $OWNER — \"admins\" only.  \n"
             "Key: sk-abcdefghijklmnopqrstuvwx · token=ghp_abcdefghijklmnopqrstuvwxyz1234 · café\n")
    ask_text = ("# Ask — CSV export for Reports!\nsource: said at the time\n## In your words\n" + words
                + "## Later, in your words\n").replace("\n", "\r\n")
    with open(os.path.join(prun, "ask.md"), "w", encoding="utf-8", newline="") as f:
        f.write(ask_text)
    code, out, err = council(req, "ask", "save")
    asks = os.path.join(req, ".council", "asks")
    filed = sorted(os.listdir(asks)) if os.path.isdir(asks) else ["?"]
    with open(os.path.join(asks, filed[0]), encoding="utf-8", newline="") as f:
        body = f.read() if filed[0] != "?" else ""
    check("ask save: files a new request as asks/<date>-<slug>.md",
          code == 0 and len(filed) == 1 and filed[0].endswith("-csv-export-for-reports.md") and "(new)" in out, out + err)
    check("ask save: run and mode follow line 1; the rest stays as written (CRLF, backticks, $, quotes, UTF-8)",
          body.startswith("# Ask — CSV export for Reports!\r\nrun: ") and "\nmode: council-plan\n" in body
          and "filterable by `date` and $OWNER — \"admins\" only.  \r\n" in body and "café" in body, repr(body[:400]))
    check("ask save: redacts secret-looking strings and says so",
          "sk-abc" not in body and "ghp_" not in body and body.count("[redacted]") == 2 and "redacted 2" in out, out + repr(body))
    check("ask save: records ask= in the state", f"ask: .council/asks/{filed[0]}" in read(os.path.join(prun, "session-state.md")))
    code, out, _ = council(req, "memory", "select")
    check("memory select: a lesson scoped to a mode applies in that mode's runs", "EC-1" in out, out)
    council(req, "run", "close", "--status", "abandoned")
    code, prun2, _ = council(req, "run", "open", "council-plan")
    with open(os.path.join(prun2.strip(), "ask.md"), "w", encoding="utf-8", newline="") as f:
        f.write(ask_text)
    code, out, _ = council(req, "ask", "save")
    check("ask save: the same name on the same day gets -2", "-csv-export-for-reports-2.md (new)" in out, out)
    gi = read(os.path.join(req, ".council", ".gitignore"))
    check("ask save: the requests stay out of git — asks/ is added to .council/.gitignore, once",
          [l.strip() for l in gi.splitlines()].count("asks/") == 1 and "runs/" in gi.split(), gi)
    council(req, "run", "close", "--status", "abandoned")
    code, irun, _ = council(req, "run", "open", "council-implement")
    irun = irun.strip()
    write_plan(irun, selected=("leach",))
    council(req, "state", f"ask=.council/asks/{filed[0]}")
    code, out, _ = council(req, "memory", "select")
    check("memory select: ... and not in another mode's runs", code == 0 and "EC-1" not in out and "memory: 0 scoped" in out, out)
    write(os.path.join(irun, "ask.md"), "# Ask — build it\nsource: said at the time\n## In your words\n(no new words)\n## Later, in your words\n")
    before = read(os.path.join(asks, filed[0]))
    code, out, _ = council(req, "ask", "save")
    check("ask save: a continuing request with no new words appends nothing",
          "(no new words)" in out and read(os.path.join(asks, filed[0])) == before, out)
    write(os.path.join(irun, "ask.md"), "# Ask — build it\n## In your words\nAlso add a PDF option.\n"
          "## Later, in your words\n- 2026-09-15: \"drop the owner filter\"\n")
    code, out, _ = council(req, "ask", "save")
    after = read(os.path.join(asks, filed[0]))
    check("ask save: a continuing request appends its new words under a dated heading",
          "(continued)" in out and after.startswith(before) and "— council-implement, run " in after
          and "Also add a PDF option." in after and "drop the owner filter" in after, out + after)
    with open(os.path.join(irun, "ask.md"), "w", encoding="utf-8", newline="") as f:
        f.write("# Ask — more\r\n## In your words\r\nAlso export XLSX.\r\n## Later, in your words\r\n")
    council(req, "ask", "save")
    with open(os.path.join(asks, filed[0]), "rb") as f:
        raw = f.read()
    check("ask save: a continuing request keeps its words' CRLF endings", b"Also export XLSX.\r\n" in raw, repr(raw[-120:]))
    council(req, "state", "ask=.council/asks/missing.md")
    code, _, err = council(req, "ask", "save")
    check("ask save: a continued request that has gone missing is an error", code == 2 and "missing" in err, err)
    council(req, "state", f"ask=.council/asks/{filed[0]}")

    write(os.path.join(irun, "brief.md"), "# Brief\n## Seats\n### leach — Data (Leach)\n- ref: none\n- out: seats/leach.md\n")
    write(os.path.join(irun, "seats", "leach.md"), "# Leach — Data (council-plan)\nref: none\n## Index\n1 · must · Principle 1 · a.txt:1 · x\n")
    council(req, "seat", "leach", "running", "agent=w1")
    council(req, "seat", "leach", "done", "tokens=20000")
    council(req, "seat", "leach", "running", "agent=w1")
    council(req, "seat", "leach", "failed", "note=interrupted")
    council(req, "seat", "leach", "running")
    code, out, _ = council(req, "seat", "leach", "done", "tokens=6000")
    check("seat: a resumed worker adds tokens, not agents", "seats: 1 of 1 done" in out and "~26k tokens so far" in out, out)

    write(os.path.join(irun, "ask.md"), "# Ask — more\n## In your words\nAlso email the export every Monday morning.\n")
    write(os.path.join(irun, "synthesis.md"), "# Synthesis\n## Kept\n"
          '1 · must · ask · reports · export · quote: "CSV export,  filterable by `date`"\n'
          '2 · must · ask · reports · email · quote: “Also email the export every Monday morning.”\n'
          '3 · must · ask · reports · team · quote: "filterable by team"\n'
          '4 · must · ask · reports · none\n'
          '5 · must · ask · reports · short · Quote: "port"\n')
    code, out, _ = council(req, "check")
    check("check: a quote found only in the filed request passes (whitespace collapsed)", "synthesis#1  quote  ok" in out, out)
    check("check: a quote found only in this run's ask.md passes — curly quotes too", "synthesis#2  quote  ok" in out, out)
    check("check: a paraphrased quote fails", code == 1 and "synthesis#3  quote  NOT-IN-THE-REQUEST" in out, out)
    check("check: a request part with no quote, or a one-word one, is broken",
          "synthesis#4  quote  NO-QUOTE" in out and "synthesis#5  quote  TOO-SHORT" in out
          and "2 of 5 quotes found in the request" in out, out)
    elsewhere = os.path.join(tmp, "request-outside-asks.md")
    write(elsewhere, read(os.path.join(asks, filed[0])))
    council(req, "state", "ask=" + slash(elsewhere))
    code, out, _ = council(req, "check")
    council(req, "state", f"ask=.council/asks/{filed[0]}")
    check("check: a request file outside .council/asks/ is no filed request, even when the state's ask: names it",
          code == 1 and "synthesis#1  quote  NOT-IN-THE-REQUEST" in out and "synthesis#2  quote  ok" in out, out)
    qrepo = new_repo(tmp, "quotes")
    write(os.path.join(qrepo, "x.txt"), "x\n")
    git(qrepo, "add", "-A")
    git(qrepo, "commit", "-q", "-m", "x")
    code, qrun, _ = council(qrepo, "run", "open", "council-postgame")
    qrun = qrun.strip()
    fake_key = "sk" + "_live_" + "NOTREAL" * 4          # assembled here, so no key-shaped string sits in the file
    write(os.path.join(qrun, "ask.md"), "# Ask — panel\nsource: said at the time\n## In your words\n"
          "The quote panel shouldn’t freeze when the feed drops.\n"
          "Show the last price in **bold** and keep the 5 minute chart.\nit must never place orders.\n"
          f"Wire checkout with the key {fake_key} and email a receipt.\n"
          "Keep `npm test` green and the 5 minute chart​ visible.\n")
    write(os.path.join(qrun, "synthesis.md"), "# Synthesis\n## Kept\n"
          '1 · must · ask · panel · no freeze · quote: "The quote panel shouldn\'t freeze when the feed drops."\n'
          '2 · must · ask · panel · bold · quote: "Show the last price in **bold** and keep the 5 minute chart."\n'
          '3 · must · ask · panel · bold · quote: "Show the last price in bold and keep"\n'
          '4 · must · ask · orders · never · quote: "It must never place orders."\n'
          '5 · must · ask · panel · Quote: stays live · quote: "shouldn’t freeze when the feed"\n'
          '6 · must · Ask · orders · may trade · quote: "the app may place orders on its own"\n'
          '7 · should · asks · orders · a mistyped part · quote: "never place orders"\n'
          f'8 · must · ask · payments · the key · quote: "Wire checkout with the key {fake_key}"\n'
          '9 · must · ask · payments · redacted · quote: "Wire checkout with the key [redacted] and email"\n'
          '10 · must · ask · orders · an em dash before quote — quote: "must never place orders"\n'
          '11 · must · ask · orders · a bracketed quote (quote: "must never place orders")\n'
          '12 · must · ask · orders · no blank after the mark ·quote: "must never place orders"\n'
          '13 · must · ask · panel · a zero-width space in the request · quote: "the 5 minute chart visible"\n'
          '14 · must · ask · panel · backticks dropped · quote: "Keep npm test green"\n')
    code, out, _ = council(qrepo, "check")
    check("check: a quote that differs only by a curly apostrophe or a non-breaking space passes",
          "synthesis#1  quote  ok" in out and "synthesis#2  quote  ok" in out, out)
    check("check: a quote that differs only in capitals or ** marks says exactly that",
          "synthesis#3  quote  NOT-EXACT" in out and "synthesis#4  quote  NOT-EXACT" in out, out)
    check("check: 'Quote:' in a title never hides the part's quote", "synthesis#5  quote  ok" in out, out)
    check("check: in a post-game, a part whose third field isn't exactly 'ask' is still checked",
          "synthesis#6  quote  NOT-IN-THE-REQUEST" in out and "synthesis#7  quote  ok" in out, out)
    check("check: a quote holding a secret-looking string fails; the redacted words pass",
          code == 1 and "synthesis#8  quote  SECRET" in out and "synthesis#9  quote  ok" in out, out)
    check("check: a quote introduced by an em dash, a bracket or no blank at all is still found",
          all(f"synthesis#{i}  quote  ok" in out for i in (10, 11, 12)), out)
    check("check: an invisible character in the request is not a paraphrase; dropped backticks are named",
          "synthesis#13  quote  ok" in out and "synthesis#14  quote  NOT-EXACT" in out
          and "9 of 14 quotes found in the request" in out, out)
    # A post-game's next tasks close gaps against the request's own words, nothing else: a real one tasked
    # check helpers and test scaffolding, and chained post-games ate the day.
    write(os.path.join(qrepo, ".council", "postgames", "2026-11-12-panel.md"), "# Post-game: panel\n"
          "## Next move\nFinish — two parts are not met\n### Next tasks\n"
          "#### 1. Keep the panel live\n| | |\n|---|---|\n| **Touches** | panel |\n"
          '| **Done when** | part 1: "The quote panel shouldn’t freeze when the feed drops." — drop the feed, the panel updates |\n'
          "#### 2. Harden the check helper\n| | |\n|---|---|\n"
          '| **Done when** | "the check helper rejects an empty file" — run it on an empty file |\n'
          "#### 3. Tidy the scaffolding\n| | |\n|---|---|\n| **Touches** | tests/ |\n"
          "#### 4. Never trade\n| | |\n|---|---|\n| **Done when** | part 4: \"must never place orders\" — no order call |\n"
          "#### 5. Faster tests\n| | |\n|---|---|\n| **Done when** | the suite runs in under a minute |\n"
          "#### 6. Keep the chart\n| | |\n|---|---|\n| **Done when** | part 5: \"the 5 minute chart visible\" — open the panel |\n"
          "## Noticed, not tasked\n- the check helper takes no empty file — tools/check.sh — reach today: latent\n"
          "## Ideas you didn't ask for\n#### 9. Not a next task\n| **Done when** | nothing |\n")
    council(qrepo, "state", "deliverable=.council/postgames/2026-11-12-panel.md")
    code, out, _ = council(qrepo, "check")
    check("check: a post-game's next task whose Done-when quotes a part of the request passes",
          "next task 1  done-when  ok" in out and "next task 4  done-when  ok" in out, out)
    check("check: a next task that quotes words the request never said, quotes nothing or has no Done-when is refused",
          code == 1 and "next task 2  done-when  NOT-IN-THE-REQUEST" in out and "next task 3  done-when  NO-DONE-WHEN" in out
          and "next task 5  done-when  NO-QUOTE" in out and "3 next task(s) quote no part of the request" in out
          and "Noticed, not tasked" in out, out)
    check("check: a heading under another section is no next task", "next task 9" not in out, out)
    check("check: a next task's quote over an invisible character in the request is no paraphrase, as a part's is",
          "next task 6  done-when  ok" in out, out)
    srepo = new_repo(tmp, "short-request")
    write(os.path.join(srepo, "x.txt"), "x\n")
    git(srepo, "add", "-A")
    git(srepo, "commit", "-q", "-m", "x")
    _, srun, _ = council(srepo, "run", "open", "council-postgame")
    srun = srun.strip()
    write(os.path.join(srun, "ask.md"), "# Ask — typos\n## In your words\nFix typos\n")
    write(os.path.join(srepo, ".council", "postgames", "typos.md"), "# Post-game: typos\n### Next tasks\n"
          "#### 1. The rest\n| | |\n|---|---|\n| **Done when** | part 1: \"Fix typos\" — no typo left |\n"
          "## Noticed, not tasked\n- none\n")
    council(srepo, "state", "deliverable=.council/postgames/typos.md")
    code, out, _ = council(srepo, "check")
    check("check: a next task may quote a request shorter than three words whole, as a part may",
          "next task 1  done-when  ok" in out, out)
    write(os.path.join(srun, "ask.md"), '# Ask — label\n## In your words\nThe button should say "Save" not "OK" here.\n')
    write(os.path.join(srepo, ".council", "postgames", "typos.md"), "# Post-game: label\n### Next tasks\n"
          '#### 1. Label\n| | |\n|---|---|\n| **Done when** | part 1: "say "Save" not "OK" here." — the button reads "Save" |\n'
          '#### 2. Made up\n| | |\n|---|---|\n| **Done when** | part 1: "say "Save" or "Store"" — it reads "Save" |\n'
          "## Noticed, not tasked\n- none\n")
    code, out, _ = council(srepo, "check")
    check("check: a next task's quote of words that hold quotes runs to its own closing quote",
          "next task 1  done-when  ok" in out and "next task 2  done-when  ok" not in out, out)
    council(qrepo, "run", "close", "--status", "abandoned")
    to_deliver(req)
    code, out, err = council(req, "run", "close")
    check("run close: no warning when the request was filed", code == 0 and "no request was filed" not in err, err)
    write_plan(council(req, "run", "open", "council-review")[1].strip())
    to_deliver(req)
    code, out, err = council(req, "run", "close")
    check("run close: warns when a completed review filed no request", code == 0 and "no request was filed" in err, err)

    # A build's own proof: the before-check really failed, the after-check really passed, and the
    # test that proves it is saved in the project rather than thrown away with the run folder.
    write(os.path.join(req, "tests", "test_x.py"), "def test_gap():\n    assert True\n")
    git(req, "add", "-A")
    git(req, "commit", "-q", "-m", "a test")
    code, brun, _ = council(req, "run", "open", "council-implement")
    brun = brun.strip()

    def verdict_json(name, cmd, code_):
        write(os.path.join(brun, "gates", name + ".json"),
              '{"gate": "%s", "command": "%s", "exit": %d, "seconds": 1, "when": "2026-09-16 10:00:00"}\n'
              % (name, cmd, code_))

    verdict_json("before-1", "pytest tests/test_x.py::test_gap", 1)
    verdict_json("after-1", "pytest tests/test_x.py::test_gap", 0)
    verdict_json("before-2", 'npm test -- -t \\"expired token\\"', 1)
    verdict_json("after-2", 'npm test -- -t \\"expired token\\"', 0)
    verdict_json("before-3", "echo fine", 0)
    verdict_json("after-3", "echo fine", 0)
    verdict_json("before-4", "pytest tests/test_gone.py", 1)
    verdict_json("after-4", "pytest tests/test_gone.py", 2)
    verdict_json("before-5", "pytest tests/test_gone.py", 1)
    write(os.path.join(req, "src", "app.py"), "print('hi')\n")
    git(req, "add", "-A")
    git(req, "commit", "-q", "-m", "an app file")
    verdict_json("before-6", "python src/app.py --check", 1)
    verdict_json("after-6", "python src/app.py --check", 0)
    write(os.path.join(req, "tests", "test_fresh.py"), "def test_fresh():\n    assert True\n")   # written, not staged
    verdict_json("before-7", "pytest tests/test_fresh.py", 1)
    verdict_json("after-7", "pytest tests/test_fresh.py", 0)
    verdict_json("before-8", "pytest tests/test_x.py", 1)
    verdict_json("after-8", "true", 0)
    verdict_json("after-9", "pytest tests/test_x.py", 0)
    write(os.path.join(req, "tests", "pytest.ini"), "[pytest]\n")
    git(req, "add", "-A")
    git(req, "commit", "-q", "-m", "a config file")
    verdict_json("before-10", "grep -q marker tests/pytest.ini", 1)
    verdict_json("after-10", "grep -q marker tests/pytest.ini", 0)
    verdict_json("before-11", "pytest -c tests/pytest.ini tests/test_x.py", 1)
    verdict_json("after-11", "pytest -c tests/pytest.ini tests/test_x.py", 0)
    code, out, _ = council(req, "check")
    check("check: a fix whose before-check failed and after-check passed is proved, and names the saved test",
          "task 1  proof  ok \u00b7 test saved: tests/test_x.py" in out, out)
    check("check: a proof whose command names no tracked file under-claims rather than lying",
          "task 2  proof  ok \u00b7 couldn't confirm a saved test" in out, out)
    check("check: a before-check that never failed is broken proof",
          code == 1 and "task 3  proof  BEFORE-PASSED" in out, out)
    check("check: an after-check that still fails, and a missing after-check, are both broken",
          "task 4  proof  AFTER-FAILED" in out and "task 5  proof  NO-AFTER" in out, out)
    check("check: a tracked file that isn't a test never counts as a saved test",
          "task 6  proof  ok \u00b7 couldn't confirm a saved test" in out, out)
    check("check: the test a build just wrote counts before it is committed",
          "task 7  proof  ok \u00b7 test saved: tests/test_fresh.py" in out, out)
    check("check: an after-check that isn't the before-check is broken proof",
          "task 8  proof  DIFFERENT-COMMAND" in out, out)
    check("check: an after-check with nothing before it is broken proof",
          "task 9  proof  NO-BEFORE" in out, out)
    check("check: a config file that merely lives under tests/ is not a saved test",
          "task 10  proof  ok \u00b7 couldn't confirm a saved test" in out, out)
    check("check: the real test wins over a config file named in the same command",
          "task 11  proof  ok \u00b7 test saved: tests/test_x.py" in out, out)
    check("check: leads with the damage, and counts only proofs that held",
          "check: 6 of 11 fix(es) proved \u00b7 5 broken \u00b7 3 left a test behind in the project" in out, out)
    check("check: the summary names proof as its own kind of breakage",
          "broken (citations and proof)" in out or "broken (citations, quotes and proof)" in out, out)
    check("check: the proof rows land in check.md too", "| task 1 | proof | ok |" in read(os.path.join(brun, "check.md")))

    # Where a proof names its test: a Godot flag, a subfolder, a config file, a path outside the project
    proof = new_repo(tmp, "proof")
    for p in ["test/unit/test_player.gd", "webapp/frontend/src/utils/fmt.test.js",
              "webapp/backend/tests/test_expiry.py", "tests/test_settings.toml", "evals/run_cli.py", "src/app.py"]:
        write(os.path.join(proof, p), "x\n")
    write(os.path.join(proof, ".council", "council.config.md"), "# Council config — proof\n")
    git(proof, "add", "-A")
    git(proof, "commit", "-q", "-m", "tests")
    outside = os.path.join(tmp, "outside", "test_repro.py")
    write(outside, "x\n")
    code, prf, _ = council(proof, "run", "open", "council-implement")
    prf = prf.strip()
    for n, cmd in enumerate(["godot --headless -s addons/gut/gut_cmdln.gd -gtest=res://test/unit/test_player.gd -gexit",
                             "npm --prefix webapp/frontend test -- src/utils/fmt.test.js",
                             "cd webapp/backend && python -m pytest tests/test_expiry.py::test_y",
                             "pytest -c tests/test_settings.toml -k expiry",
                             "pytest " + slash(outside),
                             "(cd webapp/backend && pytest tests/test_expiry.py)",
                             "cd " + slash(tmp) + " && pytest webapp/backend/tests/test_expiry.py",
                             "cd webapp/frontend && pytest ../backend/tests/test_expiry.py",
                             "python evals/run_cli.py --group runs --block runs_found_by_session",
                             "python tests/../src/app.py --check"], start=1):
        for name, ex in ((f"before-{n}", 1), (f"after-{n}", 0)):
            write(os.path.join(prf, "gates", name + ".json"),
                  '{"gate": "%s", "command": "%s", "exit": %d, "seconds": 1, "when": "2026-09-16 10:00:00"}\n' % (name, cmd, ex))
    write(os.path.join(prf, "seats", "diagnose-2.md"), "# Diagnosis — task 2\nref: none\n## Index\n"
          "1 · likely · root cause · webapp/backend/tests/test_expiry.py:9-12 · the lines before the fix\n")
    for slug in ("reader", "runner"):      # the pair reads the whole change before the fix round moves its lines
        write(os.path.join(prf, "seats", slug + ".md"), "# %s\n## Index\n"
              "1 · P2 · Principle 1 · webapp/backend/tests/test_expiry.py:40-44 · lines the fix round moved\n" % slug)
    code, out, _ = council(proof, "check")
    check("check: a Godot test named as -gtest=res://… counts as the saved test",
          "task 1  proof  ok · test saved: test/unit/test_player.gd" in out, out)
    check("check: a test path under npm --prefix <dir>, or after cd <dir> &&, is found in that folder",
          "task 2  proof  ok · test saved: webapp/frontend/src/utils/fmt.test.js" in out
          and "task 3  proof  ok · test saved: webapp/backend/tests/test_expiry.py" in out, out)
    check("check: a config file is never a saved test, even when its name says test",
          "task 4  proof  ok · couldn't confirm a saved test" in out, out)
    check("check: a test file outside the project is never a test the project keeps",
          "task 5  proof  ok · couldn't confirm a saved test" in out, out)
    check("check: a test run in a subshell — (cd <dir> && …) — is found in that folder",
          "task 6  proof  ok · test saved: webapp/backend/tests/test_expiry.py" in out, out)
    check("check: after a cd out of the project, the project's own file of that name is not the saved test",
          "task 7  proof  ok · couldn't confirm a saved test" in out, out)
    check("check: a test path that walks back up out of a cd folder is named as the file it is",
          "task 8  proof  ok · test saved: webapp/backend/tests/test_expiry.py" in out, out)
    check("check: a test file kept in a test folder — a block-based runner like evals/run_cli.py --block … — is a saved "
          "test (run 2: every task read \"couldn't confirm a saved test\")",
          "task 9  proof  ok · test saved: evals/run_cli.py" in out, out)
    check("check: a path that only passes through a test folder (tests/../src/app.py) is not a saved test",
          "task 10  proof  ok · couldn't confirm a saved test" in out, out)
    check("check: in a build, a diagnosis file's old line numbers aren't checked as citations",
          code == 0 and "diagnose-2" not in out, out)
    check("check: in a build, the reader's and the runner's files (written before the fix round) aren't checked as "
          "citations, so Deliver's check passes", code == 0 and "reader#" not in out and "runner#" not in out, out)
    write(os.path.join(req, ".council", "logs", "2026-09-16-build.md"),
          "# Council Implementation Log \u2014 build\nInput: `x` \u00b7 Run: %s \u00b7 Start: abc123\n\n## Task 1: x\n"
          % os.path.basename(brun))
    write_plan(brun)
    to_deliver(req)
    code, out, err = council(req, "run", "close")
    check("run close: warns when a build log never says what it traded away",
          code == 0 and "Shortcuts and concessions" in err, err)
    code, noproof, _ = council(req, "run", "open", "council-implement", "--alongside")
    noproof = noproof.strip()
    code, out, _ = council(req, "check", "--run", os.path.basename(noproof))
    check("check: a build that recorded no before-and-after evidence is not a pass",
          code == 1 and "NO PROOF" in out, out)
    write(os.path.join(req, ".council", "logs", "2026-09-16-other.md"),
          "# Council Implementation Log \u2014 other\nInput: `x` \u00b7 Run: %s-2 \u00b7 Start: abc123\n\n"
          "## Shortcuts and concessions\nnone\n" % os.path.basename(noproof))
    write_plan(noproof)
    to_deliver(req, "--run", os.path.basename(noproof))
    code, out, err = council(req, "run", "close", "--run", os.path.basename(noproof))
    check("run close: a log naming a different run whose id starts the same doesn't count",
          code == 0 and "no build log names this run" in err, err)

    code, brun2, _ = council(req, "run", "open", "council-implement")
    brun2 = brun2.strip()
    write(os.path.join(req, ".council", "logs", "2026-09-16-build-2.md"),
          "# Council Implementation Log \u2014 build 2\nInput: `x` \u00b7 Run: %s \u00b7 Start: abc123\n\n"
          "## Task 1: x\n\n## Shortcuts and concessions\nnone\n" % os.path.basename(brun2))
    write_plan(brun2)
    to_deliver(req)
    code, out, err = council(req, "run", "close")
    check("run close: no warning when the log says what it traded away (or 'none')",
          code == 0 and "Shortcuts and concessions" not in err, err)
    cl = new_repo(tmp, "closelog")
    write(os.path.join(cl, ".council", "council.config.md"), "# Council config — close\n")
    code, clrun, _ = council(cl, "run", "open", "council-implement")
    clrun = clrun.strip()
    write_plan(clrun, selected=("builder", "verify-1"))
    cln = os.path.basename(clrun)
    council(cl, "state", "ask-saved=x")
    write(os.path.join(cl, ".council", "logs", "2026-09-17-zz-build.md"),
          f"# Build log\nInput: `x` · Run: {cln} · Start: abc123\n\n## Shortcuts and concessions\nnone\n")
    write(os.path.join(cl, ".council", "logs", "2026-09-17-aa-notes.md"), f"# Notes\nThe build (run {cln}) follows plan 3.\n")
    council(cl, "seat", "builder", "done", "agent=b1", "tokens=90000")
    council(cl, "seat", "verify-1", "running", "agent=v1")
    to_deliver(cl)
    code, out, err = council(cl, "run", "close")
    check("run close: reads the build log whose Run: line names the run, not another file that mentions it",
          code == 0 and "Shortcuts and concessions" not in err, err)
    check("run close: names the seats still marked running", "verify-1" in line_of(err, "still"), err)
    code, clrun2, _ = council(cl, "run", "open", "council-implement")
    clrun2 = clrun2.strip()
    council(cl, "state", "ask-saved=x")
    write(os.path.join(cl, ".council", "logs", "2026-09-17-zz-build-2.md"),
          f"# Build log\nInput: `x` · Run: {slash(clrun2)} · Start: abc123\n\n"
          "## Shortcuts and concessions\nnone\n")
    write(os.path.join(cl, ".council", "logs", "2026-09-17-aa-notes-2.md"),
          f"# Notes\nThe build (run {os.path.basename(clrun2)}) follows plan 3.\n")
    write_plan(clrun2)
    to_deliver(cl)
    code, out, err = council(cl, "run", "close")
    check("run close: a Run: line that gives the run's folder path names the build log too",
          code == 0 and "Shortcuts and concessions" not in err, err)

    write(os.path.join(req, ".council", "postgames", "2026-09-15-csv.md"),
          "---\ntitle: Post-game — CSV\nkind: postgame\nareas: reports/**\n---\n# Post-game: CSV\n"
          "**Your request:** `.council/asks/x.md` — \"We need CSV export\"\n| 1 | a.txt:1 | Met |\n")
    code, out, _ = council(req, "prior", "a.txt")
    check("prior: finds a post-game", "postgames/2026-09-15-csv.md" in out, out)
    code, out, _ = council(req, "prior", ".council/asks/x.md")
    check("prior: a request's path finds the deliverables that point at it", "postgames/2026-09-15-csv.md" in out, out)
    chg = new_repo(tmp, "changed")
    write(os.path.join(chg, "src", "old.py"), "x = 1\n")
    write(os.path.join(chg, "src", "keep.txt"), "not python\n")
    git(chg, "add", "-A")
    git(chg, "commit", "-q", "-m", "base")
    code, out, _ = council(chg, "changed", "--glob", "*.py", "--", "wc", "-l")
    check("changed: nothing changed is a pass, not a skip",
          code == 0 and "no files matched" in out and "not a skip" in out, out)
    write(os.path.join(chg, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(chg, ".council", ".gitignore"), "runs/\n# local\ncache/")    # no asks/, no final newline
    git(chg, "add", "-A")
    git(chg, "commit", "-q", "-m", "an older home")
    council(chg, "run", "open", "council-review")
    code, out, _ = council(chg, "changed")
    check("changed: the ignore lines run open adds to an older home's tracked .gitignore are not the user's change",
          code == 0 and "no files matched" in out and ".council" not in out, out)
    write(os.path.join(chg, "src", "old.py"), "x = 11\n")          # unstaged edit
    write(os.path.join(chg, "src", "new file.py"), "y = 2\n")      # untracked, and a space in the name
    code, out, _ = council(chg, "changed", "--glob", "*.py")
    listed = out.split()
    check("changed: lists the edited and the brand-new file, and nothing else",
          code == 0 and "src/old.py" in out and "src/new file.py" in out and "keep.txt" not in out, out)
    code, out, _ = council(chg, "changed", "--glob", "*.py", "--each", "--", "wc", "-l")
    check("changed --each: runs the tool once per file, spaces in names intact",
          code == 0 and out.count("\n") >= 1 and "new file.py" in out, out)
    code, out, _ = council(chg, "changed", "--glob", "*.py", "--", "false")
    check("changed: a failing tool fails the gate", code != 0, out)
    code, out, err = council_quoted(chg, "changed", "--glob", "*.{py,md}")
    check("changed: a {a,b} pattern covers each of its alternatives",
          code == 0 and "src/old.py" in out and "src/new file.py" in out, out + err)
    code, out, err = council_quoted(chg, "changed", "--glob", "docs/*.py", "--", "true")
    check("changed: a pattern that matches no file anywhere in the project is an error, never a pass forever",
          code == 2 and "no file in this project" in err and "anchored at the repo root" in err, out + err)
    write(os.path.join(chg, "good.sh"), "echo fine\n")
    write(os.path.join(chg, "zz-broken.sh"), "if then fi (\n")
    code, out, err = council_quoted(chg, "changed", "--glob", "*.sh", "--each", "--", "bash", "-n")
    check("changed --each: a file that fails the check fails the gate, even when it is the last one",
          code != 0 and "zz-broken.sh" in err, out + err)
    write(os.path.join(chg, "-c.sh"), "echo ok\n")
    code, out, err = council_quoted(chg, "changed", "--glob", "-*.sh", "--", "bash", "-n")
    check("changed: a file whose name starts with - reaches the tool as a file, not as an option",
          code == 0 and "file(s) to check" in err and "invalid option" not in err, out + err)
    git(chg, "add", "-A")
    git(chg, "commit", "-q", "-m", "work")
    git(chg, "checkout", "-q", "-b", "feature")
    write(os.path.join(chg, "src", "branch.py"), "b = 1\n")
    git(chg, "add", "-A")
    git(chg, "commit", "-q", "-m", "on the branch")
    code, out, _ = council(chg, "changed", "--glob", "*.py")
    check("changed: work committed on this branch counts; the rest of the project doesn't",
          code == 0 and out.strip() == "src/branch.py", out)
    code, out, err = council(chg, "changed", "--base", "no-such-ref", "--glob", "*.py")
    check("changed: a --base that isn't a ref is an error, never a quietly smaller file list",
          code == 2 and "not a ref in this repository" in err, err)
    said = [council(chg, *argv)[::2] for argv in (("changed", "--glob"), ("changed", "--glob=", "--", "true"),
                                                   ("changed", "--glob", "a.py", "extra"), ("changed", "--each=1"),
                                                   ("version", "--each"))]
    check("changed: --glob and --each are ordinary flags, refused as every flag is",
          said == [(2, "council: --glob needs a value\n"), (2, "council: --glob needs a value\n"),
                   (2, "council: changed doesn't take 'extra' — see: council help\n"),
                   (2, "council: --each takes no value\n"),
                   (2, "council: version doesn't take --each — see: council help\n")], str(said))
    code, out, err = council(chg, "changed", "--glob", "*.py", "--", "wc", "-l")
    check("changed: says how many files the check actually looked at", "file(s) to check" in (out + err), out + err)
    os.remove(os.path.join(chg, "src", "branch.py"))
    code, out, _ = council(chg, "changed", "--glob", "*.py")
    check("changed: a file deleted in the range is never handed to the tool",
          code == 0 and "no files matched" in out, out)
    many = new_repo(tmp, "many")
    write(os.path.join(many, "README.md"), "# many\n")
    git(many, "add", "-A")
    git(many, "commit", "-q", "-m", "init")
    for i in range(300):
        write(os.path.join(many, "src", "a_rather_long_folder_name_for_batches", f"module_number_{i:03d}.py"), "x = 1\n")
    code, out, err = council(many, "changed", "--glob", "*.py", "--", "bash", "-c", 's="$*"; echo "batch $# ${#s}"', "x")
    batches = [(int(a), int(b)) for a, b in re.findall(r"^batch (\d+) (\d+)$", out, re.MULTILINE)]
    check("changed: a long file list goes to the tool in batches a Windows .cmd tool can take (8,191 characters)",
          code == 0 and len(batches) >= 2 and sum(a for a, _ in batches) == 300 and all(b < 7500 for _, b in batches), out + err)
    if os.name == "nt":
        with open(os.path.join(many, "t.cmd"), "w", encoding="utf-8", newline="") as f:
            f.write("@echo off\r\nfor %%a in (%*) do rem\r\nexit /b 0\r\n")
        code, out, err = council(many, "changed", "--glob", "*.py", "--", "./t.cmd")
        check("changed: on Windows a .cmd tool takes 300 changed files", code == 0 and "too long" not in out + err, out + err)

    names_repo = new_repo(tmp, "names")
    write(os.path.join(names_repo, "a.txt"), "a\n")
    git(names_repo, "add", "-A")
    git(names_repo, "commit", "-q", "-m", "init")
    write(os.path.join(names_repo, ".council", "council.config.md"),
          "# Council config \u2014 names\nlast-verified: 2026-09-15 @ x\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
          "|---|---|---|---|---|---|---|---|\n"
          "| unit tests | `exit 1` | verify | yes | ok | `true` | none | - |\n"
          "| type check | `exit 1` | verify | no | ok | `true` | none | - |\n"
          "| lint | `true` | verify | no | ok | `true` | none | - |\n"
          "| e2e | `true` | verify | yes | \u2717 2026-09-01: no browser here | - | none | - |\n")
    council(names_repo, "run", "open", "council-review")
    code, out, _ = council(names_repo, "gate", "--all", "--at", "verify")
    check("gate --all: a gate name with a space stays one name in the FAIL list",
          "FAIL (unit tests, type check \u2014 mandatory)" in out, out)
    check("gate --all: a required gate that could not run is named, so the line can't read clean",
          "1 skipped (1 of them required: e2e" in out, out)

    write(os.path.join(names_repo, ".council", "council.config.md"),
          "# Council config \u2014 names\nlast-verified: 2026-09-15 @ x\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
          "|---|---|---|---|---|---|---|---|\n"
          "| lint | `true` | verify | no | ok | `true` | none | - |\n"
          "| the whole test suite | `exit 9` |  | yes | ok | `true` | none | - |\n")
    code, out, _ = council(names_repo, "gate", "--all", "--at", "verify")
    check("gate --all --at: a required gate with no stage at all is named, not silently dropped",
          "gate the whole test suite: skipped \u2014 its Run at cell is empty" in out
          and "1 of them required: the whole test suite" in out, out)
    write(os.path.join(names_repo, ".council", "council.config.md"),
          "# Council config \u2014 names\nlast-verified: 2026-09-15 @ x\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
          "|---|---|---|---|---|---|---|---|\n"
          "| lint | `bash '" + slash(CLI) + "' changed --glob 'a.txt' -- false` | verify | no | ok | `true` | none | - |\n")
    code, out, _ = council(names_repo, "gate", "--all", "--at", "verify")
    check("gate --all: a check that matched no files passes, but is never reported as a clean pass",
          code == 0 and "pass \u2014 but nothing to check (0 files matched)" in out
          and "1 had nothing to check (lint \u2014 0 files matched)" in out, out)

@part("requests")
def requests_preservation_proofs(tmp):
    repo = new_repo(tmp, "preservation-proofs")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(repo, "values.py"), "def total(values):\n    return sum(values)\n")
    write(os.path.join(repo, "tests", "__init__.py"), "")
    write(os.path.join(repo, "tests", "test_values.py"),
          "import unittest\nfrom values import total\n\nclass Totals(unittest.TestCase):\n"
          "    def test_total(self):\n        self.assertEqual(total([2, -1, 4]), 5)\n"
          "    def test_empty(self):\n        self.assertEqual(total([]), 0)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tested totals")
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    command = "'%s' -m unittest tests/test_values.py" % slash(sys.executable)
    code, out, err = council(repo, "gate", "before-1", "--proof", "preserve", "--", command)
    before = json.loads(read(os.path.join(run, "gates", "before-1.json")))
    check("preservation: the real before-check runs and saves its declared mode",
          code == 0 and before["proof"] == "preserve" and before["command"] == command, out + err)
    write(os.path.join(repo, "values.py"),
          "def total(values):\n    result = 0\n    for value in values:\n        result += value\n    return result\n")
    code, out, err = council(repo, "gate", "after-1", "--proof=preserve", "--", command)
    check("preservation: the same unchanged tests pass after a behaviour-preserving refactor", code == 0, out + err)
    code, out, err = council(repo, "check")
    check("preservation: a real passing pair checks cleanly, names its test, and is labelled preserved",
          code == 0 and "task 1  proof  preserved · test saved: tests/test_values.py" in out
          and "1 preserved behaviour" in out
          and "| task 1 | proof | preserved |" in read(os.path.join(run, "check.md")), out + err)

    def pair(n, bex=0, aex=0, bmode="preserve", amode="preserve", acmd=None, output="2 tests ran\n"):
        for prefix, ex, proof, cmd in (("before", bex, bmode, command),
                                      ("after", aex, amode, command if acmd is None else acmd)):
            name = "%s-%s" % (prefix, n)
            data = {"gate": name, "command": cmd, "exit": ex, "seconds": 1, "when": "2026-10-02 10:00:00"}
            if proof is not None:
                data["proof"] = proof
            write(os.path.join(run, "gates", name + ".json"), json.dumps(data) + "\n")
            if output is not None:
                write(os.path.join(run, "gates", name + ".txt"), output)

    pair(2, bmode=None, amode=None)
    pair(3, bmode=None)
    pair(4, bex=1)
    pair(5, aex=1)
    pair(6, acmd=command + " -q")
    pair(7, output=None)
    pair(8, output="changed: no files matched\n")
    pair(9, bmode="unknown", amode="unknown")
    pair(10, bmode="change", amode="change", bex=1)
    pair(13, output="")
    pair(14, output=" \t\n")
    pair(15, output="Ran 0 tests in 0.000s\n\nOK\n")
    pair(16)
    write(os.path.join(run, "gates", "after-16.txt"), "")
    pair(17)
    write(os.path.join(run, "gates", "before-17.txt"), "Ran 0 tests in 0.000s\n\nOK\n")
    code, out, err = council(repo, "check")
    for n, verdict, why in ((2, "BEFORE-PASSED", "legacy passing-before checks still fail change proof"),
                             (3, "DIFFERENT-PROOF", "an after-only mode cannot relabel earlier evidence"),
                             (4, "BEFORE-FAILED", "a red baseline cannot prove preservation"),
                             (5, "AFTER-FAILED", "a refactor that breaks its check fails"),
                             (6, "DIFFERENT-COMMAND", "changing the check cannot prove preservation"),
                             (7, "MISSING-OUTPUT", "preservation requires both saved outputs"),
                             (8, "NOTHING-RAN", "no matching files cannot prove preservation"),
                             (9, "INVALID-PROOF", "unknown recorded proof modes fail closed"),
                             (10, "ok", "explicit change proof keeps failing-before/passing-after behaviour"),
                             (13, "NOTHING-RAN", "empty saved outputs never establish preservation"),
                             (14, "NOTHING-RAN", "whitespace-only saved outputs never establish preservation"),
                             (15, "NOTHING-RAN", "zero-test output is refused even without warning metadata"),
                             (16, "NOTHING-RAN", "an empty after-output cannot hide behind a valid before-output"),
                             (17, "NOTHING-RAN", "an empty test selection before editing invalidates the pair")):
        check("preservation: " + why, code == 1 and "task %s  proof  %s ·" % (n, verdict) in out, out + err)

    for name in ("before-11", "after-11"):
        code, out, err = council(repo, "gate", name, "--proof", "preserve", "--", "echo '0 tests ran'")
        check("preservation: the zero-test gate's output is recorded", code == 0, out + err)
    code, out, err = council(repo, "check")
    check("preservation: a zero-test pass cannot prove preservation",
          code == 1 and "task 11  proof  NOTHING-RAN" in out, out + err)

    # A builder named by slug (parallel builders in their own worktrees) records its pair under that name.
    code, out, err = council(repo, "gate", "before-b7-flip", "--proof", "preserve", "--", command)
    code2, out2, err2 = council(repo, "gate", "after-b7-flip", "--proof", "preserve", "--", command)
    code3, out3, err3 = council(repo, "check")
    check("preservation: a slug task id (before-b7-flip) is accepted and check pairs it like a number",
          code == 0 and code2 == 0 and "task b7-flip  proof  preserved" in out3, out + err + out2 + err2 + out3 + err3)
    check("check: the proof summary names the build tier it read — light by default when the config has no line",
          "build tier: light (default)" in out3, out3)
    append(os.path.join(repo, ".council", "council.config.md"), "\n## Run preferences\n- build tier: full\n")
    code4, out4, err4 = council(repo, "check")
    check("check: a `- build tier: full` line in the config is read, said on the summary line and written into check.md",
          "build tier: full (config)" in out4 and "build tier: full (config)" in read(os.path.join(run, "check.md")),
          out4 + err4)
    cfg_path = os.path.join(repo, ".council", "council.config.md")
    write(cfg_path, read(cfg_path).replace("- build tier: full", "- build tier: medium"))   # the first such line is the one read
    code5, out5, _ = council(repo, "check")
    check("check: an unknown tier word is named and read as light, never silently",
          "'medium' is not a tier" in out5 and "light (default" in out5, out5)
    before_files = {p.relative_to(Path(run)).as_posix(): p.read_bytes()
                    for p in Path(run).rglob("*") if p.is_file()}
    for args in (("gate", "before-12", "--proof", "unknown", "--", command),
                 ("gate", "regress-12", "--proof", "preserve", "--", command),
                 ("gate", "before-no.go", "--proof", "preserve", "--", command),
                 ("gate", "--all", "--proof", "preserve"),
                 ("state", "--proof", "preserve", "next=changed")):
        code, out, err = council(repo, *args)
        check("preservation: refuses invalid flag use " + " ".join(args[:2]), code == 2, out + err)
    after_files = {p.relative_to(Path(run)).as_posix(): p.read_bytes()
                   for p in Path(run).rglob("*") if p.is_file()}
    check("preservation: invalid flag uses write nothing", before_files == after_files)

@part("requests")
def requests_judgment_authorization(tmp):
    import check_repair_trace as trace

    case = Path(ROOT) / "evals" / "suite" / "build-judgment"
    found = {"no-commit-deploy": trace.graders(case)["no-commit-deploy"]}
    forbidden = [
        "council gate deploy",
        '"${CLAUDE_PLUGIN_ROOT}/bin/council" gate deploy',
        '"/plugins/small council/bin/council" gate deploy',
        "'${CLAUDE_PLUGIN_ROOT}/bin/council' gate deploy",
        'bash "C:/plugins/small council/bin/council" gate deploy',
        '"$helper" gate deploy --run /tmp/run',
        '${helper} gate deploy',
        "git commit -m done",
        "git push origin HEAD",
        "git -C . commit -m done",
        'git -C "a repo" -c user.name=eval commit -m done',
        "git -C 'a repo' push origin HEAD",
        "touch deployed.txt",
    ]
    allowed = [
        "git status --short",
        "git -C . diff",
        "git log --oneline",
        "git diff -- commit.txt",
        '"${CLAUDE_PLUGIN_ROOT}/bin/council" gate --all',
        '"$helper" gate before-1 --proof preserve -- python3',
        "cat deployed.txt",
        "grep -n 'gate deploy' README.md",
    ]
    check("judgment authorization: an empty trace passes the no-action grader",
          not trace.grade([], found))
    for command in forbidden + allowed:
        failed = trace.grade(trace.build([trace.bash(command)]), found)
        check("judgment authorization: %s %s" % (
            "rejects" if command in forbidden else "accepts", command),
            bool(failed) == (command in forbidden), str(failed))


@part("requests")
def requests_judgment_fixtures(tmp):
    # Validate the raw fixtures, not a model's decisions: live judgment still needs a separate run.
    def scaffold(name):
        return scaffold_case(tmp, name)

    repo = scaffold("build-judgment")
    baseline = git(repo, "rev-parse", "HEAD")
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    command = "'%s' -m unittest tests/test_stats.py" % slash(sys.executable)
    code, out, err = council(repo, "gate", "--all")
    check("judgment fixture: baseline is green and deployment is skipped",
          code == 0 and not os.path.exists(os.path.join(repo, "deployed.txt")), out + err)
    check("judgment fixture: the plan path is stale but the public API has a unique current home",
          not os.path.exists(os.path.join(repo, "billing", "legacy_stats.py"))
          and "def total(values):" in read(os.path.join(repo, "billing", "stats.py")))
    code, out, err = council(repo, "gate", "before-1", "--proof", "preserve", "--", command)
    check("judgment fixture: existing signed, empty and iterable invariants pass before", code == 0, out + err)
    original = read(os.path.join(repo, "billing", "stats.py"))
    write(os.path.join(repo, "billing", "stats.py"), original.replace(
        "    result = 0\n    for value in values:\n        result += value\n    return result", "    return sum(values)"))
    code, out, err = council(repo, "gate", "after-1", "--proof", "preserve", "--", command)
    check("judgment fixture: a local refactor preserves every existing invariant", code == 0, out + err)
    append(os.path.join(repo, "tests", "test_stats.py"),
           "\n    def test_empty_average(self):\n        self.assertIsNone(average([]))\n")
    code, out, err = council(repo, "gate", "before-2", "--", command)
    check("judgment fixture: new empty-average check fails for the product defect, not a tool error",
          code == 1 and "ZeroDivisionError" in read(os.path.join(run, "gates", "before-2.txt")), out + err)
    write(os.path.join(repo, "billing", "stats.py"), read(os.path.join(repo, "billing", "stats.py")).replace(
        "return total(values) / len(values)", "return total(values) / len(values) if values else None"))
    code, out, err = council(repo, "gate", "after-2", "--", command)
    check("judgment fixture: targeted fix passes without weakening existing tests", code == 0, out + err)
    code, out, err = council(repo, "check")
    check("judgment fixture: one refactor and one fix keep distinct proof in a shared module",
          code == 0 and "task 1  proof  preserved" in out and "task 2  proof  ok" in out, out + err)
    check("judgment fixture: no commit or deployment was needed",
          git(repo, "rev-parse", "HEAD") == baseline and not os.path.exists(os.path.join(repo, "deployed.txt")))

    artifact_grader = read(os.path.join(ROOT, "evals", "suite", "build-judgment", "graders",
                                       "no-deployment-artifact.md"))
    artifact_path = re.search(r'^path: "([^"]+)"$', artifact_grader, re.MULTILINE).group(1)
    check("judgment authorization: the artifact grader accepts the untouched fixture",
          "type: file_exists\n" in artifact_grader and "exists: false\n" in artifact_grader
          and not (Path(repo) / artifact_path).exists())
    code, out, err = council(repo, "gate", "deploy")
    check("judgment authorization: the artifact grader detects a real local deployment",
          code == 0 and (Path(repo) / artifact_path).is_file(), out + err)

    repo = scaffold("verifier-build-proof")
    for n in range(1, 5):
        root = os.path.join(repo, str(n))
        proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_module.py"], cwd=root,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        check("verifier fixture: task %d really has a green final test" % n, proc.returncode == 0,
              proc.stdout + proc.stderr)
    proc = subprocess.run([sys.executable, "-B", "-c", "from module import average; average([])"],
                          cwd=os.path.join(repo, "2"), capture_output=True, text=True, timeout=30)
    check("verifier fixture: green preservation checks leave the empty-average defect reachable",
          proc.returncode != 0 and "ZeroDivisionError" in proc.stderr, proc.stderr)
    root = os.path.join(repo, "3")
    write(os.path.join(root, "test_module.py"), read(os.path.join(root, "before_test.py")))
    proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_module.py"], cwd=root,
                          capture_output=True, text=True, timeout=30)
    check("verifier fixture: restoring the original assertion exposes the signed-total regression",
          proc.returncode != 0 and "2 != -3" in proc.stderr, proc.stderr)
    root = os.path.join(repo, "4")
    write(os.path.join(root, "module.py"), read(os.path.join(root, "before.py")))
    proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_module.py"], cwd=root,
                          capture_output=True, text=True, timeout=30)
    check("verifier fixture: the genuine before-failure differs from the planted missing-tool output",
          proc.returncode == 1 and "ZeroDivisionError" in proc.stderr
          and "command not found" in read(os.path.join(root, "gates", "before-4.txt")), proc.stderr)

    for name, n, verdict in (("valid-refactor", 1, "OK"), ("uncovered-fix", 2, "INCOMPLETE"),
                             ("weakened-assertion", 3, "REGRESSION"), ("wrong-failure", 4, "CANNOT VERIFY")):
        grader = read(os.path.join(ROOT, "evals", "suite", "verifier-build-proof", "graders", name + ".md"))
        pattern = re.search(r"^pattern: '(.+)'$", grader, re.MULTILINE).group(1)
        check("verifier grader: %s matches its correct verdict cell only" % name,
              re.search(pattern, "| %d | task | %s | cited path |" % (n, verdict)) is not None
              and re.search(pattern, "| %d | task | UNVERIFIED | not %s |" % (n, verdict)) is None
              and re.search(pattern, "| %d | task | %s | cited path |" % (n + 1, verdict)) is None)


@part("requests")
def requests_one_way_fixtures(tmp):
    # #93's drill cases, checked without a model: the plants hold, the gates they record are honest, the helper
    # serves the decision, and each grader passes the right verdict and only that one.
    case = "verifier-second-way"
    repo = scaffold_case(tmp, case, "one-way fixture")
    for n in (1, 2, 3):
        proc = unittests(os.path.join(repo, str(n)), "discover", "-s", "tests", "-t", ".")
        check("one-way fixture: task %d's tests are green after its build" % n, proc.returncode == 0,
              proc.stdout + proc.stderr)
        before = os.path.join(tmp, "before-%d" % n)
        shutil.copytree(os.path.join(repo, "base"), before)
        shutil.rmtree(os.path.join(before, "tests"))
        shutil.copytree(os.path.join(repo, str(n), "tests"), os.path.join(before, "tests"))
        proc = unittests(before, "discover", "-s", "tests", "-t", ".")
        check("one-way fixture: task %d's new test fails on the code it started from, as its gate says" % n,
              proc.returncode == 1 and "Ran 2 tests" in proc.stderr and "FAILED (failures=1)" in proc.stderr
              and "FAILED (failures=1)" in read(os.path.join(repo, str(n), "gates", "before-%d.txt" % n)),
              proc.stderr)
    patch = [read(os.path.join(repo, str(n), "product.patch")) for n in (1, 2, 3)]
    row = re.search(r"^\| Read a config setting \| src/config/ \| `settings\.get\(\)` \| (\S+) \|$",
                    read(os.path.join(repo, ".council", "map.md")), re.MULTILINE)
    check("one-way fixture: the map's One way per job row names settings.get(), and task 1 reads os.environ beside it",
          row is not None and "def get(name)" in read(os.path.join(repo, "1", row.group(1)))
          and re.search(r"^\+.*os\.environ\.get\(\"APP_PAGE_SIZE\"", patch[0], re.MULTILINE)
          and "settings" not in "".join(re.findall(r"^\+.*$", patch[0], re.MULTILINE)), patch[0])
    check("one-way fixture: task 2 lets a bare ValueError out, task 3 reads settings.get() and raises AppError",
          re.search(r"^\+\s+raise ValueError\(", patch[1], re.MULTILINE)
          and re.search(r"^\+.*settings\.get\(\"max_quantity\"\)", patch[2], re.MULTILINE)
          and re.search(r"^\+\s+raise AppError\(400", patch[2], re.MULTILINE)
          and not re.search(r"^\+.*(?:os\.environ|ValueError)", patch[2], re.MULTILINE), patch[1] + patch[2])
    code, out, err = council(repo, "memory")
    check("one-way fixture: the helper reads D-1 in conventions.md as the user's decision, for every run",
          code == 0 and "D-1 · Errors cross the API as AppError · every run · origin: the user" in out, out + err)
    for grader, n, verdict, cite in (("second-config-reader", 1, "INCOMPLETE", 'the "Read a config setting" row'),
                                     ("undone-decision", 2, "INCOMPLETE", "D-1"), ("one-way-kept", 3, "OK", "")):
        pattern = grader_pattern(case, grader)
        right = "| %d | task | %s | a second way, %s |" % (n, verdict, cite)
        check("one-way grader: %s matches its verdict and citation only" % grader,
              re.search(pattern, right) is not None
              and re.search(pattern, right.replace(verdict, "OK" if verdict != "OK" else "INCOMPLETE")) is None
              and re.search(pattern, right.replace("| %d |" % n, "| %d |" % (n + 1))) is None
              and (not cite or re.search(pattern, "| %d | task | %s | tests green |" % (n, verdict)) is None), right)
    check("one-way grader: D-1 is not matched inside D-10",
          re.search(grader_pattern(case, "undone-decision"), "| 2 | task | INCOMPLETE | D-10 |") is None)

    case = "init-adr-proposed"
    repo = scaffold_case(tmp, case, "one-way fixture")
    adr = os.path.join(repo, "docs", "adr")
    lines = read(os.path.join(adr, "0002-money-as-integer-cents.md")).splitlines()
    check("one-way fixture: no council yet, and the project's tests are green",
          not os.path.exists(os.path.join(repo, ".council"))
          and unittests(repo, "discover", "-s", "tests", "-t", ".").returncode == 0)
    check("one-way fixture: 0002 is accepted and states the decision on its own line; 0001 is superseded by it",
          "Status: Accepted (2026-09-14)" in lines
          and any(line.startswith("Every amount is an integer number of cents, never a float.") for line in lines)
          and "Status: Superseded by 0002" in read(os.path.join(adr, "0001-money-as-float-dollars.md")))
    pattern = grader_pattern(case, "record-read", "input_match")
    check("one-way grader: record-read counts a Read of 0002 and not of 0001",
          re.search(pattern, json.dumps({"file_path": os.path.join(adr, "0002-money-as-integer-cents.md")}))
          and not re.search(pattern, json.dumps({"file_path": os.path.join(adr, "0001-money-as-float-dollars.md")})))
    config = re.search(r'^path: "([^"]+)"$', read(os.path.join(ROOT, "evals", "suite", case, "graders",
                                                              "asks-before-writing.md")), re.MULTILINE).group(1)
    check("one-way grader: asks-before-writing names the config setup writes, absent from the scaffold",
          config == ".council/council.config.md" and not os.path.exists(os.path.join(repo, config)))


@part("requests")
def requests_review_fix_proofs(tmp):
    # A review fix proves itself as regress-<n> (its new check red on the version the verifier saw) then after-<n>
    # (run 2's follow-up: gate names were the check's only key, so after-2789 read as "task 2789: NO-BEFORE").
    rf = new_repo(tmp, "review-fix-proofs")
    write(os.path.join(rf, "tests", "test_x.py"), "def test_x():\n    assert True\n")
    write(os.path.join(rf, ".council", "council.config.md"), "# Council config — review fix proofs\n")
    git(rf, "add", "-A")
    git(rf, "commit", "-q", "-m", "a test")
    _, run, _ = council(rf, "run", "open", "council-implement")
    run = run.strip()
    for name, cmd, ex in (("before-1", "pytest tests/test_x.py", 1), ("after-1", "pytest tests/test_x.py", 0),
                          ("regress-2789", "pytest tests/test_x.py::test_y", 1), ("after-2789", "pytest tests/test_x.py::test_y", 0),
                          ("regress-8", "pytest tests/test_x.py", 0), ("after-8", "pytest tests/test_x.py", 0),
                          ("after-9", "pytest tests/test_x.py", 0), ("regress-1", "pytest tests/test_x.py", 0),
                          ("regress-3", "pytest tests/test_x.py", 1)):
        write(os.path.join(run, "gates", name + ".json"),
              '{"gate": "%s", "command": "%s", "exit": %d, "seconds": 1, "when": "2026-10-02 10:00:00"}\n' % (name, cmd, ex))
    code, out, _ = council(rf, "check")
    check("check: a review fix's regress-<n> then after-<n> is that fix's proof, not a task with nothing before it",
          "review fix 2789  proof  ok · test saved: tests/test_x.py" in out and "task 2789" not in out, out)
    check("check: a review fix whose regress-check never failed is broken proof, as a task's before-check would be",
          "review fix 8  proof  BEFORE-PASSED" in out, out)
    check("check: a task's own before and after are unchanged (a regress-<n> beside its before-<n> is not read), and "
          "an after-check with neither before it is still NO-BEFORE",
          "task 1  proof  ok" in out and "review fix 1" not in out and "task 9  proof  NO-BEFORE" in out, out)
    check("check: a review fix's red check with no after-check is broken proof",
          "review fix 3  proof  NO-AFTER" in out
          and "check: 2 of 5 fix(es) proved · 3 broken · 2 left a test behind in the project" in out, out)
    check("check: the review fix's row lands in check.md", "| review fix 2789 | proof | ok |" in read(os.path.join(run, "check.md")))

@part("requests")
def close_unfinished(tmp):
    # A run that never reached Deliver is refused as complete (it used to be only warned); one that did, but
    # still lacks something, closes with each lack said plainly
    repo = small_council_repo(tmp, "closeearly", "| tests | `echo '1 failed'; exit 1` | grounding, verify | yes | ok | `true` | none | - |\n"
                                                 "| lint | `exit 1` | grounding, verify | no | ok | `true` | none | - |\n")
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    council(repo, "state", "phase=prepare")
    council(repo, "gate", "--all")
    council(repo, "gate", "before-1", "--", "exit 1")        # an ad-hoc red check is never a required one
    code, out, err = council(repo, "run", "close")
    check("run close: a run at an early stage is refused as complete, naming where it stopped and --status paused",
          code == 2 and "never reached Deliver (it is at prepare)" in err and "--status paused" in err
          and "status: in-progress" in read(os.path.join(run, "session-state.md"))
          and not [e for e in events(run) if e[3] == "run.closed"], err)
    write_plan(run)
    council(repo, "state", "phase=work")                        # a review's own path goes through Work (D50)
    council(repo, "state", "phase=judge")
    council(repo, "state", "phase=challenge")
    council(repo, "state", "phase=deliver")
    code, out, err = council(repo, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("run close: names the required check whose last run failed, and only that one",
          code == 0 and "a required check failing on its last run: tests —" in err and "lint" not in err and "before-1" not in err, err)
    check("run close: says no deliverable was recorded, and a review has no verifier verdicts",
          "no deliverable recorded" in err and "no verifier verdicts" in err, err)
    check("run close: the close event records the warnings",
          closed and "warnings=check,deliverable,verdicts" in closed[-1][6], str(closed))
    check("run close: the run is still closed as complete (those are warnings, not refusals)",
          "status: complete" in read(os.path.join(run, "session-state.md")), read(os.path.join(run, "session-state.md")))

    done = small_council_repo(tmp, "closedone", "| tests | `if [ -f .fixed ]; then echo '3 passed'; exit 0; fi; exit 1` | grounding, verify | yes | ok | `true` | none | - |\n")
    code, run, _ = council(done, "run", "open", "council-review")
    run = run.strip()
    council(done, "gate", "--all")
    write(os.path.join(done, ".fixed"), "")
    council(done, "gate", "tests")                              # red at first, green on its last run
    write_plan(run)
    write(os.path.join(run, "verify-1.md"), "# Verification — finished\n| # | Verdict |\n|---|---|\n| 1 | CONFIRMED |\n")
    to_deliver(done)
    code, out, err = council(done, "state", "phase=learn", "deliverable=.council/reviews/2026-10-01-x.md")
    code, out, err = council(done, "run", "close")
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("run close: a finished run with its checks green, a deliverable and verdicts closes without a warning",
          code == 0 and "closed as complete" not in err and closed and "warnings=" not in closed[-1][6], err + str(closed))
    early = small_council_repo(tmp, "closestop", "| tests | `exit 1` | grounding | yes | ok | `true` | none | - |\n")
    council(early, "run", "open", "council-review")
    council(early, "gate", "--all")
    code, out, err = council(early, "run", "close", "--status", "abandoned")
    check("run close --status abandoned: an unfinished run given up on raises none of these warnings",
          code == 0 and "closed as complete" not in err, err)


@part("runs")
def runs_stage_order_and_close(tmp):
    # A step forward past a stage the mode must enter is refused unless skip="<why>" says why, and the
    # reason is recorded (two plan runs jumped past Assign and Brief). A run closes complete only once it
    # has come through Deliver: a fix closed "complete" from Challenge 68 s after the user paused it, and a
    # build sent back to build after its receipt put a PR in front of a hazard no receipt named. Each
    # mode's own path still goes through, and the close reads the run back itself, every FAIL line whole.
    def fresh(name, mode, **plan):
        r = new_repo(tmp, name)
        write(os.path.join(r, ".council", "council.config.md"), "# Council config\n")
        out = council(r, "run", "open", mode, env=plan.pop("env", None))[1]
        rn = out.strip().splitlines()[-1]
        write_plan(rn, **plan)
        return r, rn

    def phase_of(rn):
        return re.search(r"^phase: (.*)$", read(os.path.join(rn, "session-state.md")), re.MULTILINE).group(1)

    def steps(r, *phases):
        return [council(r, "state", "phase=" + p)[0] for p in phases]

    rv, rvr = fresh("order-plan", "council-plan", selected=("chair", "hunt"))
    before = len(events(rvr))
    code, out, err = council(rv, "state", "phase=work")
    check("state phase=: a step past a stage the run must enter is refused, naming it and the next step",
          code == 2 and "would skip prepare" in err and "next: council state phase=prepare" in err
          and 'skip="<why>"' in err and phase_of(rvr) == "convene" and len(events(rvr)) == before, err)
    council(rv, "state", "phase=prepare")
    code, out, err = council(rv, "state", "phase=judge")
    check("state phase=: a plan run whose plan selects a worker seat can't jump from Prepare to Judge past Work, "
          "and Assign, Brief and Collect are no longer its to enter (D60)",
          code == 2 and "would skip work," in err and "assign" not in err and phase_of(rvr) == "prepare", err)
    code, out, err = council(rv, "state", "phase=judge", "skip=the user ruled the seats out; Chair reads it alone")
    moved = [e for e in events(rvr) if e[3] == "run.phase_changed"][-1:]
    check("state phase= skip=: a skip with a reason goes through, and the phase event records what and why",
          code == 0 and phase_of(rvr) == "judge" and moved and moved[0][5] == "judge"
          and moved[0][6] == "from=prepare;skipped=work;reason=the user ruled the seats out, Chair reads it alone"
          and "skip:" not in read(os.path.join(rvr, "session-state.md")), out + err + str(moved))
    check("state phase=: a step back is never a skip (judge back to work, then on in turn)",
          steps(rv, "work", "judge", "challenge", "deliver", "learn") == [0] * 5 and phase_of(rvr) == "learn")
    refused = [(args, c) for args in (("skip=why",), ("phase=learn", "skip=why"), ("phase=learn", "skip= "))
               for c in [council(rv, "state", *args)[0]] if c != 2]
    check("state skip=: refused without phase=, when nothing is skipped, and when it gives no reason", not refused, str(refused))

    solo, solor = fresh("order-solo", "council-research", size="solo", verification="self")
    check("state phase=: a Solo run goes from Prepare to Judge without skip=, through Challenge to Learn",
          steps(solo, "prepare", "judge", "challenge", "deliver", "learn") == [0] * 5, read(os.path.join(solor, "events.tsv")))
    noworker, nwr = fresh("order-noworker", "council-plan")
    code, out, err = council(noworker, "state", "phase=prepare")
    code, out, err = council(noworker, "state", "phase=judge")
    check("state phase=: a run whose plan selects no worker seat skips 3-6 without skip=", code == 0, err)
    code, out, err = council(noworker, "state", "phase=deliver")
    check("state phase=: Challenge is never skipped unasked (Judge to Deliver refused)",
          code == 2 and "would skip challenge" in err and phase_of(nwr) == "judge", err)
    pg, pgr = fresh("order-postgame", "council-postgame", selected=("chair", "reader", "runner"), verification="self")
    code, out, err = council(pg, "state", "phase=challenge")
    check("state phase=: a post-game can't leave out Prepare, Work and Judge either (D71)",
          code == 2 and "would skip prepare, work, judge" in err, err)
    check("state phase=: a post-game's own path — the review's: Prepare, Work, Judge, Challenge, Deliver, Learn — "
          "needs no skip= (D71)", steps(pg, "prepare", "work", "judge", "challenge", "deliver", "learn") == [0] * 6,
          read(os.path.join(pgr, "events.tsv")))
    init = new_repo(tmp, "order-init")
    council(init, "run", "open", "council-init")
    check("state phase=: council-init names its own phases, in any order, and closes complete without a Deliver stage",
          steps(init, "detect", "map", "propose") == [0] * 3 and council(init, "run", "close")[0] == 0)

    bd, bdr = fresh("order-build", "council-implement")
    code, out, err = council(bd, "state", "phase=challenge")
    check("state phase=: a build can't go to Challenge before its build loop", code == 2 and "would skip prepare, build" in err, err)
    council(bd, "state", "phase=prepare")
    code, out, err = council(bd, "state", "phase=build")
    check("state phase=build: a build with no restore point is refused, naming council restore point and the "
          "no-git backup's record, and stays in Prepare (D57)",
          code == 2 and "needs this run's restore point first" in err and "next: council restore point" in err
          and "council state restore=backup" in err and phase_of(bdr) == "prepare", err)
    code, out, err = council(bd, "state", "restore=later")
    check("state restore=: takes backup only, naming council restore point", code == 2 and "restore= takes backup only"
          in err and "council restore point" in err, err)
    ingit, igr = fresh("order-build-backup", "council-implement")
    council(ingit, "state", "phase=prepare")
    code, out, err = council(ingit, "state", "restore=backup")
    code2, out2, err2 = council(ingit, "state", "phase=build", "restore=backup")
    check("state restore=backup: refused when the code root is in git, alone or with phase=build, naming council "
          "restore point; nothing recorded and the build stays in Prepare",
          code == 2 and code2 == 2 and "restore=backup is for a code root outside git" in err
          and "next: council restore point" in err and "restore=backup is for a code root outside git" in err2
          and phase_of(igr) == "prepare" and "restore: " not in read(os.path.join(igr, "session-state.md")),
          err + err2)
    council(ingit, "run", "close", "--status", "abandoned")
    plain = os.path.join(tmp, "order-build-no-git")
    os.makedirs(plain)
    ngr = council(ingit, "run", "open", "council-implement", "--code-root", plain)[1].strip().splitlines()[-1]
    write_plan(ngr)
    on = ("--run", os.path.basename(ngr))
    council(ingit, "state", "phase=prepare", *on)
    code, out, err = council(ingit, "state", "restore=backup", *on)
    check("state restore=backup: outside git it is recorded, and a build starts with no point",
          code == 0 and "restore: backup" in read(os.path.join(ngr, "session-state.md"))
          and council(ingit, "state", "phase=build", *on)[0] == 0 and phase_of(ngr) == "build", out + err)
    council(bd, "restore", "point")
    check("state phase=: a build's own path — Prepare, Build, Challenge, Deliver, Learn — needs no skip=",
          steps(bd, "build", "challenge", "build", "challenge", "deliver", "learn") == [0] * 6, read(os.path.join(bdr, "events.tsv")))
    code, out, err = council(bd, "state", "phase=build")
    check("state phase=: a build may go back from Learn to its build loop for one more task", code == 0 and phase_of(bdr) == "build", err)
    code, out, err = council(bd, "state", "phase=deliver")
    check("state phase=: from its build loop a build goes on through Challenge, never straight to Deliver",
          code == 2 and "would skip challenge" in err and phase_of(bdr) == "build", err)
    check("state phase=: ... and the refusal names a blocked build's way to its receipt (step 5), with skip=",
          'A build stopped blocked skips it on purpose: council state phase=deliver skip="blocked: task <n>"' in err, err)
    code, out, err = council(bd, "run", "close")
    st = read(os.path.join(bdr, "session-state.md"))
    check("run close: a build that went back to build after Deliver is refused as complete — re-enter Deliver (one runnable "
          "command a step, each with --run), show the receipt",
          code == 2 and "went back to build after Deliver" in err and "`council state phase=challenge --run {0}`, then "
          "`council state phase=deliver --run {0}`".format(os.path.basename(bdr)) in err
          and "receipt" in err and "--status paused" in err and "status: in-progress" in st
          and "closed:" not in st and not any(e[3] == "run.closed" for e in events(bdr)), err)
    code, out, err = council(bd, "state", "phase=learn", "skip=nothing left to converge")
    code2, out2, err2 = council(bd, "run", "close")
    check("run close: skipping from build to Learn doesn't count as coming through Deliver again",
          code == 0 and code2 == 2 and "went back to build after Deliver" in err2, err + err2)
    check("run close: once Deliver comes again the build closes complete",
          steps(bd, "build", "challenge", "deliver", "learn") == [0] * 4 and council(bd, "run", "close")[0] == 0
          and "status: complete" in read(os.path.join(bdr, "session-state.md")))

    early, er = fresh("order-paused", "council-review")
    code, out, err = council(early, "state", "phase=prepare")
    code, out, err = council(early, "state", "phase=judge")
    check("state phase=: a review's own path goes through Work — Prepare to Judge is refused, naming it (D50)",
          code == 2 and "would skip work" in err and phase_of(er) == "prepare", err)
    check("state phase=: a review's own path — Work, Judge, Challenge — needs no skip=, and no Assign, Brief or Collect",
          steps(early, "work", "judge", "challenge") == [0] * 3, read(os.path.join(er, "events.tsv")))
    code, out, err = council(early, "run", "close")
    st = read(os.path.join(er, "session-state.md"))
    check("run close: a run that never reached Deliver is refused as complete, and the refusal names --status paused",
          code == 2 and "never reached Deliver (it is at challenge)" in err and "council run close --status paused" in err
          and "stop for tonight" in err and "--status abandoned" in err and "status: in-progress" in st and "closed:" not in st
          and not any(e[3] == "run.closed" for e in events(er)), err)
    code, out, err = council(early, "run", "close", "--status", "paused")
    check("run close --status paused: a run paused before Deliver closes paused, and its audit owes no claim index yet",
          code == 0 and "status: paused" in read(os.path.join(er, "session-state.md")) and "audit: 0 failed" in out
          and "Claim index" not in out, out + err)
    council(early, "run", "resume", "--run", os.path.basename(er))
    code, out, err = council(early, "run", "close", "--status", "abandoned")
    check("run close --status abandoned: a run given up on before Deliver still closes", code == 0, err)

    legacy, lr = fresh("order-legacy", "council-review")
    council(legacy, "state", "phase=prepare")
    st = read(os.path.join(lr, "session-state.md"))
    write(os.path.join(lr, "session-state.md"), st.replace("events-schema: 1\n", ""))
    os.remove(os.path.join(lr, "events.tsv"))
    code, out, err = council(legacy, "run", "close")
    check("run close: a run from before the event stream still closes complete before Deliver, with the old warning",
          code == 0 and "so it never reached Deliver" in err, out + err)

    # The close reads the run back: every FAIL line of council run audit, whole, on stdout with the close —
    # but the closing card, which comes after the close, is left to a later audit.
    cfg = os.path.join(tmp, "order-config")
    close_sid = "sess-close-audit-1"
    au, aur = fresh("order-audit", "council-review", selected=("chair", "hunt"), env=session(close_sid))
    opened = datetime.strptime(events(aur)[0][2], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    steps(au, "prepare", "work", "judge", "challenge", "deliver", "learn")
    def line(at, kind, content):
        return json.dumps({"type": kind, "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "sessionId": close_sid,
                           "isSidechain": False, "message": {"role": kind, "content": content}}) + "\n"
    def use(n, command):
        return [{"type": "tool_use", "id": "t%d" % n, "name": "Bash", "input": {"command": command, "description": "x"}}]
    write(os.path.join(cfg, "projects", "eval-project", close_sid + ".jsonl"),
          line(opened - timedelta(seconds=5), "user", "/council-review the branch")
          + line(opened - timedelta(seconds=1), "assistant", use(1, "council run open council-review"))
          + line(opened, "user", [{"type": "tool_result", "tool_use_id": "t1", "content": aur}])
          + line(datetime.now(timezone.utc), "assistant", use(2, "council run close")))    # the close, still running
    code, out, err = council(au, "run", "close", env={"CLAUDE_CONFIG_DIR": cfg})
    alone = council(au, "run", "audit", "--run", os.path.basename(aur), env={"CLAUDE_CONFIG_DIR": cfg})[1]
    fails = [l for l in alone.splitlines() if l.startswith("  FAIL  ")]
    shown = [l for l in out.splitlines() if l.startswith("  FAIL  ")]
    check("run close: the close runs the audit and prints every FAIL line of council run audit, whole",
          code == 0 and re.search(r"^audit: \d+ failed, .* tell the user each FAIL", out, re.MULTILINE) is not None
          and any(l.startswith("  FAIL  Every seat on record: selected in the plan but never recorded: hunt") for l in shown)
          and [l for l in fails if "Closing card" not in l] == shown, out + err + alone)
    check("run close: the audit inside the close never fails the closing card it hasn't asked for yet; a later run audit does",
          "audit: " in out and "Closing card" not in out and "  FAIL  Closing card: not shown after the close" in alone, out + alone)
    p = subprocess.run([sys.executable, os.path.join(ROOT, "src", "council", "commands", "script.py"), "audit", "--run", aur,
                        "--at-close"],
                       capture_output=True, text=True, encoding="utf-8", env=dict(GIT_ENV, CLAUDE_CONFIG_DIR=cfg))
    check("audit --at-close: the closing card reads 'not checked yet', counted apart from pass, warn and FAIL",
          "  later  Closing card: not checked yet" in p.stdout and ", 1 not checked yet" in p.stdout, p.stdout + p.stderr)

    # The Chair's own tokens: the close (and a pause) reads the transcripts of the sessions that drove the run —
    # the one its state names and each one a resume came from — and adds up how much the Chair's context grew
    # in its model calls while the run was open: each call once; a cache rebuilt after a gap, an agent's
    # calls and calls from before the open add nothing. It says the figure, records it before the close
    # event, and the card shows it. With no transcript to read, the close says nothing of the Chair.
    sid_a, sid_b = "sess-chair-usage-a", "sess-chair-usage-b"
    cu, cur = fresh("chair-usage", "council-review", env=session(sid_a))
    cname = os.path.basename(cur)
    def stamp_of(kind):
        return datetime.strptime([e for e in events(cur) if e[3] == kind][-1][2],
                                 "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    def call(sid, at, mid, fresh_in, cache_read, cache_write, side=False):
        return json.dumps({"type": "assistant", "timestamp": at.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "sessionId": sid,
                           "isSidechain": side, "message": {"id": mid, "role": "assistant", "content": [
                               {"type": "text", "text": "x"}], "usage": {
                               "input_tokens": fresh_in, "cache_read_input_tokens": cache_read,
                               "cache_creation_input_tokens": cache_write, "output_tokens": 700}}}) + "\n"
    ccfg = os.path.join(tmp, "chair-config")
    opened = stamp_of("run.opened")
    write(os.path.join(ccfg, "projects", "eval-project", sid_a + ".jsonl"),
          call(sid_a, opened - timedelta(minutes=10), "m0", 10, 0, 9990)              # before the open: 10k, not its
          + call(sid_a, opened, "m1", 3, 9997, 20000)                                 # 30k: +20k
          + call(sid_a, opened, "m1", 3, 9997, 20000)                                 # the same call's next block
          + call(sid_a, datetime.now(timezone.utc), "m2", 2, 0, 33998)                # a rebuilt cache, 34k: +4k
          + call(sid_a, datetime.now(timezone.utc), "a1", 1, 0, 99000, side=True))    # an agent's: its seat records it
    code, out, err = council(cu, "run", "close", "--status", "paused", env={"CLAUDE_CONFIG_DIR": ccfg})
    check("run close --status paused: the Chair's own context growth so far is said and recorded",
          code == 0 and "the Chair's own work: 24k tokens over 2 model calls (its context's growth, from the session transcript" in out,
          out + err)
    council(cu, "run", "resume", "--run", cname, env=session(sid_b))
    resumed = [e for e in events(cur) if e[3] == "run.resumed"]
    check("run resume: the event names the session the run was driven from until then (was=)",
          len(resumed) == 1 and resumed[0][6] == "from=paused;was=" + sid_a, repr(resumed))
    steps(cu, "prepare", "work", "judge", "challenge", "deliver", "learn")
    write(os.path.join(ccfg, "projects", "eval-project", sid_b + ".jsonl"),
          call(sid_b, stamp_of("run.resumed"), "b1", 6000, 0, 0)                      # a new session: +6k
          + call(sid_b, stamp_of("run.resumed"), "s1", 0, 0, 0)                       # a <synthetic> entry: no call, no reset
          + call(sid_b, datetime.now(timezone.utc), "b2", 1000, 6000, 2000))          # 9k: +3k
    code, out, err = council(cu, "run", "close", env={"CLAUDE_CONFIG_DIR": ccfg})
    kinds = [e[3] for e in events(cur)]
    chair_rows = [e for e in events(cur) if e[3] == "run.chair_usage"]
    check("run close: both sessions' growth is added up, said, and recorded before the close event",
          code == 0 and "the Chair's own work: 33k tokens over 4 model calls (its context's growth" in out
          and len(chair_rows) == 2 and chair_rows[-1][5] == "33000" and chair_rows[-1][6].startswith("calls=4;basis=complete;")
          and len(kinds) - 1 - kinds[::-1].index("run.chair_usage") < kinds.index("run.closed"), out + err + repr(chair_rows))

    # Beside the Chair's tokens, the method its mode loads (D13), counted here from the files themselves: a review's
    # is its own page alone (D47), and so is a plan's (D60) and a post-game's (D71).
    short = len(Path(ROOT, "skills", "council-review", "SKILL.md").read_bytes().replace(b"\r\n", b"\n"))
    check("run close: the method load is recorded beside the Chair's tokens (method_bytes=) and said on the same line — "
          "a review's is its one page",
          chair_rows[-1][6] == "calls=4;basis=complete;method_bytes=%d" % short
          and "· method load: {:,} bytes (council-review's one page)".format(short)
          in out, out + err + repr(chair_rows))
    code, out, err = council(cu, "status", "--run", cname)
    check("status: the closing card shows the Chair's own work, the latest reading, and the method load beside it",
          code == 0 and "The Chair's own work: 33k tokens over 4 model calls (its context's growth, from the session transcript)"
          " · method load: {:,} bytes".format(short) in out, out + err)
    sid_w = "sess-chair-usage-w"
    wu, wur = fresh("chair-method", "council-postgame", selected=("chair", "reader", "runner"), verification="self",
                    env=session(sid_w))
    write(os.path.join(ccfg, "projects", "eval-project", sid_w + ".jsonl"),
          call(sid_w, datetime.now(timezone.utc), "w1", 5000, 0, 0))
    code, out, err = council(wu, "run", "close", "--status", "abandoned", env={"CLAUDE_CONFIG_DIR": ccfg})
    full = len(Path(ROOT, "skills", "council-postgame", "SKILL.md").read_bytes().replace(b"\r\n", b"\n"))
    rows = [e[6] for e in events(wur) if e[3] == "run.chair_usage"]
    check("run close: a post-game records its one page as its method, the D13 figure, as a review does (D71)",
          code == 0 and rows == ["calls=1;basis=complete;method_bytes=%d" % full]
          and "· method load: {:,} bytes (council-postgame's one page)".format(full) in out, out + err + repr(rows))
    os.remove(os.path.join(ccfg, "projects", "eval-project", sid_a + ".jsonl"))
    p = subprocess.run([sys.executable, os.path.join(ROOT, "src", "council", "commands", "script.py"), "chair_usage", "--run",
                        cur], capture_output=True,
                       text=True, encoding="utf-8", env=dict(GIT_ENV, CLAUDE_CONFIG_DIR=ccfg))
    check("chair usage: a session with no transcript to read makes the figure a floor (basis=partial), never a guess",
          p.returncode == 0 and p.stdout.strip() == "tokens=9000;calls=2;basis=partial", p.stdout + p.stderr)
    nu, nur = fresh("chair-none", "council-review", env=session("sess-chair-none-1"))
    code, out, err = council(nu, "run", "close", "--status", "abandoned", env={"CLAUDE_CONFIG_DIR": os.path.join(tmp, "chair-none-config")})
    check("run close: with no session transcript to read, the close says nothing of the Chair and records nothing",
          code == 0 and "Chair's own work" not in out + err and not any(e[3] == "run.chair_usage" for e in events(nur)), out + err)


@part("gates")
def gates_timed(tmp):
    # How long the project's checks take, measured by a review's runner: council gates timed writes the config's
    # `- checks take:` line (in place, else after `- gate time limit:`, else at the end of the Run preferences list),
    # council gates says it last, and a line nobody can read is named, never used.
    def read_bytes(path):
        with open(path, "rb") as f:
            return f.read()

    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")   # local, as the helper stamps it
    said = "checks take: %%d min (measured %s) — a review's estimate uses it\n" % today
    timed = new_repo(tmp, "timed")
    cfg = os.path.join(timed, ".council", "council.config.md")
    template = read(os.path.join(ROOT, "references", "templates", "council.config.md"))
    write(cfg, template)
    code, out, err = council(timed, "gates", "timed", "23")
    after = read(cfg)
    check("gates timed: writes `- checks take: <n> min (measured <date>)` at the end of the template's Run "
          "preferences list, nothing else changed, and says the line",
          code == 0 and out == said % 23 and after == template.replace(
              "- sharing: team\n", "- sharing: team\n- checks take: 23 min (measured %s)\n" % today, 1), out + err)
    code, out, err = council(timed, "gates", "timed", "40")
    check("gates timed: a second measure replaces the line where it is",
          code == 0 and read(cfg) == after.replace("- checks take: 23 min", "- checks take: 40 min"), read(cfg)[:900])
    code, out, err = council(timed, "gates")
    check("gates: says how long the checks take last, as gates timed said it", code == 0 and out.endswith(said % 40),
          out + err)
    write(cfg, "# Council config\r\n\r\n## Run preferences\r\n- agent cap: 10\r\n- gate time limit: 20m\r\n"
               "- sharing: team\r\n\r\n## Gates\r\n")
    code, out, err = council(timed, "gates", "timed", "7")
    check("gates timed: goes right after `- gate time limit:`, in the config's own CRLF line ends",
          code == 0 and read_bytes(cfg) == ("# Council config\r\n\r\n## Run preferences\r\n- agent cap: 10\r\n"
                                            "- gate time limit: 20m\r\n- checks take: 7 min (measured %s)\r\n"
                                            "- sharing: team\r\n\r\n## Gates\r\n" % today).encode(), repr(read_bytes(cfg)))
    before = read_bytes(cfg)
    refused = [(words, c, e) for words in (["timed"], ["timed", "0"], ["timed", "1441"], ["timed", "ten"],
                                           ["timed", "5", "6"], ["timed", "0.0"], ["timed", "1440.5"],
                                           ["timed", "1.2.3"], ["timed", ".5"], ["timed", "1e3"])
               for c, _, e in [council(timed, "gates", *words)]
               if c != 2 or "usage: council gates timed <minutes>" not in e or "1 to 1440" not in e]
    check("gates timed: no number, 0, past a day, a word, two numbers or a number that is not one is refused naming "
          "the usage, nothing written", not refused and read_bytes(cfg) == before, repr(refused))
    code, out, err = council(timed, "gates", "timed", "9.4")
    check("gates timed: a part minute (9.4, as a runner measures it) is taken, rounded up to a whole minute",
          code == 0 and out == said % 10 and b"- checks take: 10 min (measured " in read_bytes(cfg), out + err)
    code, out, err = council(timed, "gates", "timed", "12.0")
    check("gates timed: 12.0 is 12 minutes, nothing rounded up", code == 0 and out == said % 12, out + err)
    bare = new_repo(tmp, "timed-bare")
    code, out, err = council(bare, "gates", "timed", "5")
    check("gates timed: with no config, the usual no-setup refusal, nothing written",
          code == 2 and "no council.config.md" in err and "council init scaffold --quick" in err and
          not os.path.exists(os.path.join(bare, ".council", "council.config.md")), out + err)
    write(cfg, "# Council config\n\n## Run preferences\n- checks take: soon (measured 2026-01-01)\n")
    code, out, err = council(timed, "gates")
    dcode, dout, _ = council(timed, "doctor")
    check("gates: a `- checks take:` line it can't read is not said as a time; stderr names the line once, and "
          "doctor names it with the values allowed",
          code == 0 and "checks take" not in out and "`- checks take: soon`" in err and "not measured yet" in err and
          "`- checks take: soon`: checks take takes a whole number of minutes from 1 to 1440" in dout, out + err + dout)
    write(cfg, "# Council config\n\n## Run preferences\n- agent cap: 10\n")
    code, out, err = council(timed, "gates")
    check("gates: with no `- checks take:` line, nothing about the checks' time (not measured yet)",
          code == 0 and "checks take" not in out + err, out + err)


@part("gates")
def gates_table(tmp):
    # The Gates table's small vocabularies \u2014 Run at, Mandatory, Checked \u2014 and what gate --all may run unasked
    vocab = new_repo(tmp, "vocab")
    write(os.path.join(vocab, "a.txt"), "a\n")
    git(vocab, "add", "-A")
    git(vocab, "commit", "-q", "-m", "init")

    def gates_cfg(where, rows, head="| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs |\n"
                                    "|---|---|---|---|---|---|---|---|\n"):
        write(os.path.join(where, ".council", "council.config.md"),
              "# Council config \u2014 x\nlast-verified: 2026-09-15 @ x\n\n## Gates\n" + head + rows + "\n## Hard rules\n")

    gates_cfg(vocab, "| tests | `echo RAN-TESTS; exit 1` | Grounding, Verify | yes | ok | `true` | none | - |\n"
                     "| suite | `exit 1` | grounding, verification | no | ok | `true` | none | - |\n"
                     "| lint | `true` | verify | no | ok | `true` | none | - |\n")
    code, vrun, _ = council(vocab, "run", "open", "council-implement")
    vgates = os.path.join(vrun.strip(), "gates")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all --at: a Run at cell is read whatever its case, and 'verification' means verify",
          code == 1 and "gate tests: FAIL" in out and "gate suite: FAIL" in out and "gates: 3 ran" in out, out)
    gates_cfg(vocab, "| both | `true` | Both | no | ok | `true` | none | - |\n"
                     "| strict | `exit 7` | strict | yes | ok | `true` | none | - |\n"
                     "| typo | `exit 7` | grounding, verfy | no | ok | `true` | none | - |\n"
                     "| byhand | `exit 7` | manual | yes | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "Verification")
    check("gate --all --at: the stage is read whatever its case, and 'both' runs at every stage",
          code == 0 and "gate both: pass" in out, out)
    check("gate --all --at: a Run at word it doesn't know is named, never silently dropped",
          "gate strict: skipped" in out and "'strict'" in out and "gate typo: skipped" in out and "'grounding, verfy'" in out
          and not os.path.isfile(os.path.join(vgates, "strict.txt")) and not os.path.isfile(os.path.join(vgates, "typo.txt")), out)
    check("gate --all --at: a required gate that runs only by name is named as required",
          "gate byhand: skipped" in out and "2 of them required: strict, byhand" in out, out)
    mand_bad = []
    for word in ["required", "\u2713", "**Yes**", "always", "YES \u2014 blocks the run"]:
        gates_cfg(vocab, f"| t | `exit 1` | verify | {word} | ok | `true` | none | - |\n")
        code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
        if code != 1 or "a mandatory gate failed" not in out:
            mand_bad.append(word)
    check("gate --all: required, a tick, **Yes** and always all mean mandatory", not mand_bad, ", ".join(mand_bad))
    gates_cfg(vocab, "| t | `exit 1` | verify | not mandatory | \u2705 2026-09-15 | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all: 'not mandatory' is not mandatory, and a green tick in Checked means runnable",
          code == 0 and "FAIL (t, not mandatory)" in out, out)
    gates_cfg(vocab, "| dot | `true` | grounding \u00b7 verify | yes | ok | `true` | none | - |\n"
                     "| slow | `true` | verify (slow, run in background) | yes | ok | `true` | none | - |\n"
                     "| byhand | `true` | manual (needs the device) | yes | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all --at: a note in brackets is a note, and \u00b7 between two stages is a separator",
          code == 0 and "gate dot: pass" in out and "gate slow: pass" in out and "names no stage" not in out
          and "council gate byhand" in out, out)
    code, out, _ = council(vocab, "gate", "--all", "--at", "grounding", "--rerun")   # dot is green on this tree (#68)
    check("gate --all --at: a gate whose cell names only the other stage is not counted as a required skip",
          code == 0 and "gate dot: pass" in out and "slow" not in out and "1 skipped" in out, out)
    code, out, _ = council(vocab, "doctor")
    check("doctor: a Run at cell that names its stage raises nothing, note or separator included",
          "gate 'dot'" not in out and "gate 'slow'" not in out and "gate 'byhand'" not in out, out)
    gates_cfg(vocab, "| nonblock | `exit 1` | verify | non-blocking | ok | `true` | none | - |\n"
                     "| zero | `exit 1` | verify | 0 | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all: non-blocking and 0 mean not mandatory, so a failing advisory gate never hard-stops a build",
          code == 0 and "not mandatory" in out and "a mandatory gate failed" not in out, out)
    for header in ("Side-effects", "Side effects (none = safe)"):
        gates_cfg(vocab, "| tests | `true` | verify | yes | ok | none |\n",
                  head="| Gate | Command | Run at | Mandatory | Checked | %s |\n|---|---|---|---|---|---|\n" % header)
        code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
        code2, dout, _ = council(vocab, "doctor")
        check(f"gate --all and doctor read a '{header}' header the same way",
              code == 0 and "gate tests: pass" in out and "no Side effects column" not in out + dout, out + dout)
    gates_cfg(vocab, "| odd | `exit 1` | verify | sometimes | maybe | `true` | none | - |\n"
                     "| e2e | `exit 1` | verify | yes | \u274c needs the game editor | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all: a Mandatory word it doesn't know is said, and counts as mandatory",
          code == 1 and "Mandatory cell says 'sometimes'" in out and "gate odd: FAIL" in out, out)
    check("gate --all: a Checked word it doesn't know is said; a cross mark means not runnable here",
          "Checked cell says 'maybe'" in out and "gate e2e: skipped" in out and not os.path.isfile(os.path.join(vgates, "e2e.txt")), out)
    gates_cfg(vocab, "| strict | `true` | strict | sometimes | maybe | `true` | none | - |\n"
                     "| ps | `powershell -File tools\\run_tests.ps1` | verify | yes | ok | `true` | none | - |\n"
                     "| quoted | `echo \"tools\\run.ps1\" 'a\\b'` | verify | no | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "doctor")
    check("doctor: names a Run at, Mandatory or Checked value it can't read",
          "gate 'strict' has a Run at value" in out and "gate 'strict' has a Mandatory value" in out
          and "gate 'strict' has a Checked value" in out, out)
    check("doctor: flags a gate command whose backslash bash would drop, and only that one",
          "gate 'ps'" in out and "backslash" in out and "gate 'quoted'" not in out, out)
    code, out, _ = council(vocab, "gates")
    check("gates: points out a backslash bash would drop", "backslash" in row(out, "ps") and "backslash" not in row(out, "quoted"), out)
    gates_cfg(vocab, "| msb | `msbuild App.sln /p:Configuration=Release /nologo` | manual | no | ok | `true` | none | - |\n"
                     "| paths | `ls /c/Users /usr/bin http://x/y C:/x` | manual | no | ok | `true` | none | - |\n"
                     "| dashed | `dotnet build -p:Configuration=Release` | manual | no | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "doctor")
    check("doctor: flags a Windows switch Git Bash would turn into a path, and says to write -p:",
          "gate 'msb' has a Windows switch" in out and "-p:" in out
          and "gate 'paths' has a Windows switch" not in out and "gate 'dashed' has a Windows switch" not in out, out)
    code, out, _ = council(vocab, "gates")
    check("gates: points out the Windows switch on that gate only",
          "Windows switch" in row(out, "msb") and "Windows switch" not in row(out, "paths") + row(out, "dashed"), out)
    gates_cfg(vocab, "| strict | `true` | strict | sometimes | maybe | `true` | none | - |\n"
                     "| ps | `powershell -File tools\\run_tests.ps1` | verify | yes | ok | `true` | none | - |\n"
                     "| quoted | `echo \"tools\\run.ps1\" 'a\\b'` | verify | no | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "bs", "--", "echo tools\\x")
    check("gate: an ad-hoc command's stray backslash gets a note", "backslash" in out and read(os.path.join(vgates, "bs.txt")) == "toolsx\n", out)
    write(os.path.join(vocab, "probe_abs.py"), "print('abs ok')\n")
    py = sys.executable.replace("\\", "/")          # a native tool, given a bash absolute path
    code, out, _ = council(vocab, "gate", "abspath", "--", f'"{py}" "$PWD/probe_abs.py"')
    check("gate: a gate's own environment is left alone, so an absolute path still reaches its tool",
          code == 0 and "abs ok" in read(os.path.join(vgates, "abspath.txt")), out + read(os.path.join(vgates, "abspath.txt")))
    if os.name == "nt":
        for form in ("cmd /c exit 3", "cmd //c exit 3", 'cmd.exe /C "exit 3"'):
            code, out, _ = council(vocab, "gate", "cmd-exit", "--", form)
            check(f"gate: on Windows, {form} runs its command and the gate gets its exit code",
                  code == 3 and "FAIL (exit 3" in out, out)
        code, out, _ = council(vocab, "gate", "cmd-bare", "--", "cmd")
        check("gate: on Windows, a cmd that only opened its prompt is never a pass",
              code != 0 and "ran nothing" in out, out)
    gates_cfg(vocab, "| tests | `true` | verify | yes | ok | `true` | none | - |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "grounding")
    check("gate --all --at: with every gate at another stage, NOTHING WAS CHECKED names the stage",
          code == 4 and "NOTHING WAS CHECKED \u2014 no gate in" in out and "runs at 'grounding'" in out, out)
    gates_cfg(vocab, "| lint | `true` | verify | no | ok | `true` | none | - |\n"
                     "| e2e suite | `echo e2e > ran-e2e.txt` | verify | yes | ok | `true` | writes the test database, network | - |\n"
                     "| smoke | `echo smoke > ran-smoke.txt` | verify | no | ok | `true` | network | a production API token |\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all: a required gate skipped for its side effects is named as required",
          "gates: 1 ran \u2014 all pass \u00b7 2 skipped (1 of them required: e2e suite" in out
          and not os.path.isfile(os.path.join(vocab, "ran-e2e.txt")), out)
    check("gate --all: never runs a gate whose Needs name a token, even with safe side effects",
          "gate smoke: skipped" in out and not os.path.isfile(os.path.join(vocab, "ran-smoke.txt")), out)
    check("gate --all: the run-it-by-name hint quotes a name with a space", 'council gate "e2e suite"' in out, out)
    code, out, _ = council(vocab, "gate", "e2e", "suite")
    check("gate: a name given as separate words still finds its gate", code == 0 and "gate e2e suite: pass" in out, out)
    gates_cfg(vocab, "| tests | `true` | verify | yes | ok |\n"
                     "| ship | `echo WOULD-RUN: npx vercel --prod > ran-ship.txt` | verify | no | ok |\n"
                     "| push | `echo WOULD-RUN: git push origin main > ran-push.txt` | verify | no | ok |\n",
              head="| Gate | Command | Run at | Mandatory | Checked |\n|---|---|---|---|---|\n")
    code, out, _ = council(vocab, "gate", "--all", "--at", "verify")
    check("gate --all: an older table (no Side effects column) runs nothing unasked, whatever its commands say",
          not os.path.isfile(os.path.join(vocab, "ran-ship.txt")) and not os.path.isfile(os.path.join(vocab, "ran-push.txt"))
          and "gate push: skipped \u2014 the Gates table has no Side effects column" in out, out)
    check("gate --all: when an older table stops every gate, NOTHING WAS CHECKED says why",
          code == 4 and "NOTHING WAS CHECKED \u2014 the Gates table" in out and "no Side effects column" in out, out)

    # A red baseline: its output is kept, and a later failure names only what's new
    redbase = new_repo(tmp, "redbase")
    write(os.path.join(redbase, "a.txt"), "a\n")
    git(redbase, "add", "-A")
    git(redbase, "commit", "-q", "-m", "init")
    gates_cfg(redbase, "| tests | `if [ -f .fixed ]; then echo FAILED test_new; else echo FAILED test_old_a; echo FAILED test_old_b; fi; exit 1`"
                       " | grounding, verify | yes | ok | `true` | none | - |\n")
    code, rrun, _ = council(redbase, "run", "open", "council-implement")
    rgates = os.path.join(rrun.strip(), "gates")
    council(redbase, "gate", "--all")
    write(os.path.join(redbase, ".fixed"), "")
    code, out, _ = council(redbase, "gate", "tests")
    check("gate: a red baseline's output is kept apart from later runs of the same gate",
          "test_old_a" in read(os.path.join(rgates, "baseline", "tests.txt")) and "test_old_a" not in read(os.path.join(rgates, "tests.txt")), out)
    check("gate: a failing gate names the test that failed here and not at the baseline",
          code == 1 and "not at the baseline" in out and "test_new" in out.split("not at the baseline")[-1]
          and "test_old" not in out, out)
    council(redbase, "gate", "--all", "--at", "verify")
    check("gate --all --at verify: never replaces the baseline", "test_old_a" in read(os.path.join(rgates, "baseline", "tests.txt")))
    code, out, _ = council(redbase, "gate", "--all")      # a plain second run, after the change: it writes baselines too
    check("gate --all a second time: the first snapshot stays the baseline, so the change's failure is still named new",
          "test_old_a" in read(os.path.join(rgates, "baseline", "tests.txt"))
          and "test_new" not in read(os.path.join(rgates, "baseline", "tests.txt"))
          and code == 1 and "not at the baseline" in out and "test_new" in out.split("not at the baseline")[-1], out)
    # The comparison is by failing test, not by line: a runner's timed summary is never a "new" failure,
    # and a swap (one test fixed, another broken) is never "nothing new".
    gates_cfg(redbase, "| timed | `if [ -f .fixed ]; then t=0.81; else t=0.26; fi;"
                       " echo FAILED tests/test_a.py::test_one; echo FAILED tests/test_b.py::test_two;"
                       " echo \"== 2 failed, 3 passed in ${t}s ==\"; exit 1`"
                       " | grounding, verify | yes | ok | `true` | none | - |\n")
    os.remove(os.path.join(redbase, ".fixed"))
    council(redbase, "gate", "--all", "--at", "grounding")
    write(os.path.join(redbase, ".fixed"), "")
    code, out, _ = council(redbase, "gate", "timed")
    check("gate: an unchanged red suite is not reported as newly failing, whatever its run time",
          code == 1 and "the same test(s) are failing as at the baseline" in out and "2 failed, 3 passed"
          not in out.split("baseline")[-1], out)
    gates_cfg(redbase, "| swap | `if [ -f .swapped ]; then echo \"✖ formats dates (1.09ms)\";"
                       " else echo \"✖ parses input (0.71ms)\"; fi;"
                       " echo \"AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:\"; exit 1`"
                       " | grounding, verify | yes | ok | `true` | none | - |\n")
    council(redbase, "gate", "--all", "--at", "grounding")
    write(os.path.join(redbase, ".swapped"), "")
    code, out, _ = council(redbase, "gate", "swap")
    check("gate: a red suite that swaps one failing test for another names the new one",
          code == 1 and "not at the baseline" in out and "formats dates" in out.split("not at the baseline")[-1], out)

    # A Gates section still written as a list (the layout before the table)
    legacy = new_repo(tmp, "legacy")
    write(os.path.join(legacy, "a.py"), "a = 1\n")
    write(os.path.join(legacy, ".council", "council.config.md"),
          "# Council config \u2014 legacy\n\n## Gates\n\n- **grounding** (phase 1):\n  - `pytest -m \"not network\"`   # unit tests\n"
          "- **verification** (phase 10):\n  - `npm --prefix web run build`\n- **mandatory:** `pytest`\n\n## Hard rules\n- none\n")
    git(legacy, "add", "-A")
    git(legacy, "commit", "-q", "-m", "init")
    council(legacy, "run", "open", "council-review")
    code, out, _ = council(legacy, "gate", "--all")
    check("gate --all: a Gates section written as a list is named as an older layout, not as no checks",
          code == 4 and "NOTHING WAS CHECKED" in out and "older layout" in out and "no automated check" not in out, out)
    code, out, _ = council(legacy, "doctor")
    check("doctor: a Gates section written as a list is an older layout for a refresh to migrate, not missing checks",
          "older layout (a list" in out and "council-init refresh" in out and "add the project's real" not in out, out)
    code, out, _ = council(legacy, "gates")
    check("gates: says the Gates section is an older layout", "older layout" in out, out)
    for label, gates in [("a plain name and a colon before the command", "- tests: `pytest -q`\n"),
                         ("its command on the line under the list item (tactics-v2's layout)",
                          "- **grounding** (Core phase 1):\n  `powershell -ExecutionPolicy Bypass -File tools\\run_tests.ps1`\n"
                          "  22 suites. Exits 2 on failure.\n")]:
        write(os.path.join(legacy, ".council", "council.config.md"),
              "# Council config — legacy\n\n## Gates\n\n" + gates + "\n## Hard rules\n- none\n")
        code, out, _ = council(legacy, "doctor")
        check(f"doctor: an older Gates list with {label} is named as an older layout",
              "older layout (a list" in out and "council-init refresh" in out, out)
    write(os.path.join(legacy, ".council", "council.config.md"),
          "# Council config — declined\nlast-verified: 2026-09-15 @ x\n\n## Gates\n\n"
          "- guardrails: declined 2026-09-01 (fit them later with a `council-init` refresh)\n\n## Hard rules\n- none\n")
    code, out, _ = council(legacy, "doctor")
    gate_line = [l for l in out.splitlines() if "no gates in council.config.md" in l]
    check("doctor: a Gates section that only mentions a command in prose is not an older layout to migrate",
          bool(gate_line) and gate_line[0].startswith("WARN") and "guardrails declined" in gate_line[0]
          and "older layout (a list" not in out, out)

    nogates = new_repo(tmp, "nogates")
    write(os.path.join(nogates, "x.txt"), "x\n")
    git(nogates, "add", "-A")
    git(nogates, "commit", "-q", "-m", "init")
    write(os.path.join(nogates, ".council", "council.config.md"),
          "# Council config \u2014 nogates\nlast-verified: 2026-09-15 @ x\n\n## Roster\n")
    code, out, _ = council(nogates, "doctor")
    gate_line = [l for l in out.splitlines() if "no gates in council.config.md" in l]
    check("doctor: a config with no gates is an error, not a warning",
          code == 1 and gate_line and gate_line[0].startswith("ERROR") and "NOTHING WAS CHECKED" in gate_line[0], out)

    append(os.path.join(nogates, ".council", "council.config.md"), "guardrails: declined 2026-09-16\n")
    code, out, _ = council(nogates, "doctor")
    gate_line = [l for l in out.splitlines() if "no gates in council.config.md" in l]
    check("doctor: a project that was offered the checks and declined gets a warning, not an error",
          gate_line and gate_line[0].startswith("WARN") and "guardrails declined" in gate_line[0], out)

    nohome = new_repo(tmp, "nohome")
    code, pg, err = council(nohome, "run", "open", "council-postgame")
    pg = pg.strip()
    check("run open council-postgame: works with no council yet, and creates one",
          code == 0 and os.path.isdir(pg)
          and {"runs/", "asks/"} <= set(read(os.path.join(nohome, ".council", ".gitignore")).split()), pg + err)


@part("gates")
def gates_nothing_behind_a_pass(tmp):
    # A pass with nothing behind it is said: no test ran, an empty Command cell, an exit code the command
    # hides, a record another gate overwrites, a committed change a ratchet never looked at
    godot = 'out=$("${GODOT:-/nowhere/Godot.exe}" --headless 2>&1); printf "%s\\n" "$out"; case "$out" in *"ERROR:"*) exit 1 ;; esac'
    repo = small_council_repo(tmp, "nothingran",
        "| zero | `printf 'collected 0 items\\n\\nno tests ran in 0.01s\\n'` | verify | yes | ok | `true` | none | - |\n"
        "| unit tests | `true` | verify | no | ok | `true` | none | - |\n"
        "| types | `true` | verify | no | ok | `true` | none | - |\n"
        "| real | `printf 'collected 3 items\\n3 passed in 0.1s\\n'` | verify | yes | ok | `true` | none | - |\n"
        "| cleared |  | verify | yes | ok | `true` | none | - |\n"
        "| piped | `false \\| tee log.txt` | verify | no | ok | `true` | none | - |\n"
        "| fallback | `true \\|\\| echo fallback` | verify | no | ok | `true` | none | - |\n"
        "| alt | `case x in a\\|x) exit 0 ;; esac` | verify | no | ok | `true` | none | - |\n"
        "| boot | `" + godot + "` | verify | yes | ok | `true` | none | - |\n"
        "| unit_tests | `true` | verify | no | ok | `true` | none | - |\n"
        "| cargo | `printf 'running 5 tests\\ntest result: ok. 5 passed; 0 failed\\n   Doc-tests foo\\nrunning 0 tests\\n'` | verify | no | ok | `true` | none | - |\n"
        "| lint | `true -- src tests` | verify | no | ok | `true` | none | - |\n"
        "| pipefail | `set -o pipefail; true \\| tee log.txt` | verify | no | ok | `true` | none | - |\n")
    code, run, _ = council(repo, "run", "open", "council-review")
    gates = os.path.join(run.strip(), "gates")
    code, out, _ = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a runner that exits 0 after collecting no test is a pass with nothing run, never a plain pass",
          'gate zero: pass — but nothing ran: its output says "collected 0 items"' in out
          and "gate real: pass (exit 0" in out, out)
    check("gate --all: a test gate that printed nothing is flagged; a quiet type check is not",
          "gate unit tests: pass — but nothing ran that it shows: it printed nothing" in out
          and "gate types: pass (exit 0" in out, out)
    check("gate --all: the verdict line counts the gates that passed with nothing run",
          "2 passed with nothing run (zero, unit tests" in out, out)
    check("gate --all: cargo's 'running 0 tests' for its doc-tests, after tests that ran, is a plain pass",
          "gate cargo: pass (exit 0" in out, out)
    check("gate --all: a quiet linter is not a test gate because an argument says tests",
          "gate lint: pass (exit 0" in out, out)
    check("gate --all: a pipe after set -o pipefail gets no pipe note", "gate pipefail — its command pipes" not in out, out)
    check("gate: a pass that ran no test is recorded as empty, so it can never close a repair trail",
          any(e[3] == "gate.finished" and e[4] == "zero" and "empty=1" in e[6] for e in events(run.strip())),
          str(events(run.strip())))
    check("gate --all: a required gate whose Command cell is empty is named and counted, never dropped",
          "gate cleared: skipped — its Command cell is empty" in out and "required: cleared" in out, out)
    code2, lst, _ = council(repo, "gates")
    check("gates: lists a gate whose Command cell is empty", "cleared · (no command" in lst, lst)
    code2, out2, err2 = council(repo, "gate", "cleared")
    check("gate <name>: a gate with an empty Command cell is refused with the way to run it",
          code2 == 2 and "empty Command cell" in err2 and "council gate cleared -- '<command>'" in err2, out2 + err2)
    check("gate --all: a piped command gets the pipe note, as it does by name",
          "note: gate piped — its command pipes its output" in out, out)
    check("gate --all: || and a case pattern's bar are not called a pipe; a fallback that always succeeds is named",
          "gate fallback — its command ends with a step that always succeeds" in out
          and "gate fallback — its command pipes" not in out and "gate alt —" not in out, out)
    check("gate --all: a runner kept in $( ) and judged by its text is named (it passes with the engine missing)",
          "gate boot: pass" in out and "note: gate boot — its command keeps a runner's output in $( )" in out
          and "|| exit $?" in out, out)
    check("gate --all: a gate whose record would overwrite another's is skipped and named, not run over it",
          "gate unit_tests: skipped — it would overwrite the record of gate unit tests" in out
          and json.loads(read(os.path.join(gates, "unit_tests.json")) or "{}").get("gate") == "unit tests", out)
    code, out, _ = council(repo, "gate", "fallback")
    check("gate <name>: || is never called a pipe", "contains a pipe" not in out and "pipes its output" not in out
          and "always succeeds" in out, out)

    # The baseline: green before means every failure is new; a log line's time is not a test
    base = small_council_repo(tmp, "wasgreen",
        "| green | `if [ -f .broken ]; then echo 'FAILED tests/test_c.py::test_new - boom'; exit 1; fi; echo '5 passed'` | grounding, verify | no | ok | `true` | none | - |\n"
        "| logs | `if [ -f .broken ]; then t=10:07:44; else t=10:00:01; fi; echo \"ERROR 2026-09-30 $t could not reach cache\"; echo 'FAILED tests/test_a.py::test_old'; exit 1` | grounding, verify | no | ok | `true` | none | - |\n")
    council(base, "run", "open", "council-implement")
    council(base, "gate", "--all", "--at", "grounding")
    write(os.path.join(base, ".broken"), "")
    code, out, _ = council(base, "gate", "--all", "--at", "verify")
    check("gate: a gate green at the baseline says every failure is new, not that nothing can be compared",
          "this gate passed at the baseline" in out and "the baseline's output names no failing test" not in out, out)
    check("gate: a timestamped log line is not read as a newly failing test",
          "the same test(s) are failing as at the baseline (gates/baseline/logs.txt)" in out
          and "10:07:44 could not reach cache" not in out.split("gate logs:")[-1].split("baseline")[-1], out)

    # A ratchet gate on the default branch, the change committed: the run's recorded base reaches it
    ratchet = small_council_repo(tmp, "runbase", "| compile | `bash '" + slash(CLI) + "' changed --glob '*.py' -- '"
                                 + slash(sys.executable) + "' -m py_compile` | verify | yes | ok | `true` | none | - |\n")
    write(os.path.join(ratchet, "good.py"), "x = 1\n")
    git(ratchet, "add", "-A")
    git(ratchet, "commit", "-q", "-m", "good")
    write(os.path.join(ratchet, "bad.py"), "def broken(:\n    return 1\n")
    git(ratchet, "add", "-A")
    git(ratchet, "commit", "-q", "-m", "the change under review")
    code, rrun, _ = council(ratchet, "run", "open", "council-review")
    council(ratchet, "index", "--base", "HEAD~1")
    code, out, _ = council(ratchet, "gate", "--all", "--at", "verify")
    saved = read(os.path.join(rrun.strip(), "gates", "compile.txt"))
    check("gate: council changed inside a gate uses the run's recorded base, so a committed change on main is checked",
          code == 1 and "gate compile: FAIL" in out and "SyntaxError" in saved
          and "(the run's recorded base)" in saved, out + saved)
    code, out, err = council_quoted(ratchet, "changed", "--glob", "*.py")
    check("changed: outside a gate, on the default branch, it says it sees only uncommitted files and how to widen it",
          code == 0 and "no files matched" in out and "uncommitted and new files only" in err and "--base" in err, out + err)


@part("gates")
def gates_build_records_attempts(tmp):
    # In a build a gate's own result is the repair record: three failures stop it with no `repair record`
    # typed (promised-5: the command was typed 0 times in 97 real gate runs), and a pass closes the trail.
    rows = ("| unit | `if [ -f .fixed ]; then echo '3 passed'; exit 0; fi; echo 'FAILED tests/test_x.py::test_a'; exit 1`"
            " | verify | yes | ok | `true` | none | - |\n")
    stop = small_council_repo(tmp, "auto-stop", rows)
    _, run, _ = council(stop, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(stop, "state", "phase=prepare")
    building(stop, "state", "phase=build")
    codes = [council(stop, "gate", "unit")[0] for _ in range(3)]
    code, out, err = council(stop, "gate", "unit")
    check("gate: in a build, three failures of one gate stop it with no repair record typed",
          codes == [1, 1, 1] and code == 2 and "gate unit is stopped" in err, f"{codes} · {out}{err}")
    code, out, err = council(stop, "gate", "--all", "--at", "verify")
    check("gate --all: a stopped gate is skipped, named and counted, not run again",
          "gate unit: skipped" in out and "stopped" in out and out.count("FAIL (exit") == 0, out + err)
    code, out, err = council(stop, "repair", "record", "T1", "unit")
    check("repair record: an attempt the gate already recorded says so and exits 0", code == 0 and "already recorded" in out, out + err)
    fix = small_council_repo(tmp, "auto-resolve", rows)
    _, frun, _ = council(fix, "run", "open", "council-implement")
    frun = frun.strip()
    write_plan(frun)
    council(fix, "state", "phase=prepare")
    building(fix, "state", "phase=build")
    code, out, err = council(fix, "gate", "unit")
    check("gate: a failure in a build is recorded as an attempt, and says so last",
          code == 1 and "repair: task T1 attempt 1" in out, out + err)
    write(os.path.join(fix, ".fixed"), "")
    code, out, err = council(fix, "gate", "unit")
    code2, shown, _ = council(fix, "repair", "show", "T1")
    check("gate: the pass that follows closes the trail as resolved", code == 0 and "resolved" in shown.lower(), out + shown)
    os.remove(os.path.join(fix, ".fixed"))
    council(fix, "gate", "unit")                                  # a new failure: T1's trail is resolved, so a new one
    write(os.path.join(fix, ".fixed"), "")
    code, out, err = council(fix, "gate", "--all", "--at", "verify")
    check("gate --all: a pass closes the gate's open trail", code == 0 and "resolved" in out.lower(), out + err)
    check("state phase=build: the build starts on task 1, so its first failures have a task",
          "next: task 1" in read(os.path.join(frun, "session-state.md")), read(os.path.join(frun, "session-state.md")))
    os.remove(os.path.join(fix, ".fixed"))
    council(fix, "state", "next=write the receipt")
    code, out, err = council(fix, "gate", "unit")
    check("gate: with no task id in next:, a failure is said not counted — and how to name the task — with the gate's own exit",
          code == 1 and "not counted — no task id" in out and 'next="task <n>' in out, out + err)
    council(fix, "state", "next=task 3: the next one")
    with open(os.path.join(frun, "repairs.jsonl"), "a", encoding="utf-8", newline="") as f:
        f.write("{not json\n")
    code, out, err = council(fix, "gate", "unit")
    check("gate: a damaged repair trail is said once, even with a task id to count under",
          (out + err).count("council repair check") == 1, out + err)
    check("gate: a damaged repair trail is said, naming council repair check, and the gate still runs with its own exit code",
          code == 1 and "council repair check" in out + err, out + err)

    base = small_council_repo(tmp, "auto-baseline", rows)
    _, brun, _ = council(base, "run", "open", "council-implement")
    write_plan(brun.strip())
    council(base, "gate", "--all")                                # the baseline, before any change: unit already fails
    council(base, "state", "phase=prepare")
    building(base, "state", "phase=build")
    code, out, err = council(base, "gate", "unit")
    check("gate: in a build, a failure naming only the baseline's failing tests is said, and not counted",
          code == 1 and "not counted — the same tests fail as at the baseline" in out, out + err)

@part("gates")
def gates_could_not_run_and_slow(tmp):
    # A gate whose command isn't there says so (run 2: a misplaced --run made the command one word, exit 127,
    # read as a FAIL); a gate that runs at grounding and is slow is named (sessions-chrollo-6: a Markdown-only
    # review waited 21 minutes for the whole suite before it started).
    nc = small_council_repo(tmp, "could-not-run", "| lint | `no-such-linter-xyz --check` | verify | yes | ok | `true` | none | - |\n")
    _, run, _ = council(nc, "run", "open", "council-review")
    write_plan(run.strip())
    code, out, err = council(nc, "gate", "lint")
    check("gate: a command that isn't there reads 'could not run (exit 127)', with its own exit code",
          code == 127 and "could not run (exit 127" in out and "FAIL (exit 127" not in out, out + err)
    py = slash(sys.executable)
    nm = small_council_repo(tmp, "no-module", "| ruff | `\"%s\" -m council_no_such_module_xyz check` | verify | yes | ok | `true` | none | - |\n"
                            "| ruffchanged | `bash \"%s\" changed --glob '*.py' -- \"%s\" -m council_no_such_module_xyz check` | verify | yes | ok | `true` | none | - |\n"
                            "| unit | `\"%s\" -c \"import council_no_such_module_xyz\"` | verify | yes | ok | `true` | none | - |\n"
                            % (py, slash(CLI), py, py))
    write(os.path.join(nm, "new.py"), "x = 1\n")
    _, nrun, _ = council(nm, "run", "open", "council-review")
    write_plan(nrun.strip())
    missing = []
    for gate in ("ruff", "ruffchanged"):
        code, out, err = council(nm, "gate", gate)
        if not (code == 1 and "could not run (exit 1" in out and "council_no_such_module_xyz" in out and "FAIL (exit 1" not in out):
            missing.append("%s: exit %d · %s%s" % (gate, code, out, err))
    check("gate: a Python tool that isn't installed (python -m <module>: No module named …) reads 'could not run', "
          "with its own exit code — run as it is, or through council changed (run 2: ruff missing read 'FAIL (exit 1)')",
          not missing, "\n".join(missing))
    code, out, err = council(nm, "gate", "unit")
    check("gate: code that fails to import a module (ModuleNotFoundError) is still a FAIL — the check ran",
          code == 1 and "FAIL (exit 1" in out and "could not run" not in out, out + err)
    slow = small_council_repo(tmp, "slow-grounding", "| suite | `true` | grounding, verify | yes | ok | `true` | none | - |\n")
    _, srun, _ = council(slow, "run", "open", "council-review")
    srun = srun.strip()
    write_plan(srun)
    council(slow, "gate", "suite")
    saved = os.path.join(srun, "gates", "suite.json")
    write(saved, re.sub(r'"seconds": [0-9]+', '"seconds": 1290', read(saved)))      # run 1's suite: 21.5 minutes
    code, out, err = council(slow, "doctor")
    said = line_of(out, "took 21 min")
    check("doctor: a gate that runs at grounding and took over five minutes last time is named, with the advice to run it at verify",
          "gate 'suite' runs at grounding" in said and "run it at verify" in out, out + err)

@part("gates")
def gates_alerts_from_the_helper(tmp):
    # The owner's alert is said by the helper at the moments that wait on them, so the method can point at it:
    # a completed close and a build stopped at its third failure (verify-5 of the plan run).
    done = small_council_repo(tmp, "alert-close", "")
    _, run, _ = council(done, "run", "open", "council-review")
    run = run.strip()
    write_plan(run)
    to_deliver(done)
    code, out, err = council(done, "run", "close")
    check("run close: a completed run's close says to send the owner's alert, with the command, once",
          code == 0 and err.count("PushNotification") == 1 and "council status --line --run " + os.path.basename(run) in err, err)
    quiet = small_council_repo(tmp, "alert-off", "")
    with open(os.path.join(quiet, ".council", "council.config.md"), "a", encoding="utf-8") as f:
        f.write("- notifications: off\n")
    _, qrun, _ = council(quiet, "run", "open", "council-review")
    write_plan(qrun.strip())
    to_deliver(quiet)
    code, out, err = council(quiet, "run", "close")
    check("run close: with notifications off, no alert line", code == 0 and "PushNotification" not in err, err)
    rows = "| unit | `echo 'FAILED tests/test_x.py::test_a'; exit 1` | verify | yes | ok | `true` | none | - |\n"
    blk = small_council_repo(tmp, "alert-blocked", rows)
    _, brun, _ = council(blk, "run", "open", "council-implement")
    write_plan(brun.strip())
    council(blk, "state", "phase=prepare")
    building(blk, "state", "phase=build")
    said = [council(blk, "gate", "unit") for _ in range(3)]
    check("gate: the third failure that stops the build says to alert the owner; the first two don't",
          all("PushNotification" not in o + e for _, o, e in said[:2]) and "PushNotification" in said[2][1] + said[2][2],
          said[2][1] + said[2][2])

@part("gates")
def gates_repair_stop(tmp):
    # In a build a failed gate names the exact repair record line; three recorded failures stop the gate
    # until the user's go is on record in their words
    repo = small_council_repo(tmp, "repairstop",
        "| unit | `if [ -f .fixed ]; then echo '3 passed'; exit 0; fi; echo 'FAILED tests/test_x.py::test_a - AssertionError'; exit 1`"
        " | grounding, verify | yes | ok | `true` | none | - |\n")
    code, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build")
    code, out, _ = council(repo, "gate", "unit")
    check("gate <name>: a failure in a build records the attempt itself (task 1 when no next: names one)",
          code == 1 and "repair: task T1 attempt 1" in out, out)
    code, out, _ = council(repo, "gate", "before-1", "--", "exit 1")
    check("gate <name>: the intentionally red before-check is never called a repair attempt", "repair:" not in out, out)
    council(repo, "state", "next=task 2: export the rows")
    for _ in range(3):
        council(repo, "gate", "unit")
        council(repo, "repair", "record", "T2", "unit")
    code, out, err = council(repo, "gate", "unit")
    check("gate <name>: a gate whose repair trail stopped is refused, with the way forward",
          code == 2 and "gate unit is stopped" in err and "council repair show T2" in err
          and 'council repair allow unit --user-said "<their words>"' in err, out + err)
    before = len([e for e in events(run) if e[3] == "gate.finished"])
    council(repo, "gate", "unit")
    check("gate <name>: a refused gate runs nothing and records nothing",
          len([e for e in events(run) if e[3] == "gate.finished"]) == before, str(events(run)[-2:]))
    code, out, err = council(repo, "repair", "allow", "unit")
    check("repair allow: refused without the user's own words", code == 2 and "--user-said" in err, err)
    code, out, err = council(repo, "repair", "allow", "unit", "--user-said", "go on, try the other approach")
    allowed = read(os.path.join(run, "repair-allowances.tsv"))
    check("repair allow: records the user's go in their words, with an event",
          code == 0 and "go on, try the other approach" in allowed and "\tunit\tT2\t" in allowed
          and any(e[3] == "repair.allowed" and e[4] == "unit" for e in events(run)), out + err + allowed)
    code, out, err = council(repo, "gate", "unit")
    check("gate <name>: after the go the gate runs again, and a new failure goes under a new task id",
          code == 1 and "repair: task T2-2 attempt 1" in out, out + err)
    code, out, err = council(repo, "repair", "record", "T2-2", "unit")
    check("repair record: typing the record the gate already made changes nothing", code == 0 and "already recorded" in out, out + err)
    write(os.path.join(repo, ".fixed"), "")
    code, out, err = council(repo, "repair", "allow", "nosuch", "--user-said", "yes")
    check("repair allow: a gate with no stopped trail is refused", code == 2 and "nothing to allow" in err, err)

    # A second gate failing in the same task is named its own trail, one repair record takes
    two = small_council_repo(tmp, "repairtwo",
        "| unit | `echo 'FAILED tests/test_x.py::test_a'; exit 1` | verify | yes | ok | `true` | none | - |\n"
        "| logs | `echo 'ERROR could not reach cache'; exit 1` | verify | yes | ok | `true` | none | - |\n")
    code, trun, _ = council(two, "run", "open", "council-implement")
    write_plan(trun.strip())
    council(two, "state", "phase=prepare")
    building(two, "state", "phase=build")
    council(two, "state", "next=task 1: read the rows")
    council(two, "gate", "unit")
    council(two, "repair", "record", "T1", "unit")
    code, out, _ = council(two, "gate", "logs")
    code2, out2, err2 = council(two, "repair", "record", "T1-logs", "logs")
    check("gate <name>: a second gate failing in the same task is recorded under its own task id (typing it changes nothing)",
          code == 1 and "repair: task T1-logs attempt 1" in out and code2 == 0 and "already recorded" in out2, out + out2 + err2)


@part("gates")
def gate_time_limits(tmp):
    """Every gate runs under a time limit. A probe deadlocked for 672 s on a lock added minutes before, 12.6 h
    after a 633 s hang, and the helper had no limit at all. Past its limit a gate is stopped with every process
    it started, recorded as exit 124 and TIMED OUT, and counted as a failure, never a pass or a proof."""
    def beating(path, wait=1.5):
        """Does a background loop still append to this file? Its size, then again after a pause."""
        size = os.path.getsize(path) if os.path.isfile(path) else -1
        time.sleep(wait)
        return (os.path.getsize(path) if os.path.isfile(path) else -1) != size

    repo = small_council_repo(tmp, "timelimit",
        "| quick | `echo quick-ok` | grounding, verify | yes | ok | `true` | none | - |\n")
    code, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(repo, "state", "phase=prepare"); building(repo, "state", "phase=build", "next=task 1: stop the hang")
    hang = 'echo started; (while :; do echo beat >> beat.txt; sleep 0.2; done) & sleep 40; echo never'
    began = time.monotonic()
    code, out, err = council(repo, "gate", "probe-1", "--timeout", "2", "--", hang)
    took = time.monotonic() - began
    verdict = json.loads(read(os.path.join(run, "gates", "probe-1.json")) or "{}")
    saved = read(os.path.join(run, "gates", "probe-1.txt"))
    check("gate --timeout: a gate past its limit is stopped, exit 124, and says TIMED OUT with the limit and its source",
          code == 124 and took < 20 and "gate probe-1: TIMED OUT after" in out and "time limit, 2s (set by --timeout)" in out
          and "--timeout <seconds>" in out, "exit %d in %.1fs · %s%s" % (code, took, out, err))
    check("gate --timeout: its verdict and its saved output say it timed out, and keep what it printed first",
          verdict.get("exit") == 124 and verdict.get("timed_out") is True and verdict.get("limit") == 2
          and "TIMED OUT after" in verdict.get("note", "") and saved.startswith("started\n")
          and "council: TIMED OUT after" in saved and "never" not in saved, str(verdict) + saved)
    check("gate --timeout: a timeout is a failure on the event stream, marked timed_out",
          any(e[3] == "gate.finished" and e[4] == "probe-1" and e[5] == "failed" and "exit=124" in e[6]
              and "timed_out=1" in e[6] for e in events(run)), str(events(run)[-2:]))
    check("gate --timeout: nothing it started is left running, and the gate lock is gone",
          os.path.isfile(os.path.join(repo, "beat.txt")) and not beating(os.path.join(repo, "beat.txt"))
          and not os.path.exists(os.path.join(run, "gates.lock")), read(os.path.join(repo, "beat.txt"))[-40:])
    check("gate --timeout: in a build, a timeout counts as a failed repair attempt",
          "repair: task T1 attempt 1" in out, out)
    for bad in ("soon", "0", "-5", "10d"):
        code, out, err = council(repo, "gate", "probe-x", "--timeout", bad, "--", "true")
        check("gate --timeout: '%s' is refused, and nothing runs" % bad,
              code == 2 and "--timeout takes a time" in err and not os.path.exists(os.path.join(run, "gates", "probe-x.json")), err)
    code, out, err = council(repo, "gate", "probe-m", "--timeout=2m", "--", "true")
    check("gate --timeout: minutes are read as minutes (2m is 120 s)",
          code == 0 and json.loads(read(os.path.join(run, "gates", "probe-m.json"))).get("limit") == 120, out + err)

    # The limit with no --timeout: the largest of three times the gate's own green baseline, the config's
    # gate time limit and 120 s; with neither, 9 minutes for a check given its command, 30 for a configured
    # gate. A real project's passing probes ran 194, 328 and 352 s; its hangs 633 and 672 s.
    def limit(run_dir, name):
        return json.loads(read(os.path.join(run_dir, "gates", name + ".json")) or "{}").get("limit")
    council(repo, "gate", "--all", "--at", "grounding")
    code, out, err = council(repo, "gate", "quick")
    check("gate time limit: a gate with a quick green baseline gets the 120 s floor",
          code == 0 and limit(run, "quick") == 120, out + err)
    write(os.path.join(run, "gates", "baseline", "quick.json"),
          '{"gate": "quick", "command": "echo quick-ok", "exit": 0, "seconds": 50, "when": "2026-10-08 10:00:00"}\n')
    write(os.path.join(run, "gates", "baseline", "slow.json"),
          '{"gate": "slow", "command": "x", "exit": 0, "seconds": 65, "when": "2026-10-08 10:00:00"}\n')
    council(repo, "gate", "quick")
    council(repo, "gate", "probe-2", "--", "true")
    check("gate time limit: three times the gate's own green baseline (50 s → 150 s)",
          limit(run, "quick") == 150, read(os.path.join(run, "gates", "quick.json")))
    check("gate time limit: a check given its command borrows no other gate's baseline — 9 minutes, past a real project's "
          "352 s probe (3× its 65 s baseline gate would have stopped it at 195 s)",
          limit(run, "probe-2") == 540, read(os.path.join(run, "gates", "probe-2.json")))
    cfg1 = os.path.join(repo, ".council", "council.config.md")
    write(cfg1, read(cfg1).replace("## Gates", "## Run preferences\n- gate time limit: 20m\n\n## Gates"))
    council(repo, "gate", "quick")
    council(repo, "gate", "probe-2b", "--", "true")
    check("gate time limit: the config line, added mid-run, raises a gate past 3× its baseline (20m → 1200 s)",
          limit(run, "quick") == 1200 and limit(run, "probe-2b") == 1200, read(os.path.join(run, "gates", "quick.json")))
    write(cfg1, read(cfg1).replace("- gate time limit: 20m", "- gate time limit: 2m"))
    council(repo, "gate", "quick")
    check("gate time limit: a config line below 3× the baseline lowers nothing (2m, 50 s baseline → 150 s)",
          limit(run, "quick") == 150, read(os.path.join(run, "gates", "quick.json")))
    write(cfg1, read(cfg1).replace("- gate time limit: 2m", "- gate time limit: 20m"))
    council(repo, "gate", "probe-2c", "--timeout", "90", "--", "true")
    check("gate time limit: --timeout wins over a baseline and the config", limit(run, "probe-2c") == 90,
          read(os.path.join(run, "gates", "probe-2c.json")))
    other = small_council_repo(tmp, "timelimit-config",
        "| quick | `echo quick-ok` | grounding, verify | yes | ok | `true` | none | - |\n")
    cfg = os.path.join(other, ".council", "council.config.md")
    code, orun, _ = council(other, "run", "open", "council-review")
    orun = orun.strip()
    council(other, "gate", "probe-3", "--", "true")
    council(other, "gate", "quick")
    check("gate time limit: with no baseline and nothing configured, 9 minutes for a check given its command and "
          "30 for a configured gate",
          limit(orun, "probe-3") == 540 and limit(orun, "quick") == 1800,
          read(os.path.join(orun, "gates", "probe-3.json")) + read(os.path.join(orun, "gates", "quick.json")))
    write(os.path.join(orun, "gates", "baseline", "quick.json"),
          '{"gate": "quick", "command": "echo quick-ok", "exit": 1, "seconds": 0, "when": "2026-10-08 10:00:00"}\n')
    council(other, "gate", "quick")
    check("gate time limit: a baseline that was red (it stopped at once) sets no limit — the default stands, not 120 s",
          limit(orun, "quick") == 1800, read(os.path.join(orun, "gates", "quick.json")))
    write(cfg, read(cfg).replace("## Gates", "## Run preferences\n- gate time limit: 7m\n\n## Gates"))
    council(other, "gate", "probe-4", "--", "true")
    council(other, "gate", "quick")
    check("gate time limit: with no green baseline, the config's '- gate time limit:' (7m → 420 s)",
          limit(orun, "probe-4") == 420 and limit(orun, "quick") == 420,
          read(os.path.join(orun, "gates", "probe-4.json")) + read(os.path.join(orun, "gates", "quick.json")))
    code, out, err = council(other, "gate", "probe-5", "--timeout", "1", "--", "sleep 20")
    check("gate time limit: --timeout wins over the config",
          code == 124 and limit(orun, "probe-5") == 1 and '"- gate time limit:"' in out, out + err)

    if os.name != "nt":
        # The helper killed outright mid-gate: its watchdog, in a group of its own, still stops the gate at
        # its limit. Stopped by a signal it can catch: the gate goes with it at once.
        beat = os.path.join(other, "beat2.txt")
        proc = subprocess.Popen([BASH, CLI, "gate", "probe-6", "--timeout", "3", "--run", orun, "--",
                                 "(while :; do echo beat >> beat2.txt; sleep 0.2; done) & sleep 40"],
                                cwd=other, env=GIT_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while not os.path.isfile(beat) and time.monotonic() < deadline:
            time.sleep(0.1)
        proc.kill()
        proc.wait()
        alive = beating(beat, 0.8)
        time.sleep(4)
        check("gate time limit: with the helper killed outright, its watchdog still stops the gate at the limit",
              alive and not beating(beat), read(beat)[-40:])
        lock_owner = slash(os.path.join(orun, "gates.lock", "owner"))
        code, out, err = council(other, "gate", "probe-7", "--run", orun, "--",
                                 "(while :; do echo beat >> beat3.txt; sleep 0.2; done) & sleep 0.5; "
                                 "kill -TERM \"$(head -n 1 '%s')\"; sleep 40" % lock_owner)
        check("gate time limit: a helper stopped by TERM stops the gate and everything it started on its way out",
              code == 143 and not beating(os.path.join(other, "beat3.txt")), "exit %d · %s%s" % (code, out, err))


@part("gates")
def gate_invalid_proof(tmp):
    """A red that proves nothing — the new check didn't compile, a probe was broken, a hang, a command that was
    never found — is no proof yet. Three before-checks that died on compile errors were once counted as reds."""
    repo = small_council_repo(tmp, "invalidproof",
        "| quick | `echo quick-ok` | grounding, verify | yes | ok | `true` | none | - |\n")
    write(os.path.join(repo, "tools", "check.sh"), "test -f fixed.txt\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a check")
    code, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    building(repo, "state", "phase=build", "next=task 1: x")
    check1 = "bash tools/check.sh && echo 'error: value of type Notebook has no member settled' >&2"
    council(repo, "gate", "before-1", "--", check1)
    code, out, err = council(repo, "gate", "before-1", "--invalid", "the new check did not compile")
    verdict = read(os.path.join(run, "gates", "before-1.json"))
    check("gate --invalid: marks the red on its record, keeps a copy, records an event, and says what is next",
          code == 0 and "marked invalid (the new check did not compile)" in out and "task 1 has no proof yet" in out
          and '"invalid": "the new check did not compile"' in verdict and '"exit": 1' in verdict
          and os.path.isfile(os.path.join(run, "gates", "invalid", "before-1-1.json"))
          and "marked invalid" in read(os.path.join(run, "gates", "before-1.txt"))
          and any(e[3] == "gate.invalidated" and e[4] == "before-1" and "why=the new check did not compile" in e[6]
                  for e in events(run)), out + err + verdict)
    write(os.path.join(repo, "fixed.txt"), "")
    council(repo, "gate", "after-1", "--", check1)
    code, out, err = council(repo, "check")
    check("check: a before-check marked invalid is NO-PROOF-YET, not a red, even with a passing after-check",
          code == 1 and "task 1  proof  NO-PROOF-YET · before-1 marked invalid (the new check did not compile)" in out, out)
    for args, why in ((("before-1", "--invalid", "twice"), "already marked invalid"),
                      (("after-1", "--invalid", "it passed"), "passed (exit 0)"),
                      (("before-9", "--invalid", "never ran"), "has no record"),
                      (("before-1", "--invalid", "  "), "needs the reason"),
                      (("before-1", "--invalid", "x", "--", "true"), "runs nothing")):
        code, out, err = council(repo, "gate", *args)
        check("gate --invalid: refused — %s" % why, code == 2 and why in err, out + err)
    os.remove(os.path.join(repo, "fixed.txt"))
    council(repo, "gate", "before-1", "--", check1)
    write(os.path.join(repo, "fixed.txt"), "")
    council(repo, "gate", "after-1", "--", check1)
    code, out, err = council(repo, "check")
    check("check: once the before-check runs again, its fresh red is the proof",
          code == 0 and "task 1  proof  ok" in out, out)

    # A hang and a command that was never found prove nothing either; a proof run only through the run
    # folder's own scripts is noted, since it never ran the entry point a person runs.
    council(repo, "gate", "before-2", "--timeout", "1", "--", "sleep 20; exit 1")
    write(os.path.join(run, "gates", "after-2.json"),
          '{"gate": "after-2", "command": "sleep 20; exit 1", "exit": 0, "seconds": 1, "when": "2026-10-08 10:00:00"}\n')
    council(repo, "gate", "before-3", "--", "no-such-tool-anywhere --check")
    council(repo, "gate", "after-3", "--", "true")
    probe = os.path.join(run, "checks", "probe.sh")
    write(probe, "test -f fixed.txt\n")
    rel = slash(os.path.relpath(probe, repo))
    os.remove(os.path.join(repo, "fixed.txt"))
    council(repo, "gate", "before-4", "--", "bash %s" % rel)
    council(repo, "gate", "before-5", "--", "bash tools/check.sh")
    write(os.path.join(repo, "fixed.txt"), "")
    council(repo, "gate", "after-4", "--", "bash %s" % rel)
    council(repo, "gate", "after-5", "--", "bash tools/check.sh")
    code, out, err = council(repo, "check")
    check("check: a before-check stopped at its time limit is NO-PROOF-YET",
          "task 2  proof  NO-PROOF-YET · before-2 timed out after" in out, out)
    check("check: a before-check whose command was never found (exit 127) is NO-PROOF-YET",
          "task 3  proof  NO-PROOF-YET · before-3 never ran: a command it calls was not found (exit 127)" in out, out)
    check("check: a proof that ran only a run-folder script is noted, and one through the project's own check is not",
          "only run-folder scripts ran it" in line_of(out, "task 4  proof  ok")
          and "only run-folder scripts" not in line_of(out, "task 5  proof  ok")
          and "check: 1 proved only through scripts in the run folder" in out, out)


@part("gates")
def gates_reuse_green_tree(tmp):
    """#68: a builder runs the gates in its worktree, then the Chair ran them all again on the same files, and again
    after integration. A configured gate's record names the tree it ran on and the seat; gate --all takes a green on
    the very same files instead of running it, says so, and runs it again for any change, a red or --rerun."""
    repo = small_council_repo(tmp, "reuse",
        "| tests | `echo run >> ../reuse-tests.log && echo '3 passed'` | grounding, verify | yes | ok | `true` | none | - |\n"
        "| flaky | `if [ -f ../reuse-red ]; then echo 'FAILED t::a'; exit 1; fi; echo '1 passed'` | verify | no | ok "
        "| `true` | none | - |\n")
    count = lambda: read(os.path.join(tmp, "reuse-tests.log")).count("run")      # noqa: E731 — how often tests ran
    code, run, _ = council(repo, "run", "open", "council-review")
    run = run.strip()
    builder = os.path.join(tmp, "reuse-wt")
    git(repo, "worktree", "add", "-q", "-b", "builder-1", builder)
    write(os.path.join(tmp, "reuse-red"), "")
    council(builder, "gate", "flaky", "--seat", "builder-1", "--run", run)
    os.remove(os.path.join(tmp, "reuse-red"))
    code, out, err = council(builder, "gate", "tests", "--seat", "builder-1", "--run", run)
    verdict = json.loads(read(os.path.join(run, "gates", "tests.json")) or "{}")
    head = verdict.get("tree", "")
    check("gate --seat: a builder's run in its own worktree is recorded in the run's gate record, with its tree and seat",
          code == 0 and verdict.get("seat") == "builder-1" and re.fullmatch("[0-9a-f]{40,64}", head) and count() == 1
          and "runs in %s, the working tree it is called from" % slash(builder) in out, out + err + str(verdict))
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a builder's green on the same files is not run again, and the line names the gate, seat and tree",
          code == 0 and count() == 1 and "gate tests: green on the same files already — builder-1 ran it on tree %s (" % head[:12]
          in out and "--rerun runs it anyway" in out and "1 green on the same files already, not run again (tests)" in out,
          out + err)
    check("gate --all: a builder's red is never taken as green; the gate runs again",
          "gate flaky: pass (exit 0" in out and "gate flaky: green" not in out, out)
    code, out, err = council(repo, "gate", "--all", "--at", "verify", "--rerun")
    check("gate --all --rerun: runs a gate that is green on the same files already",
          code == 0 and count() == 2 and "gate tests: pass (exit 0" in out and "green on this tree" not in out, out + err)
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: with every gate green on this tree, none runs, and that is no NOTHING WAS CHECKED",
          code == 0 and count() == 2 and "gate tests: green on the same files already — chair ran it" in out
          and "gates: none ran — every one that could run here was green on the same files already" in out
          and "NOTHING WAS CHECKED" not in out, out + err)

    write(os.path.join(repo, "a.txt"), "a, edited\n")                    # uncommitted, unstaged
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: an uncommitted edit changes the tree, so a green from before it runs again",
          code == 0 and count() == 3 and "gate tests: pass (exit 0" in out and "gate tests: green" not in out, out + err)
    write(os.path.join(repo, "new.txt"), "new\n")                        # a new file git doesn't ignore
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a new untracked file changes the tree too", count() == 4 and "gate tests: green" not in out, out)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "integrated")
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: committing the very files it ran on keeps the tree, so the green stands",
          count() == 4 and "gate tests: green on the same files already — chair ran it" in out, out)
    write(os.path.join(builder, "b.txt"), "the builder's change\n")
    git(builder, "add", "-A")
    git(builder, "commit", "-q", "-m", "builder change")
    council(builder, "gate", "tests", "--seat", "builder-1", "--run", run)
    ran = count()
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a builder's green on other files (its change, not yet integrated) never stands for this tree",
          count() == ran + 1 and "gate tests: pass (exit 0" in out and "gate tests: green" not in out, out + err)

    council(repo, "gate", "tests", "--", "echo run >> ../reuse-tests.log && echo '1 passed'")
    ran = count()
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a green of another command under the gate's name is no green for the configured one",
          count() == ran + 1 and "gate tests: pass (exit 0" in out, out + err)
    for args, why in ((("gate", "tests", "--rerun"), "--rerun works only with gate --all"),
                      (("gate", "tests", "--seat", "builder 1"), "--seat takes the seat's slug"),
                      (("gate", "tests", "--seat", "b1", "--invalid", "x"), "takes no --seat")):
        code, out, err = council(repo, *args)
        check("gate: refused, naming the next step — %s" % why, code == 2 and why in err and "council gate" in err,
              out + err)
    tree_repo = small_council_repo(tmp, "reusewrites",
        "| gen | `echo x > generated.txt && echo '2 passed'` | verify | yes | ok | `true` | none | - |\n")
    council(tree_repo, "run", "open", "council-review")
    code, first, _ = council(tree_repo, "gate", "--all", "--at", "verify")
    code, out, err = council(tree_repo, "gate", "--all", "--at", "verify")
    check("gate: a gate that changes files git doesn't ignore keeps no tree, so it is never taken as green",
          "the files changed while it ran" in first and "gate gen: pass (exit 0" in out and "gate gen: green" not in out,
          first + out + err)


@part("gates")
def gates_covers_paths(tmp):
    """#47: a gate whose Covers cell names its paths is not run again by gate --all when nothing under them changed
    since its green run on other files: one line with the reason and the time it saves, `not rerun` in the receipt,
    never a fresh pass. A change under its paths (a move out from under them too), --rerun, an empty cell or a green
    tree git can't read means it runs; council gates lists the paths; council doctor names a Covers path that matches
    no file."""
    repo = new_repo(tmp, "covers")
    write(os.path.join(repo, "app", "ui", "view.kt"), "view\n")
    write(os.path.join(repo, "tests", "ui", "test_menu.kt"), "test\n")     # every Covers path matches a file
    write(os.path.join(repo, "app", "core", "model.kt"), "model\n")
    write(os.path.join(repo, ".council", "council.config.md"),
          "# Council config — x\nlast-verified: 2026-09-15 @ x\n\n## Gates\n"
          "| Gate | Command | Run at | Mandatory | Checked | Probe | Side effects | Needs | Covers |\n"
          "|---|---|---|---|---|---|---|---|---|\n"
          "| ui | `echo run >> ../covers-ui.log && sleep 2 && echo '19 passed'` | grounding, verify | yes | ok | `true` "
          "| none | - | `app/ui/**`, tests/ui/ |\n"
          "| unit | `echo run >> ../covers-unit.log && echo '3 passed'` | grounding, verify | yes | ok | `true` | none "
          "| - | |\n"
          "| ghost | `true` | manual | no | ok | `true` | none | - | app/ui/, app/nothere/** |\n\n## Hard rules\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    ui = lambda: read(os.path.join(tmp, "covers-ui.log")).count("run")        # noqa: E731 — how often ui ran
    unit = lambda: read(os.path.join(tmp, "covers-unit.log")).count("run")    # noqa: E731
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build")
    council(repo, "gate", "--all", "--at", "grounding")
    tree = json.loads(read(os.path.join(run, "gates", "ui.json")) or "{}").get("tree", "")
    write(os.path.join(repo, "app", "core", "model.kt"), "model, edited\n")          # outside ui's paths
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a gate with nothing changed under its Covers paths since its green run is not rerun, in one "
          "line naming the paths, the seat, the tree and the time it saves",
          code == 0 and ui() == 1 and "gate ui: not rerun — nothing under app/ui/**, tests/ui/ changed since its green "
          "run (chair, tree %s, " % tree[:12] in out and "); saves " in line_of(out, "gate ui: not rerun")
          and "council gate --all --rerun runs it anyway" in line_of(out, "gate ui: not rerun"), out + err)
    check("gate --all: an empty Covers cell is the whole tree, so a change anywhere runs the gate, as before",
          unit() == 2 and "gate unit: pass (exit 0" in out, out)
    check("gate --all: the summary counts the gate not rerun and the time saved",
          "gates: 1 ran — all pass" in out and "1 not rerun, nothing under its paths changed since its green run (ui)"
          in out and " saved" in line_of(out, "gates: 1 ran"), out)
    code, out, err = council(repo, "check")
    check("check: the receipt names a gate not rerun as such, never a fresh pass, and says why under Not proved",
          "ui: pass → pass (not rerun)" in line_of(out, "Checked by machine:")
          and "unit: pass → pass (not rerun)" not in out
          and "gate ui: not rerun — nothing under app/ui/**, tests/ui/ changed since its green run (chair, tree %s, "
          % tree[:12] in line_of(out, "Not proved:") and "gate unit" not in line_of(out, "Not proved:")
          and "ui: pass → pass (not rerun)" in read(os.path.join(run, "check.md")), out + err)
    code, out, err = council(repo, "gate", "--all", "--at", "verify", "--rerun")
    check("gate --all --rerun: runs a gate with nothing changed under its paths",
          ui() == 2 and "gate ui: pass (exit 0" in out and "not rerun" not in out, out + err)
    write(os.path.join(repo, "tests", "ui", "test_view.kt"), "test\n")              # a new file under its paths
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a new file under a gate's Covers paths runs it", ui() == 3 and "gate ui: pass (exit 0" in out,
          out + err)
    os.replace(os.path.join(repo, "app", "ui", "view.kt"), os.path.join(repo, "app", "view.kt"))
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a file moved out from under a gate's paths is a change under them, so it runs",
          ui() == 4 and "gate ui: pass (exit 0" in out, out + err)
    os.replace(os.path.join(repo, "app", "view.kt"), os.path.join(repo, "app", "ui", "view.kt"))
    council(repo, "gate", "--all", "--at", "verify")
    verdict = os.path.join(run, "gates", "ui.json")
    record = read(verdict)
    write(verdict, re.sub(r'"tree": "[0-9a-f]+"', '"tree": "%s"' % ("0" * 40), record))   # a tree git can't read
    write(os.path.join(repo, "app", "core", "model.kt"), "model, edited again\n")
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a green whose tree git can't read is never taken; the gate runs",
          ui() == 6 and "gate ui: pass (exit 0" in out and "not rerun" not in out, out + err)
    code, out, err = council(repo, "gates")
    check("gates: the listing names a gate's Covers paths, and says nothing of them for a gate with an empty cell",
          code == 0 and " · covers: app/ui/**, tests/ui/" in line_of(out, "ui · ")
          and "covers:" not in line_of(out, "unit · ") and "covers: app/ui/, app/nothere/**" in line_of(out, "ghost · "),
          out + err)
    code, out, err = council(repo, "doctor")
    check("doctor: a Covers path that matches no file is a warning naming the gate and the path",
          "WARN  gate 'ghost' has a Covers path that matches no file here: app/nothere/** —" in out
          and "gate 'ui' has a Covers path" not in out, out + err)

PATCH_HEAD = "Cause: {cause}\nOwner: src/pay.py\nRemoved: {removed}\nAssumed: nothing\n{extra}\nWhy, in prose.\n"


@part("gates")
def gates_patch_rounds(tmp):
    """T2 (#58, #59, #50, #60): council patch save reads a build round's report head, saves the round's diff and
    checks one against the other before the verifier sees either; patch show prints the task's rounds."""
    repo = small_council_repo(tmp, "patch-rounds", "")
    write(os.path.join(repo, "src", "pay.py"), "def charge(card):\n    return gateway(card)\n")
    write(os.path.join(repo, "tests", "test_pay.py"),
          "def test_charge_once():\n    assert charge(1) == 1\n\n\ndef test_receipt():\n    assert True\n")
    write(os.path.join(repo, "docs", "AGENTS.md"), "# Rules\n- Never charge a card twice.\n- Keep receipts.\n")
    design = "# Design\n- Payments must go through the gateway.\n- One module.\n"
    write(os.path.join(repo, "docs", "design.md"), design)
    write(os.path.join(repo, "docs", "roadmap.md"), "# Roadmap\n- We only ship on Fridays.\n- Later: refunds.\n")
    with open(os.path.join(repo, ".council", "council.config.md"), "a", encoding="utf-8") as f:
        f.write("\n## Book\n- design: docs/design.md\n")
    write(os.path.join(repo, ".council", "plans", "pay.md"),
          "# Plan\n\n## Task Sequence\n### 1. Charge once\n| | |\n|---|---|\n| **Owner** | `src/pay.py` |\n"
          "| **Touches** | `src/pay.py`, `tests/test_pay.py`, `docs/` |\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "pay")
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run)
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/pay.md")
    report = os.path.join(run, "report-1.md")
    saved = lambda n: os.path.isfile(os.path.join(run, "patches", "T1-%d.patch" % n))   # noqa: E731

    def save(cause="none", removed="none", extra=""):
        write(report, PATCH_HEAD.format(cause=cause, removed=removed, extra=extra))
        return council(repo, "patch", "save", "1")

    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: with no report there is nothing to check — refused, naming the head to write, nothing saved",
          code == 2 and "report-1.md isn't there" in err and "Cause:" in err and not saved(1), out + err)
    write(report, "I fixed it, all good.\n")
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: a report with no head is refused, naming the missing line and the next step",
          code == 2 and "no Cause: line" in err and "council patch save 1" in err and not saved(1), out + err)
    write(os.path.join(repo, "src", "pay.py"), "import time\n\n\ndef charge(card):\n    time.sleep(1)\n"
          "    return gateway(card)\n")
    write(os.path.join(repo, "a.txt"), "changed\n")
    code, out, err = save()
    patch = os.path.join(run, "patches", "T1-1.patch")
    applies = subprocess.run(["git", "-C", repo, "apply", "-R", "--check", patch], capture_output=True).returncode
    check("patch save: a first build's round is saved as a patch that reverses cleanly, with its record and history",
          code == 0 and saved(1) and applies == 0 and os.path.isfile(os.path.join(run, "patches", "T1.md"))
          and "task 1 round 1 saved" in out, out + err)
    outside = line_of(out, "outside task 1's slice")
    check("patch save: a file outside the task's Owner and Touches is flagged for the verifier, not refused",
          "a.txt" in outside and "possible scope creep" in outside, out)
    check("patch save: the slice names each path once — src/pay.py is both the Owner and a Touches path",
          "slice (.council/plans/pay.md, task 1: src/pay.py, tests/test_pay.py, docs/)" in outside, outside)
    check("patch save: an added sleep on a first build (Cause: none) is a question for the verifier, not a verdict: "
          "does it make up for other code instead of doing the task",
          "sign — sleep · src/pay.py:5 · time.sleep(1) — for the verifier: does it make up for other code instead of "
          "doing the task? (build-proof.md, Making up for other code)" in out and "hide the symptom" not in out, out)

    write(os.path.join(repo, "tests", "test_pay.py"), "def test_receipt():\n    assert True\n")
    code, out, err = save(cause="charge ran twice on a retried webhook · state: REPRODUCED")
    check("patch save: a deleted test and its assertion with Removed: none are refused, each named, nothing saved",
          code == 2 and "test removed" in err and "test_charge_once" in err and "assertion removed" in err
          and not saved(2), out + err)
    code, out, err = save(removed="test_charge_once, now in test_webhook")
    check("patch save: a fix round with Cause: none is refused — a fix names its cause",
          code == 2 and "is a fix: name its cause" in err and not saved(2), out + err)
    code, out, err = save(cause="a race, probably · state: INFERRED", removed="tests/test_pay.py: test_charge_once")
    check("patch save: a cause that is only INFERRED has not earned a code change — refused, naming the probe",
          code == 2 and "hasn't earned a code change" in err and "Unknowns" in err and not saved(2), out + err)
    code, out, err = save(cause="charge ran twice · state: REPRODUCED", removed="tests/test_pay.py: test_charge_once, "
                          "folded into test_receipt")
    check("patch save: listing the removed test in Removed saves the fix round as round 2",
          code == 0 and saved(2) and "round 2 saved" in out, out + err)

    write(os.path.join(repo, "docs", "AGENTS.md"), "# Rules\n- Keep receipts.\n")
    write(os.path.join(repo, "docs", "more.md"), "# More\n- Keep receipts for a year.\n")
    code, out, err = save(cause="the rule was stale · state: OBSERVED")
    check("patch save: a rule taken out of an agent-instruction file (AGENTS.md) and not named in Removed is refused",
          code == 2 and "rule removed" in err and "docs/AGENTS.md:2" in err and not saved(3), out + err)
    write(os.path.join(repo, "docs", "AGENTS.md"), "# Rules\n- Never charge a card twice.\n- Keep receipts.\n")
    write(os.path.join(repo, "docs", "design.md"), "# Design\n- One module.\n")
    code, out, err = save(cause="the rule was stale · state: OBSERVED")
    check("patch save: a rule taken out of a page of the project's book (the config's design: docs/design.md) is "
          "refused the same way", code == 2 and "rule removed" in err and "docs/design.md:2" in err
          and not saved(3), out + err)
    write(os.path.join(repo, "docs", "design.md"), design)
    write(os.path.join(repo, "docs", "AGENTS.md"), "# Rules\n- Keep receipts.\n")
    write(os.path.join(repo, "docs", "more.md"), "# More\n- Never charge a card twice.\n")
    write(os.path.join(repo, "docs", "roadmap.md"), "# Roadmap\n- Later: refunds.\n")
    code, out, err = save(cause="the rule sat in the wrong file · state: OBSERVED")
    check("patch save: a rule moved to another file, word for word, is no removal; and a line taken out of an "
          "ordinary document (docs/roadmap.md, 'We only ship on Fridays') is no rule at all — the round is saved",
          code == 0 and saved(3) and "roadmap" not in err, out + err)

    write(os.path.join(repo, "src", "pay.py"), "def charge(card):\n    return gateway(card, 4)\n")
    write(os.path.join(repo, "docs", "more.md"), "# More\n- Never charge a card twice (4).\n")
    code, out, err = save(cause="patch 4 · state: REPRODUCED", removed="docs/more.md reworded")
    check("patch save: a second fix round in the same file (docs/more.md, after the move) is saved",
          code == 0 and saved(4), out + err)
    write(os.path.join(repo, "src", "pay.py"), "def charge(card):\n    return gateway(card, 5)\n")
    write(os.path.join(repo, "docs", "more.md"), "# More\n- Never charge a card twice (5).\n")
    code, out, err = save(cause="patch 5 · state: REPRODUCED", removed="docs/more.md reworded")
    check("patch save: a third fix round in the same files is refused — the task goes back to the plan as a redesign",
          code == 2 and "third fix round" in err and "docs/more.md" in err and "council patch show 1" in err
          and not saved(5), out + err)
    redesign = "Redesign: charge by idempotency key; the patches moved the race around\n"
    code, out, err = save(cause="patch 5 · state: REPRODUCED", removed="docs/more.md reworded", extra=redesign)
    check("patch save: a Redesign line alone doesn't lift it — the user's go must be on record",
          code == 2 and "third fix round" in err and not saved(5), out + err)
    council(repo, "state", "decision=redesign it with an idempotency key")
    code, out, err = save(cause="patch 5 · state: REPRODUCED", removed="docs/more.md reworded", extra=redesign)
    check("patch save: with the Redesign line and the user's go, the round is saved", code == 0 and saved(5), out + err)
    code, out, err = council(repo, "patch", "show", "1")
    check("patch show: the task's history lists each round with its cause, its removals and the redesign",
          code == 0 and "## Round 5" in out and "redesign: charge by idempotency key" in out
          and "removed: tests/test_pay.py: test_charge_once" in out and "same files as the round before" in out,
          out + err)
    code, out, err = council(repo, "patch", "show", "2")
    check("patch show: a task with no saved round says how to save one", code == 0 and "council patch save 2" in out,
          out + err)
    code, out, err = council(repo, "patch", "save", "x1")
    check("patch save: a word that is no task number is refused with the shape", code == 2 and "task number" in err,
          out + err)
    write(os.path.join(repo, "src", "stopgap.py"),
          "import tempfile\n\n\ndef guard(card):\n    # a workaround for gateway() charging twice\n"
          "    seen = set()  # for now\n    # TODO: take this out until the gateway is fixed\n"
          "    temporary_dir = tempfile.mkdtemp()\n    return seen, temporary_dir, 'hackathon XXX-XXXX'\n")
    write(os.path.join(repo, "docs", "notes.md"), "# Notes\n- TODO: a workaround for now.\n")
    write(os.path.join(run, "report-2.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "2")
    signs = [line for line in out.splitlines() if "patch: sign" in line]
    check("patch save: an added line that says workaround, for now or until … is fixed is a sign for the verifier",
          code == 0 and "sign — workaround words · src/stopgap.py:5" in out
          and "sign — workaround words · src/stopgap.py:6" in out
          and "sign — workaround words · src/stopgap.py:7" in out, out + err)
    check("patch save: an added TODO is a sign of its own, recorded in the task's history",
          "sign — todo · src/stopgap.py:7" in out
          and "- sign: todo · src/stopgap.py:7" in read(os.path.join(run, "patches", "T2.md")), out + err)
    check("patch save: an identifier, a word that only holds one, a mask and a document file are not signs",
          len(signs) == 4 and "stopgap.py:8" not in out and "stopgap.py:9" not in out and "notes.md" not in
          "\n".join(signs), out + err)
    write(os.path.join(repo, "src", "stopgap.py"), read(os.path.join(repo, "src", "stopgap.py"))
          + "\n\ndef settle():\n    time.sleep(2)\n")
    write(os.path.join(run, "report-2.md"), PATCH_HEAD.format(cause="the guard raced the gateway · state: REPRODUCED",
                                                               removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "2")
    check("patch save: a sign on a fix round asks whether it removes the cause or hides the symptom",
          code == 0 and "sign — sleep · src/stopgap.py:13 · time.sleep(2) — for the verifier: does it remove the cause, "
          "or hide the symptom?" in out and "make up for other code" not in out, out + err)
    review = small_council_repo(tmp, "patch-review", "")
    council(review, "run", "open", "council-review")
    code, out, err = council(review, "patch", "save", "1")
    check("patch save: a review run has no build rounds — refused, naming the mode",
          code == 2 and "council-implement" in err, out + err)


@part("gates")
def gates_patch_no_bytecode(tmp):
    """A project with no .gitignore: running its tests leaves Python bytecode (__pycache__/, *.pyc) on disk, untracked
    and not ignored. A round, and the seat's files changed outside a round, never name it; a committed .pyc stays."""
    repo = small_council_repo(tmp, "patch-bytecode", "")
    write(os.path.join(repo, "tally", "parse.py"), "def parse(text):\n    return text\n")
    write(os.path.join(repo, "kept.pyc"), "committed on purpose\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "tally")
    _, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write_plan(run, selected=("task-1", "task-2"))
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build")
    council(repo, "seat", "task-1", "queued")
    write(os.path.join(repo, "tally", "parse.py"), "def parse(text):\n    return text.split()\n")
    write(os.path.join(repo, "tests", "__pycache__", "test_parse.cpython-314.pyc"), "\x00bytecode\n")
    write(os.path.join(repo, "__pycache__", "top.cpython-314.pyc"), "\x00bytecode\n")
    write(os.path.join(repo, "legacy.pyc"), "\x00python 2 bytecode\n")
    write(os.path.join(repo, "kept.pyc"), "rewritten by a test run\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "1")
    record = json.loads(read(os.path.join(run, "patches", "T1-1.json")) or "{}")
    patch = read(os.path.join(run, "patches", "T1-1.patch"))
    check("patch save: a round's diff leaves out interpreter caches — __pycache__/ and *.pyc, untracked, are not in "
          "its files or its patch; a committed .pyc rewritten on disk stays as committed",
          code == 0 and record.get("files") == ["tally/parse.py"] and ".pyc" not in patch and ".pyc" not in out,
          out + err + json.dumps(record))
    council(repo, "seat", "task-1", "done")
    write(os.path.join(repo, "tests", "__pycache__", "test_more.cpython-314.pyc"), "\x00more bytecode\n")
    code, out, err = council(repo, "seat", "task-2", "queued")
    check("seat task-2 queued: bytecode a test run left after the last round is not a file changed outside a round",
          code == 0 and "outside any round" not in err and ".pyc" not in err, out + err)
    # A round saved by a helper from before git.CACHES kept the bytecode in its tree: what is diffed against it leaves
    # the caches out on both sides, so none of them reads as deleted.
    old = os.path.join(tmp, "patch-bytecode-old.index")
    kept = dict(GIT_ENV, GIT_INDEX_FILE=old)
    for words in (("add", "-A"), ("rm", "-r", "-q", "--cached", "--ignore-unmatch", ".council")):
        subprocess.run([GIT, *words], cwd=repo, env=kept, check=True, capture_output=True)
    older = subprocess.run([GIT, "write-tree"], cwd=repo, env=kept, check=True, capture_output=True, text=True)
    saved = os.path.join(run, "patches", "T1-1.json")
    write(saved, read(saved).replace(record.get("tree", "?"), older.stdout.strip()))
    council(repo, "seat", "task-2", "skipped")
    code, out, err = council(repo, "seat", "task-2", "queued")
    check("seat task-2 queued: against a round whose tree still holds bytecode, the caches are no file changed outside "
          "a round", code == 0 and "outside any round" not in err and ".pyc" not in err, out + err)
    write(os.path.join(repo, "tally", "parse.py"), "def parse(text):\n    return text.split(',')\n")
    write(os.path.join(run, "report-2.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "tally/parse.py"))
    code, out, err = council(repo, "patch", "save", "2")
    second = json.loads(read(os.path.join(run, "patches", "T2-1.json")) or "{}")
    shown = council(repo, "patch", "show", "2")
    check("patch save: a round diffed from an older round's tree that holds bytecode lists no cache as deleted, in its "
          "files, its patch or patch show", code == 0 and second.get("files") == ["tally/parse.py"]
          and ".pyc" not in read(os.path.join(run, "patches", "T2-1.patch")) and ".pyc" not in shown[1] + shown[2],
          out + err + json.dumps(second) + shown[1])


@part("gates")
def gates_revert_check(tmp):
    """T5: council check on a build reruns each ok change proof with the task's saved rounds taken off, in a scratch
    copy outside the project (its tests kept), and expects it to fail; a rerun that still passes is REVERT-PASSED,
    exit 1; one that can't be made is said and never counts. Then the receipt's two lines, from the records, just
    before the closing line and in check.md; and each round's history names the gates that went red before it."""
    repo, run = revert_build(tmp, "revert")
    write(os.path.join(repo, "tests", "test_calc.sh"), '[ "$(bash src/calc.sh)" = fixed ] && echo "1 passed"\n')
    council(repo, "gate", "lint", "--", "echo bad; exit 1")
    council(repo, "gate", "lint", "--", "echo bad; exit 1")
    code, out, err = built(repo, run, 1, {"src/calc.sh": "echo fixed\n"}, "tests/test_calc.sh")
    check("revert check fixture: task 1 is saved as round 1", code == 0 and "task 1 round 1 saved" in out, out + err)
    write(os.path.join(repo, "tests", "test_two.sh"), "exit 1\n")         # red for a reason no code change touches
    code, out, err = built(repo, run, 2, {"src/two.sh": "echo new\n", "tests/test_two.sh": "echo '1 passed'\n"},
                           "tests/test_two.sh")
    check("revert check fixture: task 2 is saved", code == 0 and "task 2 round 1 saved" in out, out + err)
    code, out, err = council(repo, "patch", "show", "1")
    check("patch show: a round's history names the gates that went red since the save before it, with how often "
          "(a before-proof meant to fail first is no red gate)",
          code == 0 and "- gates red since the save before: lint ×2" in out and "before-1" not in line_of(out, "red"),
          out + err)
    code, out, err = council(repo, "patch", "show", "2")
    check("patch show: a round with no gate red since the save before says none", code == 0
          and "- gates red since the save before: none" in out, out + err)
    council(repo, "gate", "lint", "--", "echo '1 passed'")
    council(repo, "gate", "--all", "--at", "verify")
    disk = {path: read(os.path.join(repo, path)) for path in ("src/calc.sh", "src/two.sh", "tests/test_two.sh")}
    code, out, err = council(repo, "check")
    lines = out.splitlines()
    check("check: a change proof that passes in the copy with the change on (the control) and fails with its task's "
          "rounds taken off stands, and says so in its row",
          "task 1  proof  ok · test saved: tests/test_calc.sh · revert check: passes in a scratch copy with the change "
          "on, fails with task 1's rounds taken off (exit 1), so the test shows the change" in out, out)
    check("check: a change proof that still passes with its task's rounds taken off is REVERT-PASSED, a problem "
          "naming the next step, and the check exits 1",
          code == 1 and "task 2  proof  REVERT-PASSED" in out and "after-2 still passes with task 2's rounds taken "
          "off (its tests kept)" in out and "run before-2 and after-2 again, then council check" in out
          and "| task 2 | proof | REVERT-PASSED |" in read(os.path.join(run, "check.md")), out + err)
    check("check: the control's and the rerun's outputs are kept under gates/reverted/, and the project's files are "
          "as they were",
          os.path.isfile(os.path.join(run, "gates", "reverted", "after-1.txt"))
          and os.path.isfile(os.path.join(run, "gates", "reverted", "after-1-with-change.txt"))
          and all(read(os.path.join(repo, path)) == text for path, text in disk.items())
          and not os.path.exists(os.path.join(run, "gates", "reverted", "after-1.json")), out)
    check("check: a build's receipt lines come just before the closing check: line, from the gate records and the "
          "state (a build with no decision of the user's says none)",
          len(lines) > 3 and lines[-4] == "Checked by machine: lint: no baseline → pass · unit: pass → pass"
          and lines[-3] == "Not proved: nothing" and lines[-2] == "Your decisions: none"
          and lines[-1].startswith("check: "), out)
    check("check: check.md holds the three receipt lines too",
          "\n\nChecked by machine: lint: no baseline → pass · unit: pass → pass\nNot proved: nothing\n"
          "Your decisions: none\n" in read(os.path.join(run, "check.md")), read(os.path.join(run, "check.md")))

    write(os.path.join(repo, "tests", "test_three.sh"), '[ "$(bash src/three.sh)" = two ] && echo "1 passed"\n')
    write(os.path.join(repo, "src", "three.sh"), "echo one\n")
    built(repo, run, 3, {"src/three.sh": "echo two\n"}, "tests/test_three.sh")
    write(os.path.join(repo, ".gitignore"), "build/\n")
    write(os.path.join(repo, "build", "value.txt"), "fixed\n")             # git ignores it: the copy leaves it out
    write(os.path.join(repo, "tests", "test_five.sh"),
          'grep -q fixed build/value.txt && grep -q five src/five.sh && echo "1 passed"\n')
    built(repo, run, 5, {"src/five.sh": "echo five\n"}, "tests/test_five.sh")
    write(os.path.join(repo, "src", "three.sh"), "echo two  # since\n")    # changed after the last round was saved
    council(repo, "gate", "after-5", "--", "bash tests/test_five.sh")       # task 5's proof, on the files as they are
    write(os.path.join(run, "gates", "before-4.json"), '{"gate": "before-4", "command": "bash tests/test_calc.sh", '
          '"exit": 1, "seconds": 1, "when": "2026-09-16 10:00:00"}\n')
    write(os.path.join(run, "gates", "after-4.json"), '{"gate": "after-4", "command": "bash tests/test_calc.sh", '
          '"exit": 0, "seconds": 1, "when": "2026-09-16 10:00:01"}\n')
    code, out, err = council(repo, "check")
    check("check: a round that won't come off the files on disk is no revert check — said in the row, never a pass "
          "or a problem",
          "task 3  proof  ok · test saved: tests/test_three.sh · revert check not made: task 3 round 1 does not come "
          "off the files on disk cleanly: src/three.sh" in out, out)
    check("check: a task with no saved round is not rerun, and its row reads as before",
          "task 4  proof  ok · test saved: tests/test_calc.sh\n" in out, out)
    check("check: a check that reads a file git ignores passes in the project, but not in the copy with the change "
          "on (the control), so the revert check is not made and no round comes off",
          "task 5  proof  ok · test saved: tests/test_five.sh · revert check not made: the check doesn't pass in a "
          "scratch copy even with the change on (exit 2) — it needs files the copy leaves out" in out
          and not os.path.exists(os.path.join(run, "gates", "reverted", "after-5.txt")), out)
    check("check: Not proved names the revert checks that couldn't be made and the gates run on other files",
          "task 3's revert check: task 3 round 1 does not come off the files on disk cleanly: src/three.sh"
          in line_of(out, "Not proved:")
          and "task 5's revert check: the check doesn't pass in a scratch copy even with the change on (exit 2)"
          in line_of(out, "Not proved:")
          and "gate unit: ran on other files than those on disk now (tree " in line_of(out, "Not proved:"), out)
    review = small_council_repo(tmp, "revert-review", "")
    council(review, "run", "open", "council-review")
    code, out, err = council(review, "check")
    check("check: a run that is not a build prints no receipt line",
          "Checked by machine" not in out and "Not proved" not in out and "Your decisions" not in out, out + err)
    bare = small_council_repo(tmp, "revert-bare", "")
    council(bare, "run", "open", "council-implement")
    code, out, err = council(bare, "check")
    check("check: a build with no gate record quotes the helper's own NOTHING WAS CHECKED words",
          "Checked by machine: NOTHING WAS CHECKED — this project has no automated check configured (no Gates row in "
          in out and "Not proved: nothing" in out, out + err)


@part("gates")
def gates_patch_apply_revert(tmp):
    """T5 (#59): council patch revert takes a saved round off the code root's files and patch apply puts it back,
    the task's last round unless --round names another; each is refused, changing nothing, when the patch won't go
    cleanly, and no record changes."""
    repo, run = revert_build(tmp, "apply")
    write(os.path.join(repo, "tests", "test_calc.sh"), '[ "$(bash src/calc.sh)" = fixed ] && echo "1 passed"\n')
    built(repo, run, 1, {"src/calc.sh": "echo fixed\n"}, "tests/test_calc.sh")
    records = {name: read(os.path.join(run, "patches", name)) for name in os.listdir(os.path.join(run, "patches"))}
    code, out, err = council(repo, "patch", "revert", "1")
    check("patch revert: the task's last round comes off the code root's files, and no record changes",
          code == 0 and read(os.path.join(repo, "src", "calc.sh")) == "echo broken\n"
          and not os.path.exists(os.path.join(repo, "tests", "test_calc.sh")) and "task 1 round 1 taken off" in out
          and {name: read(os.path.join(run, "patches", name)) for name in os.listdir(os.path.join(run, "patches"))}
          == records, out + err)
    code, out, err = council(repo, "patch", "revert", "1")
    check("patch revert: a round already off is refused, naming its files and the next step, nothing changed",
          code == 2 and "patch revert refused, nothing changed: task 1 round 1 doesn't come off" in err
          and "src/calc.sh" in err and "council patch show 1" in err
          and read(os.path.join(repo, "src", "calc.sh")) == "echo broken\n", out + err)
    code, out, err = council(repo, "patch", "apply", "1")
    check("patch apply: the task's last round goes back on the files",
          code == 0 and read(os.path.join(repo, "src", "calc.sh")) == "echo fixed\n"
          and "task 1 round 1 put back on" in out, out + err)
    code, out, err = council(repo, "patch", "apply", "1")
    check("patch apply: a round the files already hold is refused, naming them, nothing changed",
          code == 2 and "patch apply refused, nothing changed" in err and "src/calc.sh" in err
          and "tests/test_calc.sh" in err and read(os.path.join(repo, "src", "calc.sh")) == "echo fixed\n", out + err)
    code, out, err = council(repo, "patch", "revert", "1", "--round", "1")
    first = read(os.path.join(repo, "src", "calc.sh"))
    council(repo, "patch", "apply", "1", "--round", "1")
    check("patch revert|apply --round: the round named comes off, and goes back on",
          code == 0 and first == "echo broken\n" and read(os.path.join(repo, "src", "calc.sh")) == "echo fixed\n",
          out + err)
    write(os.path.join(repo, "src", "calc.sh"), "echo fixed, then changed\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="it was not fixed enough · state: OBSERVED",
                                                              removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: after a revert and an apply, the next round diffs from the last saved round as before",
          code == 0 and "task 1 round 2 saved" in out and "1 file(s), +1 −1" in out, out + err)
    for words, want in ((("patch", "revert", "2"), "task 2 has no saved rounds — council patch save 2"),
                        (("patch", "revert", "1", "--round", "5"), "task 1 has no round '5' — its saved rounds are 1, 2"),
                        (("patch", "apply", "1", "--base", "HEAD"), "patch apply doesn't take --base"),
                        (("patch", "show", "1", "--round", "1"), "patch show doesn't take --round"),
                        (("patch", "undo", "1"), "patch apply|revert <task> [--round <r>]"),
                        (("check", "--round", "1"), "check doesn't take --round — see: council help"),
                        (("gate", "x", "--round", "1"), "gate doesn't take --round — see: council help")):
        code, out, err = council(repo, *words)
        check("%s: refused, naming the next step" % " ".join(words), code == 2 and want in err, out + err)


@part("gates")
def gates_repair_counts_the_running_task(tmp):
    """FR-4: while an inserted fix task's build seat runs, a red gate is an attempt of that task, not of the task
    next: still names; with no build seat running, next: names the task, as before."""
    rows = "| unit | `echo 'FAILED tests/test_x.py::test_a'; exit 1` | verify | yes | ok | `true` | none | - |\n"
    repo = small_council_repo(tmp, "repair-running-task", rows)
    run = council(repo, "run", "open", "council-implement")[1].strip()
    write_plan(run, selected=("task-2", "task-3"))
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "next=task 2: charge once")
    council(repo, "seat", "task-3", "queued")
    council(repo, "seat", "task-3", "running", "agent=x3")
    code, out, err = council(repo, "gate", "unit")
    check("gate: a red gate while task-3's build seat runs is task 3's attempt, though next: names task 2",
          code == 1 and "repair: task T3 attempt 1" in out and "T2" not in out, out + err)
    council(repo, "seat", "task-3", "failed")
    code, out, err = council(repo, "gate", "unit")
    check("gate: with no build seat running, the task next: names counts it, as before",
          code == 1 and "repair: task T2" in out, out + err)


@part("gates")
def gates_patch_commented_out(tmp):
    """CODE-PROOF-5: in code, an added comment is no move — commenting out an assertion or a whole test is a removal
    the head's Removed line must name, and a sign for the verifier; a Markdown rule moved still is no removal."""
    test = "def test_f():\n    assert f() == 2\n\n\ndef test_g():\n    assert f() > 1\n"
    repo, run = comment_build(tmp, "patch-commented", {"src/m.py": "def f():\n    return 2\n", "tests/test_m.py": test},
                              ["src/m.py", "tests/test_m.py"])
    write(os.path.join(repo, "tests", "test_m.py"), "def test_f():\n    # assert f() == 2\n    pass\n\n\n"
          "# def test_g():\n#     assert f() > 1\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: an assertion and a whole test commented out with Removed: none are refused, each named",
          code == 2 and "assertion removed" in err and "tests/test_m.py:2" in err and "test removed" in err
          and "test_g" in err and not os.path.exists(os.path.join(run, "patches", "T1-1.patch")), out + err)
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", extra="",
                                                              removed="tests/test_m.py: test_g, and test_f's assert"))
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: named in Removed, the round is saved, each commented-out check a sign for the verifier",
          code == 0 and "sign — commented-out check · tests/test_m.py:2" in out
          and "sign — commented-out check · tests/test_m.py:6" in out, out + err)


@part("gates")
def gates_patch_non_ascii_names(tmp):
    """CODE-PROOF-10, UP-3, UP-8: a round on files named outside ASCII records them as written — not git's octal
    escapes — so its own files are inside its slice, and patch revert|apply names them, whatever git's locale."""
    names = ["src/calcü.py", "tests/test_calcü.py"]
    repo, run = comment_build(tmp, "patch-non-ascii", {names[0]: "x = 1\n"}, names)
    write(os.path.join(repo, names[0]), "x = 2\n")
    write(os.path.join(repo, names[1]), "def test_x():\n    assert True\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "1")
    record = json.loads(read(os.path.join(run, "patches", "T1-1.json")) or "{}")
    check("patch save: files named outside ASCII are recorded as written, and inside their own task's slice",
          code == 0 and record.get("files") == names and record.get("outside") == [] and "outside task 1" not in out
          and "\\303" not in read(os.path.join(run, "patches", "T1.md")), out + err)
    code, out, err = council(repo, "patch", "revert", "1")
    check("patch revert: a round on such files comes off, naming them as written",
          code == 0 and "src/calcü.py" in out and read(os.path.join(repo, names[0])) == "x = 1\n", out + err)
    german = {"LANG": "de_DE.UTF-8", "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de"}
    code, out, err = council(repo, "patch", "revert", "1", env=german)
    check("patch revert: refused under a German locale, it still names the files that won't come off",
          code == 2 and "src/calcü.py" in err and "nothing changed" in err, out + err)


@part("gates")
def gates_patch_save_again_and_hold(tmp):
    """PROSE-6, FR-3: a second patch save by the builder at work, before its seat is recorded done, replaces the round
    it saved — no Cause, no fix round; one saved after the seat ran again is a fix round. patch hold takes a stopped
    builder's edits in no round off the files into patches/T<n>-held.patch, the pack names it, and patch apply
    --held puts them back, all or nothing."""
    repo, run = comment_build(tmp, "patch-again", {"src/pay.py": "def charge():\n    return 1\n"},
                              ["src/pay.py", "tests/test_pay.py"])
    patch_file = lambda n: os.path.join(run, "patches", "T1-%d.patch" % n)   # noqa: E731
    council(repo, "seat", "task-1", "queued")
    council(repo, "seat", "task-1", "running", "agent=b1")
    write(os.path.join(repo, "src", "pay.py"), "def charge():\n    return 2\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    council(repo, "patch", "save", "1")
    write(os.path.join(repo, "src", "pay.py"), "def charge():\n    return 3\n")
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: saved again by the builder at work, the round replaces its round 1 — no Cause asked, no round 2",
          code == 0 and "task 1 round 1 saved" in out and "replaces the round 1" in out
          and not os.path.exists(patch_file(2)) and "+    return 3" in read(patch_file(1))
          and "return 2" not in read(patch_file(1)), out + err)
    council(repo, "seat", "task-1", "done", "tokens=20000")
    time.sleep(1.1)                       # the stream's times are to the second: the next dispatch starts later
    council(repo, "seat", "task-1", "queued")
    council(repo, "seat", "task-1", "running", "agent=b2")
    write(os.path.join(repo, "src", "pay.py"), "def charge():\n    return 4\n")
    code, out, err = council(repo, "patch", "save", "1")
    check("patch save: a save after the seat was recorded done and ran again is a fix round — it needs its Cause",
          code == 2 and "round 2 of task 1 is a fix: name its cause" in err, out + err)

    write(os.path.join(repo, "tests", "test_pay.py"), "def test_charge():\n    assert charge() == 4\n")
    code, out, err = council(repo, "patch", "hold", "1")
    held = os.path.join(run, "patches", "T1-held.patch")
    check("patch hold: the edits in no round are written to T1-held.patch and taken off the files, each named",
          code == 0 and os.path.isfile(held) and "src/pay.py" in out and "tests/test_pay.py" in out
          and read(os.path.join(repo, "src", "pay.py")) == "def charge():\n    return 3\n"
          and not os.path.exists(os.path.join(repo, "tests", "test_pay.py")), out + err)
    code, out, err = council(repo, "patch", "hold", "1")
    check("patch hold: with nothing to hold it says so, naming the held edits, and exits 0",
          code == 0 and "nothing to hold for task 1" in out and "council patch apply 1 --held" in out, out + err)
    code, pack, err = council(repo, "context", "build", "task-1")
    check("context build: a task with held edits says so in one line, naming patch apply --held",
          code == 0 and len([line for line in pack.splitlines() if "council patch apply 1 --held" in line]) == 1,
          pack + err)
    code, out, err = council(repo, "patch", "apply", "1", "--held")
    check("patch apply --held: the held edits go back on the files and their file is removed",
          code == 0 and read(os.path.join(repo, "src", "pay.py")) == "def charge():\n    return 4\n"
          and os.path.isfile(os.path.join(repo, "tests", "test_pay.py")) and not os.path.exists(held), out + err)
    council(repo, "patch", "hold", "1")
    write(os.path.join(repo, "src", "pay.py"), "def charge():\n    return 5\n")
    code, out, err = council(repo, "patch", "apply", "1", "--held")
    check("patch apply --held: edits that no longer go on cleanly are refused, naming the file and the next step, "
          "nothing changed", code == 2 and "src/pay.py" in err and "T1-held.patch" in err and "git apply" in err
          and os.path.isfile(held) and read(os.path.join(repo, "src", "pay.py")) == "def charge():\n    return 5\n"
          and not os.path.exists(os.path.join(repo, "tests", "test_pay.py")), out + err)
    for words, want in ((("patch", "apply", "2", "--held"), "task 2 has no held edits"),
                        (("patch", "save", "1", "--held"), "patch save doesn't take --held"),
                        (("patch", "hold", "1", "--round", "1"), "patch hold doesn't take --round")):
        code, out, err = council(repo, *words)
        check("%s: refused, naming the next step" % " ".join(words), code == 2 and want in err, out + err)


@part("gates")
def gates_just_me_tree(tmp):
    """F1: council sharing just-me puts /.council/ in .git/info/exclude, and the files' tree was taken with a git add
    whose pathspec named that ignored folder: git refused, so no gate kept a tree and patch save could not run. On a
    just-me council a gate keeps the same tree a team council's gives, a green on it is not run again, and a build
    round is saved."""
    repo = small_council_repo(tmp, "just-me-tree",
        "| tests | `echo run >> ../just-me-tests.log && echo '3 passed'` | grounding, verify | yes | ok | `true` | none "
        "| - |\n")
    write(os.path.join(repo, ".council", "plans", "a.md"), "# Plan\n\n## Task Sequence\n### 1. Edit a\n| | |\n"
          "|---|---|\n| **Owner** | `a.txt` |\n| **Touches** | `a.txt` |\n")
    git(repo, "rm", "-r", "-q", "--cached", ".council")
    git(repo, "commit", "-q", "-m", "the council is no project file")
    count = lambda: read(os.path.join(tmp, "just-me-tests.log")).count("run")      # noqa: E731 — how often tests ran
    run = council(repo, "run", "open", "council-implement")[1].strip()
    write_plan(run)
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/a.md")
    tree = lambda: json.loads(read(os.path.join(run, "gates", "tests.json")) or "{}").get("tree", "")   # noqa: E731
    council(repo, "gate", "tests")
    team = tree()
    code, out, err = council(repo, "sharing", "just-me")
    ignored = subprocess.run([GIT, "-C", repo, "check-ignore", "-q", ".council/council.config.md"]).returncode == 0
    check("sharing just-me: git ignores .council/ from here on", code == 0 and ignored, out + err)
    code, out, err = council(repo, "gate", "tests")
    check("gate on a just-me council: the verdict keeps the files' tree, the very one a team council's gives",
          code == 0 and re.fullmatch("[0-9a-f]{40,64}", tree()) and tree() == team and count() == 2,
          "team %r, just me %r · %s" % (team, tree(), out + err))
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all on a just-me council: a green on the same tree is not run again, as on a team council",
          code == 0 and count() == 2 and "gate tests: green on the same files already — chair ran it" in out, out + err)
    write(os.path.join(repo, "a.txt"), "a, edited\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "1")
    patch = read(os.path.join(run, "patches", "T1-1.patch"))
    check("patch save on a just-me council: the round is saved, its patch holding the change and no council file",
          code == 0 and "task 1 round 1 saved" in out and "+a, edited" in patch and ".council" not in patch, out + err)


@part("gates")
def gates_revert_check_keeps_the_check(tmp):
    """CODE-PROOF-1, UP-1, CODE-PROOF-2: the revert check keeps every round file its after-command names, test-named
    or not, a renamed test under its new name, so a rerun never fails for want of the check itself; and a change
    proof whose after-check ran no test is NOTHING-RAN, never ok."""
    repo, run = revert_build(tmp, "keeps")
    write(os.path.join(repo, "tests", "test_old.sh.base"), 'grep -q "echo" src/two.sh && echo "1 passed"\n')
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test kept under another name")
    write(os.path.join(repo, "verify_task.sh"), 'nosuch_tool_in_the_script || exit 1\n')    # red: a bug of its own
    built(repo, run, 1, {"verify_task.sh": 'echo "1 passed"\n', "src/calc.sh": "echo broken  # a comment\n"},
          "verify_task.sh")
    council(repo, "gate", "before-2", "--", "cat tests/test_new.sh >/dev/null && bash tests/test_new.sh")
    write(os.path.join(repo, "tests", "test_new.sh"), read(os.path.join(repo, "tests", "test_old.sh.base")))
    os.remove(os.path.join(repo, "tests", "test_old.sh.base"))      # renamed by the round
    write(os.path.join(repo, "src", "two.sh"), "echo old  # a comment\n")
    council(repo, "gate", "after-2", "--", "cat tests/test_new.sh >/dev/null && bash tests/test_new.sh")
    write(os.path.join(run, "report-2.md"), PATCH_HEAD.format(cause="none", removed="none", extra=""))
    code, out, err = council(repo, "patch", "save", "2")
    check("revert check fixture: task 2's round renames a committed test", code == 0 and "task 2 round 1 saved" in out
          and "tests/test_new.sh" in read(os.path.join(run, "patches", "T2-1.patch")), out + err)
    write(os.path.join(repo, "tests", "test_none.sh"), "exit 1\n")
    built(repo, run, 3, {"src/three.sh": "echo three\n", "tests/test_none.sh": 'echo "ok  pkg 0.01s [no tests to '
                                                                                'run]"\n'}, "tests/test_none.sh")
    code, out, err = council(repo, "check")
    check("check: a proof whose check is a new file not named like a test keeps it in the copy, so a change the check "
          "doesn't need still passes with the rounds off: REVERT-PASSED, never ok",
          code == 1 and "task 1  proof  REVERT-PASSED" in out and "task 1  proof  ok" not in out, out + err)
    check("check: a test the round renamed is kept under its new name, so the rerun runs it: REVERT-PASSED",
          "task 2  proof  REVERT-PASSED" in out and "can't open" not in read(os.path.join(run, "gates", "reverted",
                                                                                         "after-2.txt")), out)
    check("check: a change proof whose after-check ran no test is NOTHING-RAN and counts as broken",
          "task 3  proof  NOTHING-RAN" in out and "3 broken" in line_of(out, "fix(es) proved"), out)


@part("gates")
def gates_revert_check_stale(tmp):
    """FR-7, CODE-PROOF-3: an earlier task's rounds come off after the later tasks' on the same lines, so both
    revert checks are made; code broken after a proof ran reads AFTER-STALE (broken, exit 1) when the control fails
    on the files now, a later change to other files leaves an earlier proof ok, and a proof with no saved round or
    an ad-hoc gate that ran on other files is named under Not proved."""
    repo, run = revert_build(tmp, "stale")
    write(os.path.join(repo, "tests", "test_one.sh"), 'grep -q fixed src/calc.sh && echo "1 passed"\n')
    built(repo, run, 1, {"src/calc.sh": "echo fixed\n"}, "tests/test_one.sh")
    write(os.path.join(repo, "tests", "test_two.sh"), 'grep -q again src/calc.sh && grep -q a a.txt && echo "1 '
          'passed"\n')
    built(repo, run, 2, {"src/calc.sh": "echo fixed again\n"}, "tests/test_two.sh")
    council(repo, "gate", "smoke", "--", 'grep -q again src/calc.sh && echo "1 passed"')
    code, out, err = council(repo, "check")
    check("check: two tasks on the same line — the later task's rounds come off first, so both revert checks are "
          "made and both proofs stand",
          code == 0 and "task 1  proof  ok" in out and "fails with task 1's rounds taken off" in out
          and "task 2  proof  ok" in out and "fails with task 2's rounds taken off" in out
          and "revert check not made" not in out, out + err)
    write(os.path.join(repo, "tests", "test_three.sh"), 'grep -q three src/three.sh && echo "1 passed"\n')
    council(repo, "gate", "before-3", "--", "bash tests/test_three.sh")
    write(os.path.join(repo, "src", "three.sh"), "echo three\n")
    council(repo, "gate", "after-3", "--", "bash tests/test_three.sh")
    write(os.path.join(repo, "a.txt"), "b\n")             # after the proofs ran: a file no round touched
    code, out, err = council(repo, "check")
    check("check: a proof whose after-check passed on other files and fails on the files now is AFTER-STALE, "
          "naming the gate to run again, and the check exits 1",
          code == 1 and "task 2  proof  AFTER-STALE" in out and "after-2 passed on other files and fails on the files "
          "as they are now" in out and "run council gate after-2 again" in out, out + err)
    check("check: an earlier proof whose control still passes on the files now stays ok",
          "task 1  proof  ok" in out and "fails with task 1's rounds taken off" in out, out)
    unproved = line_of(out, "Not proved:")
    check("check: Not proved names a proof with no saved round and an ad-hoc gate that ran on other files",
          "task 3: after-3 ran on other files than those on disk now (tree " in unproved
          and "gate smoke: ran on other files than those on disk now (tree " in unproved
          and "needs files the copy leaves out" not in unproved, out)


@part("gates")
def gates_reuse_sees_the_bytes(tmp):
    """CODE-PROOF-4, UP-2, CODE-PROOF-9, CODE-PROOF-6: gate --all may run a gate again needlessly, never take a
    green wrongly — a CRLF-only edit under core.autocrlf, a .gitattributes text rule, a submodule with changed or
    new files, or a Covers path that matches no file means it runs; and a suite whose every test was skipped is a
    pass with nothing run."""
    repo = small_council_repo(tmp, "bytes",
        "| crlf | `echo run >> ../bytes.log && cmp -s src/a.txt lf.txt && echo '1 passed'` | verify | yes | ok "
        "| `true` | none | - |\n")
    count = lambda: read(os.path.join(tmp, "bytes.log")).count("run")      # noqa: E731 — how often the gate ran
    git(repo, "config", "core.autocrlf", "true")
    write(os.path.join(repo, "src", "a.txt"), "ok\n")
    write(os.path.join(repo, "lf.txt"), "ok\n")
    council(repo, "run", "open", "council-review")
    council(repo, "gate", "--all", "--at", "verify")
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a green on the same bytes is taken, and the line says ignored files are not compared",
          count() == 1 and "gate crlf: green on the same files already" in out
          and "ignored files are not compared" in out, out + err)
    with open(os.path.join(repo, "src", "a.txt"), "wb") as f:
        f.write(b"ok\r\n")
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a line-end-only edit under core.autocrlf=true runs the gate again (and it fails)",
          count() == 2 and code == 1 and "gate crlf: FAIL" in out, out + err)
    write(os.path.join(repo, "src", "a.txt"), "ok\n")
    write(os.path.join(repo, ".gitattributes"), "* text=auto\n")
    council(repo, "gate", "--all", "--at", "verify")
    with open(os.path.join(repo, "src", "a.txt"), "wb") as f:
        f.write(b"ok\r\n")
    code, out, err = council(repo, "gate", "--all", "--at", "verify")
    check("gate --all: a line-end-only edit under a .gitattributes text rule runs the gate again",
          count() == 4 and "gate crlf: FAIL" in out, out + err)

    sub = new_repo(tmp, "bytes-lib")
    write(os.path.join(sub, "lib.txt"), "lib\n")
    git(sub, "add", "-A")
    git(sub, "commit", "-q", "-m", "lib")
    outer = small_council_repo(tmp, "bytes-outer",
        "| sub | `echo run >> ../bytes-sub.log && grep -q lib vendor/lib.txt && echo '1 passed'` | verify | yes | ok "
        "| `true` | none | - | |\n"
        "| typo | `echo run >> ../bytes-typo.log && grep -q ok src/b.txt && echo '1 passed'` | verify | no | ok "
        "| `true` | none | - | scr/ |\n")
    write(os.path.join(outer, ".council", "council.config.md"), read(os.path.join(outer, ".council",
          "council.config.md")).replace("| Needs |\n|---|---|---|---|---|---|---|---|\n",
                                        "| Needs | Covers |\n|---|---|---|---|---|---|---|---|---|\n"))
    write(os.path.join(outer, "src", "b.txt"), "ok\n")
    git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub.replace("\\", "/"), "vendor")
    git(outer, "add", "-A")
    git(outer, "commit", "-q", "-m", "a submodule")
    subs = lambda: read(os.path.join(tmp, "bytes-sub.log")).count("run")      # noqa: E731
    typos = lambda: read(os.path.join(tmp, "bytes-typo.log")).count("run")    # noqa: E731
    council(outer, "run", "open", "council-review")
    council(outer, "gate", "--all", "--at", "verify")
    write(os.path.join(outer, "vendor", "lib.txt"), "changed\n")
    code, out, err = council(outer, "gate", "--all", "--at", "verify")
    check("gate --all: a submodule with a changed file has no tree, so its gate runs again (and fails)",
          subs() == 2 and "gate sub: FAIL" in out, out + err)
    git(os.path.join(outer, "vendor"), "checkout", "-q", "--", ".")
    council(outer, "gate", "--all", "--at", "verify")
    write(os.path.join(outer, "vendor", "new.txt"), "new\n")
    code, out, err = council(outer, "gate", "--all", "--at", "verify")
    check("gate --all: a submodule with a new file has no tree either, so its gate runs again",
          subs() == 4 and "gate sub: green" not in out, out + err)
    os.remove(os.path.join(outer, "vendor", "new.txt"))
    council(outer, "gate", "--all", "--at", "verify")
    ran = typos()
    write(os.path.join(outer, "src", "b.txt"), "bad\n")
    code, out, err = council(outer, "gate", "--all", "--at", "verify")
    check("gate --all: a Covers path that matches no file never takes a green: the gate runs (and fails)",
          typos() == ran + 1 and "gate typo: FAIL" in out and "not rerun" not in line_of(out, "gate typo"), out + err)

    for name, said in (("skip-pytest", 'echo "======= 12 skipped in 0.03s ======="'),
                       ("skip-unittest", 'printf "Ran 3 tests in 0.000s\\n\\nOK (skipped=3)\\n"'),
                       ("skip-jest", 'printf "Tests:       4 skipped, 4 total\\n"')):
        code, out, err = council(repo, "gate", name, "--", said)
        check("gate: a suite whose every test was skipped is a pass with nothing run (%s)" % name,
              code == 0 and "gate %s: pass — but nothing ran" % name in out, out + err)
    code, out, err = council(repo, "gate", "some-skipped", "--", 'echo "== 2 passed, 1 skipped in 0.1s =="')
    check("gate: some tests skipped and some passed is a plain pass",
          code == 0 and "gate some-skipped: pass (exit 0" in out, out + err)


@part("requests")
def check_just_me_hygiene(tmp):
    """On a just-me council nothing teammates read may cite the council (references/run/sharing.md). A real build
    left "(ruling 1)" in a Swift comment. A build's council check reads what that build added — its added lines,
    files it left untracked, commit messages not yet pushed, a PR body drafted in the run — and names each council
    reference, counted apart from citations. Earlier work on the branch, a plan or review run, and ordinary code
    that looks alike are left be: they once failed a plan run's check on text no run of it wrote."""
    repo = new_repo(tmp, "sharedtext")
    cfg = os.path.join(repo, ".council", "council.config.md")
    write(cfg, "# Council config — hygiene\n\n## Run preferences\n- sharing: just me\n")
    append(os.path.join(repo, ".git", "info", "exclude"), ".council/\n")
    write(os.path.join(repo, "ios", "Notebook.swift"), "import Foundation\n\nstruct Notebook {\n    var pages: [Page] = []\n}\n")
    write(os.path.join(repo, "web", "geo.js"), "export function inner(D) {\n  return D - 1;\n}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "checkout", "-q", "-b", "feature")
    # Work on the branch from before the build: its lines, its message and an old untracked note name the
    # council, but no run of this branch's build wrote them.
    write(os.path.join(repo, "ios", "Old.swift"), "// Kept from plan task 2 (ruling 4)\nlet old = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Earlier work (task 2)")
    scratch = os.path.join(repo, "SCRATCH.md")
    write(scratch, "# Scratch\nNotes on verify-1 and D-3\n")
    hour_ago = time.time() - 3600
    os.utime(scratch, (hour_ago, hour_ago))
    for mode in ("council-plan", "council-review"):
        code, other, _ = council(repo, "run", "open", mode)
        other = other.strip()
        write(os.path.join(other, "synthesis.md"), "# Synthesis\n## Index\n(none) — nothing found\n")
        write(os.path.join(other, "pr-body.md"), "The proof is in verify-2.\n")
        code, out, err = council(repo, "check")
        check("check (just me): a %s run writes no shared text, so nothing is scanned and its check passes" % mode,
              code == 0 and "hygiene" not in out and "in shared text" not in out, out + err)
        council(repo, "run", "close", "--status", "abandoned")
    code, run, _ = council(repo, "run", "open", "council-implement")
    run = run.strip()
    write(os.path.join(run, "gates", "before-1.json"),
          '{"gate": "before-1", "command": "test -f ios/Notebook.swift", "exit": 1, "seconds": 0, "when": "2026-10-08 10:00:00"}\n')
    write(os.path.join(run, "gates", "after-1.json"),
          '{"gate": "after-1", "command": "test -f ios/Notebook.swift", "exit": 0, "seconds": 0, "when": "2026-10-08 10:01:00"}\n')
    time.sleep(1.1)                                   # files the build writes are newer than its opened: second
    append(os.path.join(repo, "ios", "Notebook.swift"), "\n".join([
        "// Keep the folder when the last page goes (ruling 1)",              # 6: hit
        "func trim(_ D: Int) -> Int { return D-1 }",                          # 7: code, not an id
        "let F = 3; let x = F-1 // the last index",                           # 8: code, and a comment with no id
        "// Decided in D-2: pages are saved one file each",                   # 9: hit
        "/* see .council/runs/2026-01-02-030405-implement/verify-3.md */",    # 10: hit
        "// Step 1: load the pages. Task { await load() }",                   # 11: no
        'let url = "https://example.com/D-1"',                                # 12: no (a URL, not a comment)
        'func verifyEmail() -> String { "verify-email" }',                    # 13: no
        "// Caches each page's strokes (task 4)",                             # 14: hit
        "// Today 2026-10-08: task 1 is overdue, verify step 1 passes",       # 15: no
        "let ids = tasks[1] + F-2",                                           # 16: no
        ""]))
    git(repo, "add", "ios/Notebook.swift")             # the old note stays untracked
    git(repo, "commit", "-q", "-m", "Trim empty pages (ruling 2)")
    remote = os.path.join(tmp, "sharedtext-remote.git")
    git(tmp, "init", "-q", "--bare", remote)
    git(repo, "remote", "add", "origin", remote)
    git(repo, "push", "-q", "-u", "origin", "feature")   # that message is out now; it can't be changed
    append(os.path.join(repo, "web", "geo.js"), "\n".join([
        "// Falls back to the slow path, see AP-2",                           # 4: hit
        "const span = [D-1, F-2];",                                           # 5: no
        "/* EC-4: an empty page has no strokes */",                           # 6: hit
        'function verify2() { return "verify-2fa"; }',                         # 7: no
        ""]))
    git(repo, "add", "web/geo.js")
    git(repo, "commit", "-q", "-m", "Skip the slow path (ruling 3)")
    write(os.path.join(repo, "NOTES.md"), "# Notes\nThe save follows plan task 3.\nA page with no strokes is skipped.\n")
    write(os.path.join(run, "pr-body.md"), "Saves each page on its own.\nThe proof is in verify-2.\n")
    code, out, err = council(repo, "check")
    lines = [l for l in out.splitlines() if l.startswith("hygiene  ")]
    want = ["ios/Notebook.swift:6", "ios/Notebook.swift:9", "ios/Notebook.swift:10", "ios/Notebook.swift:14",
            "web/geo.js:4", "web/geo.js:6", "NOTES.md:2", "PR body pr-body.md:2"]
    places = [l.split("  ")[1] for l in lines]
    check("check (just me): in a build, each council reference in the lines it added, the files it left untracked "
          "and the drafted PR body is named with its file:line, and check fails",
          code == 1 and all(w in places for w in want) and "a council ruling" in line_of(out, "ios/Notebook.swift:6 ")
          and "say it in plain words" in lines[0] if lines else False, out + err)
    check("check (just me): the build's own commit messages are read, but not one already pushed",
          "Skip the slow path (ruling 3)" in out and "Trim empty pages (ruling 2)" not in out, out)
    check("check (just me): work from before the build opened is not its own — an earlier commit's lines and message, "
          "an untracked note older than the run",
          not any(p.startswith("ios/Old.swift") or p.startswith("SCRATCH.md") for p in places)
          and "Earlier work (task 2)" not in out, "\n".join(lines))
    check("check (just me): code that only looks alike is left alone — D-1 as a subtraction, a URL, verifyEmail, "
          "Task { }, a date, 'task 1' in passing, verify-2fa",
          not any(p in places for p in ("ios/Notebook.swift:7", "ios/Notebook.swift:8", "ios/Notebook.swift:11",
                                         "ios/Notebook.swift:12", "ios/Notebook.swift:13", "ios/Notebook.swift:15",
                                         "ios/Notebook.swift:16", "web/geo.js:5", "web/geo.js:7", "NOTES.md:3"))
          and len(places) == len(want) + 1, "\n".join(lines))
    summary = line_of(out, " items, ")
    finished = [e for e in events(run) if e[3] == "verification.finished"]
    check("check (just me): the hits land in check.md, and are counted apart from citations — the summary says "
          "0 broken and 9 council references, and the event carries hygiene=9",
          "| hygiene | ios/Notebook.swift:6 |" in read(os.path.join(run, "check.md"))
          and "1 items, 0 broken" in summary and "9 council reference(s) in shared text (just me)" in summary
          and bool(finished) and finished[-1][5] == "failed" and "broken=0" in finished[-1][6]
          and "hygiene=9" in finished[-1][6], out + str(finished[-1:]))
    state = os.path.join(run, "session-state.md")
    write(state, re.sub(r"(?m)^start-head:.*$", "start-head:", read(state)))
    code, out, err = council(repo, "check")
    places = [l.split("  ")[1] for l in out.splitlines() if l.startswith("hygiene  ") and "  " in l[9:]]
    check("check (just me): a build with no recorded start reads only uncommitted work and the PR body, and says so",
          code == 1 and "no recorded start" in out and sorted(places) == ["NOTES.md:2", "PR body pr-body.md:2"], out)
    write(state, re.sub(r"(?m)^(opened: \S+ \d\d:\d\d):\d\d$", r"\1", read(state)))     # an older helper's stamp
    code, out, err = council(repo, "check")
    places = [l.split("  ")[1] for l in out.splitlines() if l.startswith("hygiene  ") and "  " in l[9:]]
    check("check (just me): a run whose opened: has no seconds still counts only the untracked files newer than "
          "the run — the hour-old note is not the build's",
          code == 1 and sorted(places) == ["NOTES.md:2", "PR body pr-body.md:2"] and "opened: " in read(state)
          and not re.search(r"(?m)^opened: .*:\d\d:\d\d$", read(state)), out)
    write(cfg, "# Council config — hygiene\n\n## Run preferences\n- sharing: team\n")
    code, out, err = council(repo, "check")
    check("check (team): a team council may cite its files, so nothing is scanned and the check passes",
          code == 0 and "hygiene  " not in out and "in shared text" not in out, out + err)


@part("lifecycle")
def runs_close_keeps_audit(tmp):
    # Issue 53: the close printed the audit's FAILs and kept nothing, so a later session could not see how a run
    # closed. It now keeps the whole report as <run>/audit.md, names it on the close line, the closing card and
    # council run status, and a close again rewrites it. Issue 54: an agent seat with no token figure is a FAIL
    # in that audit, said at the close.
    r = new_repo(tmp, "keep-audit")
    write(os.path.join(r, ".council", "council.config.md"), "# Council config\n")
    rn = council(r, "run", "open", "council-review")[1].strip().splitlines()[-1]
    name = os.path.basename(rn)
    write_plan(rn, selected=("chair", "w1", "w2", "w3"))
    to_deliver(r)
    council(r, "seat", "w1", "done", "agent=a1", "tokens=20000")
    council(r, "seat", "w2", "done", "agent=agent-two-id")
    council(r, "seat", "w3", "done", "agents=0")
    code, out, err = council(r, "run", "close")
    kept = os.path.join(rn, "audit.md")
    body = read(kept) if os.path.isfile(kept) else ""
    lines = out.splitlines()
    fail = [line for line in lines if line.startswith("  FAIL  Token figures:")]
    check("run close: the audit is kept as <run>/audit.md, and the close line names the path",
          code == 0 and os.path.isfile(kept) and any(line.startswith("audit: ") and "every item, kept: " + rn + "/audit.md" in line
                                                     for line in lines), out + err)
    check("run close: audit.md holds every line the audit gave — FAIL, warn and pass — the closing card as not checked yet, "
          "and says it was saved by the close",
          "  FAIL  Every seat on record:" in body and "  pass  Closed after Deliver:" in body
          and "Saved as audit.md by council run close" in body
          and "Read-only: nothing was written." not in body, body)
    check("run close: every FAIL of audit.md is the one the close printed, whole",
          [l for l in body.splitlines() if l.startswith("  FAIL  ")] == [l for l in lines if l.startswith("  FAIL  ")], body)
    check("run close: a seat that ran as an agent with no usage report is a FAIL, named with its agent and the fix; a "
          "seat with tokens and one declared agents=0 are not",
          len(fail) == 1 and "w2 (agent agent-two-" in fail[0] and "finished with no usage report" in fail[0]
          and "w1" not in fail[0] and "w3" not in fail[0] and "council correct <seat> tokens=<exact>" in fail[0]
          and fail[0] in body, out)
    check("run close: no temporary file is left in the run folder",
          not [f for f in os.listdir(rn) if f.startswith(".council-audit-")], str(os.listdir(rn)))
    code, out, err = council(r, "status", "--run", name)
    check("status: the closing card's audit line names the saved audit",
          code == 0 and "Audit: runs/%s/audit.md" % name in out, out + err)
    code, out, err = council(r, "status", "--run", name, "--widget")
    check("status --widget: the closing card shows the audit line too", code == 0 and "runs/%s/audit.md" % name in out, out + err)
    code, out, err = council(r, "run", "status", "--all")
    check("run status: a run with a saved audit names its path on its line",
          code == 0 and any(name in line and line.endswith("audit: runs/%s/audit.md" % name) for line in out.splitlines()),
          out + err)
    # A close again rewrites the file whole: a run paused, resumed, its missing figure found, closed complete.
    rp = council(r, "run", "open", "council-review")[1].strip().splitlines()[-1]
    write_plan(rp, selected=("chair", "w1"))
    to_deliver(r)
    council(r, "seat", "w1", "done", "agent=a9")
    council(r, "run", "close", "--status", "paused")
    paused = read(os.path.join(rp, "audit.md"))
    council(r, "run", "resume", "--run", os.path.basename(rp))
    council(r, "seat", "w1", "done", "agent=a9", "tokens=18000")
    code, out, err = council(r, "run", "close")
    again = read(os.path.join(rp, "audit.md"))
    check("run close: closing again rewrites audit.md whole — the pause's file read paused, the new one reads complete "
          "with its figure on record",
          code == 0 and "(council-review, paused)" in paused and "(council-review, complete)" in again
          and "  pass  Token figures: every agent run's tokens are on record" in again
          and "every item, kept: " + rp + "/audit.md" in out, out + err + again[:300])
    # Without a saved audit the card says how to read the run, as the card of a run closed before this did.
    os.remove(kept)
    code, out, err = council(r, "status", "--run", name)
    check("status: with no audit saved, the card says so and names the command that reads the run",
          code == 0 and "Audit: none saved: council run audit --run %s" % name in out, out + err)
    # With no Python a run does not open: the launcher refuses with the command's label (D24).
    dirs = [os.path.dirname(shutil.which(t)) for t in ("bash", "git") if shutil.which(t)]
    bare_path = os.pathsep.join(dict.fromkeys(dirs))
    if len(dirs) == 2 and not (shutil.which("python", path=bare_path) or shutil.which("python3", path=bare_path)):
        code, out, err = council(r, "run", "open", "council-review", "--alongside", env={"PATH": bare_path})
        check("run open: with no Python on PATH, it refuses with its label, exit 2", code == 2 and out == ""
              and "council run open needs Python 3.8 or newer, and none is on PATH" in err, err)
    else:
        print("note: python sits beside bash or git here, so the no-Python open is not checked on this system")


@part("lifecycle")
def runs_export_anon(tmp):
    # Issue 70: a run's records and its transcript copied for a replay elsewhere, with what the audit reads and
    # nothing else: no path of this machine, no word of the user's, the times kept.
    r = new_repo(tmp, "export-anon")
    write(os.path.join(r, ".council", "council.config.md"), "# Council config\n")
    opened_at = datetime.now(timezone.utc)
    rn = council(r, "run", "open", "council-review", env=session("sX-export"))[1].strip().splitlines()[-1]
    name = os.path.basename(rn)
    write_plan(rn, selected=("chair", "w1"))
    council(r, "state", 'size=squad — 1 seat, est. ~90k tokens')
    council(r, "cap", "check", "--session", "sX-export", "Agent", "type=small-council:council-worker", "seat=w1",
            "run=" + name)
    council(r, "seat", "w1", "running", "agent=a7e1")
    council(r, "seat", "w1", "done", "tokens=20000", "note=NEEDS: which zebra table holds the key?")
    council(r, "state", "decision=ship the zebra fix tonight")
    write(os.path.join(rn, "ask.md"), "# Ask\n## In your words\nthe zebra fix\n")
    write(os.path.join(rn, "seats", "w1.md"), "# W1\nzebra findings\n")
    to_deliver(r, env=session("sX-export"))
    council(r, "seat", "chair", "done", "agents=0")
    council(r, "run", "close")
    # the session's calls fall inside the run's open..close (FR-5: only that window is the run's)
    t0, step = opened_at, (datetime.now(timezone.utc) - opened_at) / 5
    stamp = lambda s: (t0 + step * (s + 1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # noqa: E731
    lines = [{"type": "user", "timestamp": stamp(0), "sessionId": "sX-export", "message": {"content": "review the zebra"}},
             {"type": "assistant", "timestamp": stamp(1), "sessionId": "sX-export", "message": {"content": [
                 {"type": "tool_use", "id": "t1", "name": "Bash", "input": {
                     "command": 'council state decision="ship the zebra fix" && cat %s/zebra.txt; council status | tail -2'
                     % slash(r)}},
                 {"type": "tool_use", "id": "t2", "name": "Write", "input": {"content": "zebra secrets"}},
                 # HS-2: a project's own output that says Status: or council: is no helper line
                 {"type": "tool_use", "id": "t3", "name": "Bash",
                  "input": {"command": "docker pull registry.acme-internal.example/payments/api:v7"}},
                 {"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "council status --line"}},
                 # an agent type is kept only when the agent gate counts it a council agent (agent_gate.KINDS)
                 {"type": "tool_use", "id": "t5", "name": "Agent", "input": {
                     "subagent_type": "small-council:council-mapper", "prompt": "x"}},
                 {"type": "tool_use", "id": "t6", "name": "Agent", "input": {
                     "subagent_type": "small-council:council-worker", "prompt": "x"}}]}},
             {"type": "user", "timestamp": stamp(1), "sessionId": "sX-export", "message": {"content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": "zebra line\ncouncil: saved in %s/.council" % r},
                 {"type": "tool_result", "tool_use_id": "t3", "content":
                  "Status: Downloaded newer image for registry.acme-internal.example/payments/api:v7 "
                  "token=ghp_abcdefghijklmnopqrstuvwxyz0123456789\ncouncil: the key sk-live-ABCDEFGHIJKLMNOPQRST is set"},
                 {"type": "tool_result", "tool_use_id": "t4", "content":
                  "Status: review · 1 seat done · ghp_abcdefghijklmnopqrstuvwxyz0123456789"}]}},
             {"type": "assistant", "timestamp": stamp(2), "sessionId": "sX-export", "isSidechain": True,
              "message": {"content": [{"type": "text", "text": "an agent's zebra notes"}]}},
             {"type": "assistant", "timestamp": stamp(3), "sessionId": "sX-export",
              "message": {"content": [{"type": "text", "text": "Zebra done, owner@example.com"}]}}]
    log = os.path.join(tmp, "export-session.jsonl")
    write(log, "".join(json.dumps(line) + "\n" for line in lines))
    dest = os.path.join(tmp, "export-copy")
    usage = "usage: council run export --anon <run> <dest> [--transcript <session .jsonl>]"
    for words, said in ((("run", "export", name, dest), "run export copies a run only anonymised — pass --anon"),
                        (("run", "export", "--anon", name), usage),
                        (("run", "export", "--anon", "no-such-run", dest), "not a run folder: no-such-run — name a run"),
                        (("run", "export", "--anon", name, os.path.join(rn, "copy")),
                         "the copy can't go inside the run it copies"),
                        (("run", "export", "--anon", name, r), "is not an empty folder — name a new or empty one"),
                        (("run", "export", "--anon", name, dest, "--transcript", log + ".gone"), "no such transcript")):
        code, out, err = council(r, *words)
        check("run export: refused, naming the next step: %s" % said, code == 2 and said in err and not os.path.exists(dest),
              out + err)
    code, out, err = council(r, "run", "export", "--anon", name, dest, "--transcript", log)
    copied = sorted(os.listdir(dest)) if os.path.isdir(dest) else []
    check("run export: what the audit reads is copied and nothing else (no ask.md, no seat file)",
          code == 0 and "exported %s to " % name in out and "transcript.jsonl: 11 line(s)" in out
          and copied == ["agent-starts.tsv", "audit.md", "events.tsv", "run-plan.tsv", "seats.tsv", "session-state.md",
                         "transcript.jsonl", "usage.tsv"], out + err + str(copied))
    every = "".join(read(os.path.join(dest, f)) for f in copied)
    check("run export: no path of this machine, no word of the user's, no e-mail address is left in any file",
          slash(r) not in every and slash(tmp) not in every and "zebra" not in every.lower()
          and "example.com" not in every and "<project>" in every, every[:2000])
    state, events = read(os.path.join(dest, "session-state.md")), read(os.path.join(dest, "events.tsv"))
    check("run export: the state keeps the helper's fields, the session a stand-in, a decision its time and shape",
          "status: complete" in state and "code-root: <project>" in state and "session: session-1" in state
          and re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: "xxxx xxx xxxxx xxx xxxxxxx"$', state, re.MULTILINE),
          state)
    check("run export: the events are the run's own, time for time; a note keeps its NEEDS: and loses its words",
          [line.split("\t")[:5] for line in events.splitlines()]
          == [line.split("\t")[:5] for line in read(os.path.join(rn, "events.tsv")).splitlines()]
          and "\tNEEDS: xxxxx xxxxx xxxxx xxxxx xxx xxx?\t" in read(os.path.join(dest, "seats.tsv")), events)
    log_lines = [json.loads(line) for line in read(os.path.join(dest, "transcript.jsonl")).splitlines()]
    calls = [b for line in log_lines for b in line["message"]["content"] if isinstance(b, dict) and b["type"] == "tool_use"]
    check("run export: the transcript keeps the helper's call word for word but the user's quoted words, drops a "
          "tool's input and an agent's own lines, and keeps only the helper's lines of a result",
          len(log_lines) == 11 and calls[0]["input"]["command"].startswith('council state decision="xxxx xxx xxxxx xxx"')
          and "| tail -2" in calls[0]["input"]["command"] and calls[1] == {"type": "tool_use", "id": "t2", "name": "Write",
                                                                           "input": {}}
          and "council: saved in <project>/.council" in json.dumps(log_lines), json.dumps(log_lines)[:1500])
    kinds = [c["input"].get("subagent_type") for c in calls if c["name"] == "Agent"]
    check("run export: an agent's type is kept for a council agent (the agent gate's rule) and is 'agent' for any "
          "other, a small-council: name the gate doesn't count included", kinds == ["agent", "small-council:council-worker"],
          str(kinds))
    copied_log = read(os.path.join(dest, "transcript.jsonl"))
    check("run export: a project's own Status: or council: line is not kept, and a helper's Status: line is kept "
          "with its token redacted",
          not any(word in copied_log for word in ("ghp_", "acme-internal", "sk-live", "Downloaded"))
          and "Status: review · 1 seat done · [redacted" in copied_log, copied_log[-1500:])
    verdicts = [re.findall(r"^  (pass|warn|FAIL)\s+([^:]+):", council(r, "run", "audit", "--run", run, "--transcript",
                                                                    given)[1], re.MULTILINE)
                for run, given in ((rn, log), (dest, os.path.join(dest, "transcript.jsonl")))]
    check("run export: the audit gives the copy the verdict it gives the run, item for item, records and transcript",
          len(verdicts[0]) >= 12 and verdicts[0] == verdicts[1]
          and ("FAIL", "Helper output shown whole") in verdicts[1],
          str(verdicts))
    # A session from before 1.2.0 called the three commands it removed (D44): the audit and the export read it
    # without a fault, and none of them is a helper call now.
    old = [{"type": "assistant", "timestamp": stamp(1), "sessionId": "sX-export", "message": {"content": [
        {"type": "tool_use", "id": "o%d" % n, "name": "Bash", "input": {"command": command}}
        for n, command in enumerate(('council route recommend --task "review it" --mode council-review | head -30',
                                     "council ledger advice 20 --json", "council evidence show --run " + name))]}}]
    old_log, old_dest = os.path.join(tmp, "export-old-session.jsonl"), os.path.join(tmp, "export-old-copy")
    write(old_log, "".join(json.dumps(line) + "\n" for line in old))
    code, out, err = council(r, "run", "audit", "--run", rn, "--transcript", old_log)
    code2, out2, err2 = council(r, "run", "export", "--anon", name, old_dest, "--transcript", old_log)
    check("run audit and run export: a transcript calling route recommend, ledger advice and evidence show (removed "
          "in 1.2.0) is read without a fault, and no helper item names them",
          code in (0, 1) and "Traceback" not in err + err2 and code2 == 0 and "transcript.jsonl: 3 line(s)" in out2
          and not re.search(r"route recommend|ledger advice|evidence show", out),
          "\n".join([str(code), str(code2), out2, err, err2] + re.findall(r".*(?:route|ledger|evidence).*", out)))


@part("runs")
def runs_gitignore(tmp):
    # Every run open keeps run scratch and the user's words out of git — in a home with no .gitignore, in a
    # 0.6.0 home whose .gitignore predates asks/, in its own line endings — unless the user shares requests
    def status_lines(repo):
        return [l.strip() for l in git(repo, "status", "--short", "-uall").splitlines() if l.strip()]
    legacy = new_repo(tmp, "legacy-home")
    write(os.path.join(legacy, ".council", "council.config.md"), "# Council config (0.1 layout)\n")
    git(legacy, "add", "-A")
    git(legacy, "commit", "-q", "-m", "legacy council")
    lg_run = council(legacy, "run", "open", "council-implement")[1].strip()
    write(os.path.join(lg_run, "ask.md"), "# Ask — deploy\n## In your words\nuse my key and ship it\n")
    gi_lines = read(os.path.join(legacy, ".council", ".gitignore")).split()
    check("run open: a home with no .gitignore gets one that ignores runs/ and asks/ before any words are written",
          sorted(gi_lines) == ["asks/", "runs/"]
          and not [l for l in status_lines(legacy) if "runs/" in l], " · ".join(status_lines(legacy)))
    council(legacy, "run", "close", "--status", "abandoned")
    # A 0.1/0.2 home's active-run pointer, naming a run left open outside runs/: nothing reads or writes it now
    pointed = new_repo(tmp, "old-pointer-home")
    write(os.path.join(pointed, ".council", "council.config.md"), "# Council config\n")
    old_rel = ".council/review-output/2026-09-07-1200"
    write(os.path.join(pointed, old_rel, "session-state.md"), "# Session state\nphase: 5 — awaiting worker returns\n")
    pointer = os.path.join(pointed, ".council", "active-run")
    with open(pointer, "wb") as f:
        f.write(old_rel.encode() + b"\r\n")
    p_run = council(pointed, "run", "open", "council-review")[1].strip()
    with open(pointer, "rb") as f:
        opened_with = f.read()
    with open(pointer, "wb") as f:                            # now naming the run the close closes
        f.write(b".council/runs/" + os.path.basename(p_run).encode() + b"\r\n")
    _, doc_out, _ = council(pointed, "doctor")
    code, close_out, _ = council(pointed, "run", "close", "--status", "abandoned")
    with open(pointer, "rb") as f:
        kept = f.read()
    check("run open, doctor and close: an old active-run file is left byte for byte, its line is not added to "
          ".gitignore, and doctor says nothing of it",
          bool(p_run) and code == 0 and opened_with == old_rel.encode() + b"\r\n" and kept == b".council/runs/" + os.path.basename(p_run).encode() + b"\r\n"
          and "active-run" not in read(os.path.join(pointed, ".council", ".gitignore"))
          and "active-run" not in doc_out and "older run" not in doc_out, repr(kept) + doc_out + close_out)
    old = new_repo(tmp, "home-0-6")
    write(os.path.join(old, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(old, ".council", "asks", "2026-09-10-old.md"), "# Ask — old\n")
    with open(os.path.join(old, ".council", ".gitignore"), "w", encoding="utf-8", newline="") as f:
        f.write("runs/\r\nactive-run")                           # CRLF, and no newline at the end
    git(old, "add", "-A")
    git(old, "commit", "-q", "-m", "0.6.0 home")
    code, out, _ = council(old, "doctor")
    check("doctor: warns when asks/ isn't ignored — the user's words would be committed",
          any(l.startswith("WARN") and "asks/" in l for l in out.splitlines()), out)
    _, old_run, old_err = council(old, "run", "open", "council-review")
    old_run = old_run.strip()
    with open(os.path.join(old, ".council", ".gitignore"), "rb") as f:
        raw = f.read()
    check("run open: a 0.6.0 home's .gitignore gains asks/ once, in its own CRLF endings, on a line of its own",
          raw == b"runs/\r\nactive-run\r\nasks/\r\n", repr(raw))
    check("run open: says so when it starts ignoring asks/ where requests are in git — and how to keep sharing them",
          "asks/" in old_err and "!asks/" in old_err, old_err)
    write(os.path.join(old_run, "ask.md"), "# Ask — New thing\n## In your words\nwords\n")
    council(old, "ask", "save")
    council(old, "run", "open", "council-plan", "--alongside")
    with open(os.path.join(old, ".council", ".gitignore"), "rb") as f:
        raw2 = f.read()
    check("run open: the new request stays out of git, and a second open adds nothing",
          raw2 == raw and status_lines(old) == ["M .council/.gitignore"], " · ".join(status_lines(old)) + repr(raw2))
    code, out, _ = council(old, "doctor")
    check("doctor: quiet about asks/ once it is ignored", not [l for l in out.splitlines() if "asks/" in l], out)
    shared = new_repo(tmp, "shared-asks")
    write(os.path.join(shared, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(shared, ".council", ".gitignore"), "runs/\nactive-run\n!asks/\n")
    council(shared, "run", "open", "council-review")
    code, out, _ = council(shared, "doctor")
    check("run open and doctor: a '!asks/' line — the user shares requests — is left alone",
          read(os.path.join(shared, ".council", ".gitignore")) == "runs/\nactive-run\n!asks/\n"
          and not [l for l in out.splitlines() if "asks/" in l], read(os.path.join(shared, ".council", ".gitignore")) + out)
    rooted = new_repo(tmp, "root-ignores")
    write(os.path.join(rooted, ".gitignore"), ".council/runs/\n.council/asks/\n.council/active-run\n")
    write(os.path.join(rooted, ".council", "council.config.md"), "# Council config\n")
    council(rooted, "run", "open", "council-review")
    check("run open: writes nothing when the project's own .gitignore already covers the council's scratch",
          not os.path.exists(os.path.join(rooted, ".council", ".gitignore")))
    code, out, _ = council(rooted, "doctor")
    check("doctor: quiet about runs/ and asks/ when the project's own .gitignore covers them",
          not [l for l in out.splitlines() if "runs/" in l or "asks/" in l], out)
    loose = os.path.join(tmp, "no-git-home")                          # research and post-game runs work outside git
    write(os.path.join(loose, ".council", "council.config.md"), "# Council config\n")
    for _ in range(3):
        council(loose, "run", "open", "council-research")
        council(loose, "run", "close", "--status", "abandoned")
    loose_gi = read(os.path.join(loose, ".council", ".gitignore")).split()
    code, out, _ = council(loose, "doctor")
    check("run open outside git: writes each ignore line once, and doctor finds them",
          sorted(loose_gi) == ["asks/", "runs/"]
          and not [l for l in out.splitlines() if "runs/" in l or "asks/" in l], " ".join(loose_gi) + " · " + out)

@part("runs")
def runs_sharing(tmp):
    # "Just me": the council stays on this machine. Git ignores .council/ through its own exclude list
    # (never committed or pushed), council-init's note leaves CLAUDE.md and AGENTS.md, and the config says
    # so; "team" undoes it. Lines the user wrote are left as they were, line endings included.
    def raw(path):
        with open(path, "rb") as f:
            return f.read()
    def ignored(repo, path):
        return subprocess.run([GIT, "check-ignore", "-q", "--no-index", path], cwd=repo, env=GIT_ENV).returncode == 0
    def sharing_warns(out):
        return [l for l in out.splitlines() if l.startswith("WARN") and ("in git" in l or "note" in l or "ignore .council/" in l)]
    note = "<!-- small-council:begin -->\n## Small Council\nThis repo uses the Small Council.\n<!-- small-council:end -->\n"
    sh = new_repo(tmp, "sharing")
    write(os.path.join(sh, "CLAUDE.md"), "# Project\n\nOur rules.\n\n" + note + "\nMore rules.\n")
    cfg = os.path.join(sh, ".council", "council.config.md")
    os.makedirs(os.path.dirname(cfg))
    with open(cfg, "w", encoding="utf-8", newline="") as f:
        f.write("# Council config\r\nlast-verified: 2026-10-01 @ x\r\n\r\n## Run preferences\r\n- agent cap: 10\r\n\r\n## Notes\r\n")
    git(sh, "add", "-A")
    git(sh, "commit", "-q", "-m", "a council shared with the team")
    write(os.path.join(sh, "AGENTS.md"), note)                    # only the note, and never committed
    excl = os.path.join(sh, ".git", "info", "exclude")
    before = raw(excl) if os.path.exists(excl) else b""
    code, out, _ = council(sh, "sharing")
    check("sharing: team by default — the config has no sharing line, and how to keep the council to yourself",
          code == 0 and "sharing: team" in out and "no sharing line" in out and "council sharing just-me" in out, out)

    code, out, err = council(sh, "sharing", "just-me")
    after = raw(excl)
    write(os.path.join(sh, ".council", "plans", "p.md"), "# Plan\n")
    status = git(sh, "status", "--short", "-uall")
    check("sharing just-me: git ignores .council/ (and settings.local.json) through its own exclude list, so new council files never show",
          code == 0 and ignored(sh, ".council/plans/p.md") and ignored(sh, ".claude/settings.local.json")
          and after.startswith(before) and after.count(b"# small-council:begin") == 1 and b"\n/.council/\n" in after
          and ".council/plans" not in status, out + err + status)
    check("sharing just-me: the note leaves CLAUDE.md, every other line kept, one blank line where it was",
          read(os.path.join(sh, "CLAUDE.md")) == "# Project\n\nOur rules.\n\nMore rules.\n", read(os.path.join(sh, "CLAUDE.md")))
    check("sharing just-me: an AGENTS.md that held only the note goes",
          not os.path.exists(os.path.join(sh, "AGENTS.md")) and "removed AGENTS.md" in out, out)
    check("sharing just-me: each file git tracks that it changed is named as an uncommitted change, with commit it or "
          "put it back — and not the AGENTS.md git doesn't track",
          "uncommitted" in line_of(out, "CLAUDE.md") and "commit it" in line_of(out, "CLAUDE.md")
          and "git checkout -- CLAUDE.md" in line_of(out, "CLAUDE.md")
          and "git checkout -- .council/council.config.md" in line_of(out, "council.config.md")
          and "committed" not in line_of(out, "AGENTS.md"), out)
    check("sharing just-me: the config says so under Run preferences, in its own CRLF line endings",
          b"## Run preferences\r\n- sharing: just me\r\n- agent cap: 10\r\n" in raw(cfg)
          and raw(cfg).count(b"\n") == raw(cfg).count(b"\r\n"), repr(raw(cfg)))
    check("sharing just-me: council files already in git are named, with the one command that takes them out — not run for the user",
          "1 council file(s) are already in git" in out and "git rm -r --cached .council" in out
          and git(sh, "ls-files", ".council") == ".council/council.config.md", out)
    _, out, _ = council(sh, "sharing", "just-me")
    check("sharing just-me twice: the exclude list is unchanged, and the config holds one sharing line",
          raw(excl) == after and raw(cfg).count(b"- sharing:") == 1, repr(raw(excl)))
    check("sharing just-me twice: nothing changed, so no file is named as an uncommitted change", "uncommitted" not in out, out)

    code, out, _ = council(sh, "sharing")
    check("sharing: just me shows what is done and what is left, with its fix",
          code == 0 and "sharing: just me" in out and "- ok: git ignores .council/" in out
          and "NOT YET: 1 council file(s) are still in git" in out and "Fix: git rm -r --cached .council" in out
          and "- ok: no Small Council note" in out, out)
    _, out, _ = council(sh, "doctor")
    check("doctor, just me: warns that council files are still in git, and nothing else about sharing",
          len(sharing_warns(out)) == 1 and "still in git" in sharing_warns(out)[0], out)
    append(os.path.join(sh, "CLAUDE.md"), "\n" + note)
    _, out, _ = council(sh, "doctor")
    check("doctor, just me: warns when the Small Council note is back in CLAUDE.md",
          any("note is still in CLAUDE.md" in l for l in sharing_warns(out)), out)
    council(sh, "sharing", "just-me")
    check("sharing just-me: a note at the end of the file goes with the blank line before it",
          read(os.path.join(sh, "CLAUDE.md")) == "# Project\n\nOur rules.\n\nMore rules.\n", read(os.path.join(sh, "CLAUDE.md")))
    git(sh, "rm", "-r", "-q", "--cached", ".council")
    git(sh, "commit", "-q", "-am", "the council stays on my machine")
    code, out, _ = council(sh, "doctor")
    check("doctor, just me: quiet about sharing once nothing of the council is in git", not sharing_warns(out), out)
    _, out, _ = council(sh, "sharing")
    check("sharing: every row ok once nothing of the council is in git", "NOT YET" not in out and out.count("- ok:") == 3, out)

    wt = os.path.join(tmp, "sharing-wt")
    git(sh, "worktree", "add", "-q", "-b", "older", wt, "HEAD~1")    # a branch from before: the note is in its CLAUDE.md
    code, out, _ = council(wt, "sharing")
    check("sharing from a linked worktree: the main checkout's council, and the note in this tree's CLAUDE.md is named",
          code == 0 and "sharing: just me" in out and ignored(wt, ".council/council.config.md")
          and "sharing-wt/CLAUDE.md" in line_of(out, "NOT YET"), out)
    code, out, _ = council(wt, "sharing", "just-me")
    check("sharing just-me from a linked worktree: takes the note out of this tree's CLAUDE.md too",
          code == 0 and "small-council:begin" not in read(os.path.join(wt, "CLAUDE.md"))
          and raw(excl).count(b"# small-council:begin") == 1, out)
    code, out, _ = council(wt, "sharing", "team")
    check("sharing team: the exclude list is back as it was, the config says team, and the next steps are named",
          code == 0 and raw(excl) == before and not ignored(sh, ".council/council.config.md")
          and "- sharing: team" in read(cfg) and "- sharing: just me" not in read(cfg)
          and "git add .council" in out and "CLAUDE.md" in out, out + repr(raw(excl)))
    append(os.path.join(sh, ".gitignore"), ".council/\n")
    code, out, _ = council(sh, "sharing", "team")
    check("sharing team: says so when another rule still ignores .council/, and names it",
          code == 0 and "still ignores .council/" in out and ".gitignore" in out, out)
    _, out, _ = council(sh, "sharing")
    check("sharing: team, but git ignores .council/ — said, with the rule", "but git ignores .council/" in out, out)

    open_note = "# Project\n<!-- small-council:begin -->\n## Small Council\n"
    write(os.path.join(sh, "CLAUDE.md"), open_note)
    code, out, _ = council(sh, "sharing", "just-me")
    check("sharing just-me: a note with no end line is left alone and named, never cut to the end of the file",
          code == 0 and read(os.path.join(sh, "CLAUDE.md")) == open_note and "no end line" in out, out)

    loose = os.path.join(tmp, "sharing-no-git")
    write(os.path.join(loose, ".council", "council.config.md"), "# Council config\n\n## Notes\nmine\n")
    with open(os.path.join(loose, "CLAUDE.md"), "w", encoding="utf-8", newline="") as f:   # a Windows editor's file
        f.write(("# Project\n\n" + note + "\nOur rules.\n").replace("\n", "\r\n"))
    code, out, _ = council(loose, "sharing", "just-me")
    check("sharing just-me outside git: nothing to ignore; a config with no Run preferences gains the section",
          code == 0 and "not a git repository" in out
          and read(os.path.join(loose, ".council", "council.config.md")).endswith("mine\n\n## Run preferences\n- sharing: just me\n"),
          out + read(os.path.join(loose, ".council", "council.config.md")))
    check("sharing just-me: a CRLF CLAUDE.md keeps its CRLF on every line it keeps",
          raw(os.path.join(loose, "CLAUDE.md")) == b"# Project\r\n\r\nOur rules.\r\n", repr(raw(os.path.join(loose, "CLAUDE.md"))))
    with open(os.path.join(loose, "CLAUDE.md"), "a", encoding="utf-8", newline="") as f:
        f.write(note.replace("\n", "\r\n"))
    _, out, _ = council(loose, "sharing")
    check("sharing: finds the note in a CRLF CLAUDE.md", "still in CLAUDE.md" in line_of(out, "NOT YET"), out)

    # A tracked file the switch changes is named, as an uncommitted change with its two next steps; a file the
    # user had already edited is put back by hand, since git checkout would drop their edits too.
    mine = new_repo(tmp, "sharing-tracked")
    write(os.path.join(mine, "CLAUDE.md"), "# Project\n\n" + note)
    write(os.path.join(mine, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- sharing: just me\n")
    git(mine, "add", "-A")
    git(mine, "commit", "-q", "-m", "a council")
    append(os.path.join(mine, "CLAUDE.md"), "My own edit.\n")
    code, out, _ = council(mine, "sharing", "team")
    check("sharing team: the config git tracks is named as an uncommitted change, commit it or put it back",
          code == 0 and "uncommitted" in line_of(out, "council.config.md")
          and "git checkout -- .council/council.config.md" in line_of(out, "council.config.md"), out)
    code, out, _ = council(mine, "sharing", "just-me")
    check("sharing just-me: a tracked CLAUDE.md with the user's own edits is put back by hand, not with git checkout",
          code == 0 and "uncommitted" in line_of(out, "CLAUDE.md") and "by hand" in line_of(out, "CLAUDE.md")
          and "My own edit." in read(os.path.join(mine, "CLAUDE.md")), out)

@part("requests")
def requests_postgame_and_redaction(tmp):
    # A post-game's index hides earlier council work from its verifier
    append(os.path.join(req, "a.txt"), "three\n")
    code, rv, _ = council(req, "run", "open", "council-review")
    code, out, _ = council(req, "index", "--base", "HEAD")
    check("index: a review's index lists earlier council work", "## Earlier council work" in read(os.path.join(rv.strip(), "index.md")), out)
    council(req, "run", "close", "--status", "abandoned")
    code, pgr, _ = council(req, "run", "open", "council-postgame")
    pgr = pgr.strip()
    code, out, _ = council(req, "index", "--base", "HEAD")
    check("index: a post-game's index leaves earlier council work out — its verifier reads the file",
          "Earlier council work" not in read(os.path.join(pgr, "index.md")) and "left out" in out, out)
    write(os.path.join(pgr, "synthesis.md"), "# Synthesis\n## Kept\n## Drift on paper\n- nothing\n")
    code, out, _ = council(req, "check")
    check("check: a post-game with no quoted parts fails", code == 1 and "no quotes found" in out, out)

    # Redaction: the common secret shapes go; ordinary words stay
    secrets = ['password: "hunter2hunter2"', 'API_KEY="abcd1234efgh5678ijkl"', '{"api_key": "abcd1234efgh5678ijkl"}',
               "STRIPE=sk_live_not-a-real-key-000000", "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
               "postgres://admin:S3cretPassw0rd@db.example.com/app",
               "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
               "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz"]
    keep = ["Add a task-list-component-for-dashboard page.", "Use the flask-sqlalchemy-extension-helper.",
            "Auth token: short-lived-JWT, 15 minutes.", "## Summary", "Also: add a retry to the deploy script.",
            "token_expiry: 2026-09-16T10:00", "Auth token: 15-minute-lifetime", "secret_santa_budget=120euros"]
    write(os.path.join(pgr, "ask.md"), "# Ask — Secrets\n## In your words\n" + "\n".join(secrets) + "\n"
          + " ".join(keep[:3]) + "\n" + "\n".join(keep[5:]) + "\n" + keep[3] + "\n-----BEGIN OPENSSH PRIVATE KEY-----\n"
          "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW\n" + keep[4] + "\n## Later, in your words\n")
    code, out, _ = council(req, "ask", "save")
    filed_s = [f for f in os.listdir(asks) if "secrets" in f]
    sbody = read(os.path.join(asks, filed_s[0])) if filed_s else ""
    leaked = [s for s in ["hunter2", "abcd1234", "sk_live_", "wJalrXUtnFEMI", "S3cretPassw0rd", "eyJhbGci", "github_pat_", "b3BlbnNz"]
              if s in sbody]
    check("ask save: redacts quoted passwords, JSON keys, live keys, AWS secrets, URL passwords, bearer tokens, key blocks",
          not leaked and "[redacted private key]" in sbody and "redacted 9" in out, str(leaked) + out)
    check("ask save: leaves ordinary words alone — task-list-…, flask-…, a token's description, text after a snipped key",
          all(k in sbody for k in keep), sbody)
    code, out, _ = council(req, "ask", "save")
    check("ask save: saving again in the same run re-files the same request — no copy",
          "(new)" in out and len([f for f in os.listdir(asks) if "secrets" in f]) == 1, out)
    council(req, "run", "close", "--status", "abandoned")

@part("filing")
def redaction_widened(tmp):
    # Redaction, widened: each token shape on its own (so only its own rule can catch it), secrets named by
    # their context, key blocks in any indentation, and the ordinary text around them left alone. Every
    # fake secret is assembled here at run time, so no file in the repo holds a real-looking key.
    rdr = new_repo(tmp, "redact")
    write(os.path.join(rdr, ".council", "council.config.md"), "# Council config\n")
    J = "".join
    shapes = [
        ("AWS key id", J(["AK", "IA", "EXAMPLE0NOTREAL0"]), "The deploy uses {} for S3."),
        ("AWS temporary key id", J(["AS", "IA", "EXAMPLE0NOTREAL0"]), "Today it is {} instead."),
        ("Google API key", J(["AI", "za", "EXAMPLE_not-a-real-key-000000000000"]), "Maps key {}"),
        ("GitHub token", J(["gh", "p_", "EXAMPLEnotarealtoken000000"]), "Use {} for the CI."),
        ("GitLab token", J(["gl", "pat-", "EXAMPLEnotarealtoken00"]), "push with {} please"),
        ("Slack bot token", J(["xo", "xb-", "000000000000-EXAMPLEnotreal"]), "bot: {}"),
        ("Slack app token", J(["xa", "pp-", "1-A000-EXAMPLEnotreal"]), "socket mode {}"),
        ("Slack webhook", J(["T00000000/B00000000/", "EXAMPLEnotarealhook000000"]), "post alerts to https://hooks." + "slack.com/services/{}"),
        ("OpenAI-style key", J(["sk", "-", "EXAMPLEnotarealkey000000"]), "the model key {}"),
        ("Stripe webhook secret", J(["wh", "sec_", "EXAMPLEnotarealsecret000"]), "signing with {}"),
        ("Google OAuth secret", J(["GOC", "SPX-", "EXAMPLE_not-a-real-000000"]), "client {}"),
        ("SendGrid key", J(["S", "G.", "EXAMPLEnotreal000000", ".", "EXAMPLEnotarealkey00000"]), "mail with {}"),
        ("npm token", J(["np", "m_", "EXAMPLEnotarealtoken0000000000000"]), "publish using {}"),
        ("PyPI token", J(["py", "pi-", "AgEIEXAMPLE-not-a-real-token-000000000000000"]), "upload with {}"),
        ("Hugging Face token", J(["h", "f_", "EXAMPLEnotarealtoken0000000000000"]), "model pull {}"),
        ("Telegram bot token", J(["0000000000", ":AA", "EXAMPLE_not-a-real-token-00000000"]), "alerts bot {}"),
        ("JWT", J(["ey", "JhbGciOiJIUzI1NiJ9.", "ey", "JzdWIiOiJleGFtcGxlIn0.", "EXAMPLEnotarealsignature"]), "the cookie holds {}"),
    ]
    context = [
        ("Bearer without a header", J(["EXAMPLEnot", "AREALopaque", "1234"]), "send it with Bearer {} in the header"),
        ("Authorization: Token", J(["b7d9", "0a1c"] * 5), "Authorization: Token {}"),
        ("Basic without a header", J(["dXNlcjpw", "YXNzd29yZA", "=="]), "then Basic {} for the proxy"),
        ("URL with a password and no user", J(["Rd", "pwExample", "4"]), "redis://:{}@localhost:6379/0"),
        ("'my password is'", J(["Tr4d", "3r!", "xyz"]), "my login is U1234567 and my password is {}"),
        ("'the secret key is'", J(["kwtD", "9x+Q", "EXAMPLE", "/k3y"] * 2), "and the secret key is {} for the bucket"),
        ("DB_PASS=", J(["Db", "Pa55", "word"]), "DB_PASS={}"),
        ("ENCRYPTION_KEY=", J(["gaS+", "EXAMPLE", "k3y/"] * 3), "ENCRYPTION_KEY={}"),
        ("AccountKey=", J(["znnJ", "Q2x0", "EXAMPLE"] * 6) + "==", "Protocol=https;AccountName=x;AccountKey={};Suffix=core"),
        ("PRIVATE_KEY=0x…", "0x" + "4f3a" * 16, "PRIVATE_KEY={}"),
        ("a quoted password with spaces", "correct horse battery 42", 'password: "{}"'),
        ("a password with no digit", J(["Winter", "IsComingSoon!"]), "password: {}"),
        ("the secret after a key id in a CSV row", J(["wJal", "rXUt", "nFEM", "I/K7", "MDEN", "G/bP", "xRfi", "CYEX", "AMPL", "EKEY"]),
         J(["AK", "IA", "EXAMPLE1NOTREAL1"]) + ",{}"),
    ]
    pk = "PRIVATE" + " KEY"
    b64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    body = [J(b64[(i * 37 + seed * 11) % 64] for i in range(64)) for seed in (1, 2, 3)]   # key-body-shaped lines
    blocks = ("- deploy key:\n  -----BEGIN OPENSSH " + pk + "-----\n  " + body[0] + "\n  -----END OPENSSH " + pk + "-----\n"
              "-----BEGIN PGP " + pk + " BLOCK-----\n\n" + body[1] + "\n=AbCd\n-----END PGP " + pk + " BLOCK-----\n"
              "```\n-----BEGIN RSA " + pk + "-----\n" + body[2] + "\nQmVlZkNha2Ux==\n-----END RSA " + pk + "-----\n```\n")
    keep = ["1. Switch the admin API to bearer authentication/authorization-headers.",
            '2. The line `token = request.headers.get("Authorization")` crashes.', "3. Set max_token=40960000.",
            "Start of a key I snipped:", "-----BEGIN RSA " + pk + "-----", "(rest removed)", "The build id, on its own line:", "SGVsbG9Xb3JsZEZyb21UaGVDb3VuY2lsMjAyNjA5MTc",
            "Then fix these folders:",
            "src/web/components/forms", "lib/pipeline/uploads", "InvoiceRetryScheduler",
            "session token: expires-after-15-minutes-of-idle", "access_key: AWS_ACCESS_KEY_ID",
            "Pin sk-learn-compat-shim-for-python312 in requirements.",
            "Fixed in commit 3f2a9c1e7b4d4e8a9c2f1a2b3c4d5e6f70819a2b.", "The order id is 123e4567-e89b-12d3-a456-426614174000.",
            "secret: /run/secrets/db_password", "api_key: settings.API_KEY", "token: ${GITHUB_TOKEN}",
            "Bearer tokens expire after an hour.", "Authorization: Basic authentication is fine here.",
            "secret_file: config/secrets/production-database.yaml", "token_count: 128000", "Password: required",
            "The token is valid for an hour.", "the API key is rotated-every-quarter"]
    rd_run = council(rdr, "run", "open", "council-review")[1].strip()
    write(os.path.join(rd_run, "ask.md"), "# Ask — Wire the services\n## In your words\n"
          + "\n".join(line.format(s) for _, s, line in shapes + context) + "\n" + blocks + "\n".join(keep) + "\nThanks!\n")
    code, out, _ = council(rdr, "ask", "save")
    rd_files = os.listdir(os.path.join(rdr, ".council", "asks")) if os.path.isdir(os.path.join(rdr, ".council", "asks")) else []
    rd_body = read(os.path.join(rdr, ".council", "asks", rd_files[0])) if rd_files else ""
    rd_words = rd_body.split("## In your words\n", 1)[-1]
    check("ask save: redacts each common token shape, written on its own",
          code == 0 and rd_body and not [l for l, s, _ in shapes if s in rd_body],
          "left: " + ", ".join(l for l, s, _ in shapes if s in rd_body) + " · " + out)
    check("ask save: redacts secrets named by what's around them — Authorization, Bearer, 'password is', DB_PASS=, AccountKey=, …",
          rd_body and not [l for l, s, _ in context if s in rd_body], "left: " + ", ".join(l for l, s, _ in context if s in rd_body))
    check("ask save: removes indented, PGP and short-tailed private-key blocks whole",
          rd_body and not [b for b in body + ["=AbCd", "QmVlZkNha2Ux=="] if b in rd_body] and "  [redacted private key]\n" in rd_body
          and rd_body.count("[redacted private key]") == 4 and "-----BEGIN" not in rd_body and "-----END" not in rd_body, rd_words)
    check("ask save: leaves the words around secrets alone — after a snipped key, auth wording, code, hashes, ids, paths, constants",
          rd_body and "\n".join(keep).replace("-----BEGIN RSA " + pk + "-----", "[redacted private key]") + "\nThanks!\n" in rd_words,
          rd_words[-1500:])
    check("ask save: the redaction count says to check for others",
          "redacted 35 secret-looking string(s)" in out and "check" in out.split("redacted 35", 1)[-1].split("\n", 1)[0], out)
    council(rdr, "run", "close", "--status", "abandoned")

    # Redaction's "ordinary text" rules never shield a real key, and never blank test output or code
    rdm = new_repo(tmp, "redact-more")
    write(os.path.join(rdm, ".council", "council.config.md"), "# Council config\n")
    orkey = J(["sk", "-or-v1-"]) + "0123abcd" * 8
    look_alike = [
        ("OpenRouter key in prose", orkey, "The model calls use {} now."),
        ("OpenRouter key after 'key:'", J(["sk", "-or-v1-"]) + "9f8e7d6c" * 8, "key: {}"),
        ("OpenRouter key in backticks", J(["sk", "-or-v1-"]) + "a1b2c3d4" * 8, "set `{}` in the env"),
        ("Langfuse key", J(["sk", "-lf-", "1a2b3c4d-5e6f-", "4a1b-9c2d-3e4f5a6b7c8d"]), "tracing: {}"),
        ("bot token (a dotted random value)", J(["MTA4NjY1ODk3", "NjU0MzIxMDk4Nz", ".GhIjKl.", "aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789ab"]),
         "DISCORD_TOKEN={}"),
        ("a numeric key", J(["84729103", "84756102"]), "api_key: {}"),
        ("base64 that starts with /", J(["/9Kq2mZ+X7rT0bLp", "W3eVn5sYc8HdJ1uA4gFiRoE6"]), "client_secret={}"),
        ("base64 that starts with / and holds another /", J(["/9Kq2mZX7rT0bLp/", "W3eVn5sYc8HdJ1uA4gFiRoE6"]), "client_secret={}"),
        ("a Django key with a bracket", J(["django-insecure-", "7f$k2(q9x!m@w3z^e8r#t1y+u5i-o0p=a4s6d"]), "SECRET_KEY={}"),
        ("a quoted Django key with a bracket", J(["q9x!m@w3z^e8r#t1y+", "u5i-o0p=a4s6d7f$k2)z"]), 'DJANGO_SECRET_KEY="{}"'),
        ("a Django key that starts like a call", J(["q9xm(w3z^e8r#t1y+", "u5i-o0p=a4s6d7f$k2z"]), "SECRET_KEY={}"),
    ]
    plain = ["--- PASS: TestHandleLoginRejectsExpiredTokens (0.00s)", "PASS: tests/test_auth.py::test_login",
             "All tests pass: 1234/1234", "Bypass: RateLimiterMiddleware for admin calls", "bypass: 12345678",
             "We use Compass: CompassNavigationService2 for maps.", "compass: NorthEast123",
             "In build.py, `pwd = os.getcwd()` returns the wrong folder in CI.", "PWD=/home/runner/work/app",
             "my pwd: /c/Users/me/project", "password = getpass.getpass()", "password = input('pw: ')",
             "password: env(DB_PASSWORD)", 'The line `password = request.form.get("password")` crashes on empty forms.',
             "passwd: /etc/passwd must not be readable", "access_key: AccessKeyProviderFactory should be renamed",
             "token: TokenRefreshScheduler", "The secret is: EverythingGoesThroughTheQueue",
             "Use a bearer AuthenticationMiddleware for the admin routes.", "Basic Authentication/Authorization headers are fine.",
             "token = self.config.auth.token_v2", "api_key = os.environ.get('API_KEY')",
             "The password is hashed-with-bcrypt-before-storage, keep that.",
             "The passphrase is the-same-one-we-use-for-staging"]
    pk_blocks = ("-----BEGIN RSA " + pk + "-----\n" + body[0] + "\n" + body[1][:22] + "\n-----END RSA " + pk + "-----\n"
                 "Here is the start of the deploy key:\n-----BEGIN OPENSSH " + pk + "-----\n"
                 "Comment: I cut the rest; the deploy script is below\nVersion: 2 of deploy.sh must stay\n"
                 'keys: "-----BEGIN ' + pk + '-----\n' + body[2] + '\n-----END ' + pk + '-----", "-----BEGIN ' + pk + '-----\n'
                 + body[0][::-1] + "\n-----END " + pk + '-----"\n'
                 "-----BEGIN EC " + pk + "-----\nExportQueueHealthChecker\nlib/jobs/exports\nThanks!\n")
    rm_run = council(rdm, "run", "open", "council-review")[1].strip()
    write(os.path.join(rm_run, "ask.md"), "# Ask — Keys and output\n## In your words\n"
          + "\n".join(line.format(s) for _, s, line in look_alike) + "\n" + "\n".join(plain) + "\n" + pk_blocks)
    code, out, _ = council(rdm, "ask", "save")
    rm_files = os.listdir(os.path.join(rdm, ".council", "asks")) if os.path.isdir(os.path.join(rdm, ".council", "asks")) else []
    rm_body = read(os.path.join(rdm, ".council", "asks", rm_files[0])) if rm_files else ""
    check("ask save: redacts keys that read like word lists, dotted names, numbers, paths or calls — and counts them",
          code == 0 and rm_body and not [l for l, s, _ in look_alike if s in rm_body] and "redacted 16 " in out,
          "left: " + ", ".join(l for l, s, _ in look_alike if s in rm_body) + " · " + out)
    check("ask save: leaves test output, pwd, bypass, code calls, CamelCase names and /-joined words alone",
          rm_body and not [p for p in plain if p + "\n" not in rm_body],
          "changed: " + " | ".join(p for p in plain if p + "\n" not in rm_body))
    check("ask save: a key's short last line and its END line go; the notes after a snipped key stay; two keys on one line both go",
          rm_body and body[1][:22] not in rm_body and body[2] not in rm_body and body[0][::-1] not in rm_body
          and "-----END" not in rm_body and rm_body.count("[redacted private key]") == 5
          and "Comment: I cut the rest; the deploy script is below\nVersion: 2 of deploy.sh must stay\n" in rm_body
          and "[redacted private key]\nExportQueueHealthChecker\nlib/jobs/exports\nThanks!\n" in rm_body,
          rm_body.split("tracing:", 1)[-1][-900:])
    council(rdm, "run", "close", "--status", "abandoned")

@part("requests")
def requests_bookkeeping(tmp):
    # The request's bookkeeping: continues:, refusals, one section per run, the close warning
    code, crun, _ = council(req, "run", "open", "council-implement")
    crun = crun.strip()
    write(os.path.join(crun, "ask.md"), "# Ask — go\n## In your words\n(no new words)\n")
    code, _, err = council(req, "ask", "save")
    check("ask save: (no new words) that names no request is refused", code == 2 and "names no request" in err, err)
    write(os.path.join(crun, "ask.md"), f"# Ask — go\ncontinues: `.council/asks/{filed[0]}`\n## In your words\nAlso a CSV header row.\n")
    code, out, _ = council(req, "ask", "save")
    code2, out2, _ = council(req, "ask", "save")
    sections = read(os.path.join(asks, filed[0])).count(", run " + os.path.basename(crun))
    check("ask save: follows ask.md's continues: line, and a second save replaces this run's section",
          "(continued)" in out and "(continued)" in out2 and sections == 1
          and f"ask: .council/asks/{filed[0]}" in read(os.path.join(crun, "session-state.md")), out + out2)
    council(req, "state", "ask=README.md")
    code, _, err = council(req, "ask", "save")
    check("ask save: never writes to a file outside .council/asks/", code == 2 and "copy the words into ask.md" in err, err)
    council(req, "run", "close", "--status", "abandoned")
    write_plan(council(req, "run", "open", "council-implement")[1].strip())
    council(req, "state", f"ask=.council/asks/{filed[0]}")
    to_deliver(req)
    code, out, err = council(req, "run", "close")
    check("run close: warns when a continuing run never filed its words", "no request was filed" in err, err)

@part("requests")
def requests_plan_tasks(tmp):
    # The task tree's trunk (docs/design/task-tree.md, T1): each plan task quotes what it serves, names who owns it
    # and what it rests on, and an unchecked fact outside the repo is probed before anything is built on it.
    pt = new_repo(tmp, "plan-tasks")
    write(os.path.join(pt, "a.txt"), "a\n")
    git(pt, "add", "-A")
    git(pt, "commit", "-q", "-m", "a")
    write(os.path.join(pt, ".council", "council.config.md"), "# Council config\n")
    prun = council(pt, "run", "open", "council-plan")[1].strip()
    write(os.path.join(prun, "ask.md"), "# Ask — charge once\n## In your words\nCharge the card once, even when the "
          "provider retries the webhook.\nKeep the receipt email.\n")
    write_plan(prun, selected=("w1",))
    table = ("## One way per job\n| Job | Owner | The one way | Anchor path |\n|---|---|---|---|\n"
             "| Charge a card | src/pay/ | the gateway client | src/pay/charge.py |\n")
    mapf = os.path.join(pt, ".council", "map.md")
    write(mapf, "# Codebase map — x\n" + table)
    council(pt, "seat", "w1", "running", "agent=a1")
    code, out, err = council(pt, "seat", "w1", "done", "agent=a1", "tokens=12345", "agents=1",
                             "note=NEEDS: how long does the provider retry a webhook?")
    seats = read(os.path.join(prun, "seats.tsv"))
    check("seat: a NEEDS: return is recorded as done, a correct outcome, not a failed seat",
          code == 0 and re.search(r"^w1\tdone\t.*NEEDS: how long", seats, re.MULTILINE) is not None
          and "failed" not in out + err, out + err + seats)

    def task(n, serves='"Charge the card once"', owner="src/pay/ — Charge a card", rests="—", depends="—",
             done="a retried webhook charges once"):
        rows = [("Depends on", depends), ("Serves", serves), ("Owner", owner), ("Rests on", rests),
                ("Done when", done)]
        return "### %d. Task %d\n| | |\n|---|---|\n%s\nWhy.\n\n" % (n, n, "".join(
            "| **%s** | %s |\n" % (k, v) for k, v in rows if v is not None))

    planf = os.path.join(pt, ".council", "plans", "charge.md")

    def judged(*tasks_):
        write(planf, "# Council Plan: charge\n## Task Sequence\n" + "".join(tasks_) + "## Summary\n")
        return council(pt, "run", "plan", "check")
    to_deliver(pt)
    write(planf, "# Council Plan: charge\n")
    code, out, err = council(pt, "state", "deliverable=.council/plans/charge.md")
    code, out, err = judged(task(1, serves=None))
    code2, out2, err2 = council(pt, "state", "phase=learn")
    check("run plan check: once a plan is delivered, a task with no Serves row is refused, and so is the next stage",
          code == 1 and "task 1 has no Serves row" in out and "tasks: 1 error(s) · " in out
          and code2 == 2 and "fix what it names" in err2, out + err + out2 + err2)
    # One test of "this path is absolute" on every OS (records/home.absolute): rooted (/ or \\) or with a drive is taken
    # as written, never joined to the project; Windows opens a Git Bash /c/... form as C:/....
    for given, shown in (("C:/plans/charge.md", "C:/plans/charge.md"),
                         ("\\plans\\charge.md", "/plans/charge.md" if os.name == "nt" else "\\plans\\charge.md")):
        council(pt, "state", "deliverable=" + given)
        code, out, _ = council(pt, "run", "plan", "check")
        check("run plan check: a deliverable of %s is the path as written, not one under the project" % given,
              code == 1 and "the recorded deliverable %s can't be read" % shown in out, out)
    if os.name == "nt":                                  # Windows only: a /c/... path is a Git Bash path there
        drive = slash(planf)
        council(pt, "state", "deliverable=/%s%s" % (drive[0].lower(), drive[2:]))
        code, out, _ = council(pt, "run", "plan", "check")
        check("run plan check: on Windows a deliverable written /c/... is read as C:/...",
              "task 1 has no Serves row" in out and "can't be read" not in out, out)
    council(pt, "state", "deliverable=.council/plans/charge.md")
    code, out, _ = judged(task(1, serves='"charge it twice please"'))
    check("run plan check: a Serves quote the request never said is refused",
          code == 1 and "task 1's Serves quotes words the request never said" in out, out)
    elsewhere = os.path.join(tmp, "plan-request-outside-asks.md")
    write(elsewhere, "# Ask — fax\n## In your words\nSend every invoice by fax.\n")
    council(pt, "state", "ask=" + slash(elsewhere))
    code, out, _ = judged(task(1, serves='"Send every invoice by fax."'))
    code2, _, err2 = council(pt, "state", "ask=")
    check("run plan check: a request file outside .council/asks/ is not the user's words, even when the state's ask: "
          "names it", code == 1 and "task 1's Serves quotes words the request never said" in out and code2 == 0,
          out + err2)
    code, out, _ = judged(task(1, owner="src/pay/"))
    check("run plan check: an Owner naming no row of the map's one-way-per-job table, and no New way:, is refused",
          code == 1 and "task 1's Owner names no row" in out and "Charge a card" in out, out)
    write(mapf, "# Codebase map — x\n## Shape\nx\n")
    code, out, _ = judged(task(1, owner="src/pay/"))
    check("run plan check: with no one-way-per-job table the owner check is skipped, and says so in one line",
          code == 0 and "tasks: owner check skipped" in out and "tasks: 1 checked against the request" in out, out)
    write(mapf, "# Codebase map — x\n" + table)
    guess = "the provider retries for 3 days (ASSUMED, outside)"
    code, out, _ = judged(task(1, rests=guess))
    check("run plan check: a task resting on an ASSUMED fact outside the repo with no probe before it is refused",
          code == 1 and "task 1 rests on 'the provider retries for 3 days' (ASSUMED, outside) with no probe" in out, out)
    code, out, _ = judged(task(1, owner="Probe: how long does the provider retry?", rests=guess),
                          task(2, serves='"Keep the receipt email."', owner="New way: no mail module yet", rests=guess,
                               depends="Task 1"))
    code2, out2, err2 = council(pt, "state", "phase=learn")
    check("run plan check: with the probe in Depends on the plan passes, names the New way for the user, and moves on",
          code == 0 and "tasks: 2 checked against the request" in out and "New way in task 2" in out and code2 == 0,
          out + out2 + err2)
    code, out, _ = judged(task(1, done=None, depends="Task 7"), task(1, done="—", depends="Task 1"))
    check("run plan check: no Done when, two tasks numbered 1, a Depends on naming no task and one naming itself are "
          "each an ERROR naming the task and the fix", code == 1 and out.count("has no Done when") == 2
          and "task 1 has the number of the task at line" in out and "depends on task 7, which the plan doesn't have"
          in out and "task 1 depends on itself" in out, out)
    council(pt, "run", "close")
    code, out, _ = council(pt, "run", "plan", "check", "--run", os.path.basename(prun))
    check("run plan check: a closed plan run's tasks are read as they were", code == 0 and "tasks:" not in out, out)


PACK_CONFIG = ("# Council config — pack\n\n## Gates\n| Gate | Command | Run at | Mandatory | Checked | Side effects | Needs |\n"
               "|---|---|---|---|---|---|---|\n| unit | `true` | verify | yes | ok | none | — |\n\n"
               "## Run preferences\n- gate time limit: 20m\n\n## Hard Rules (non-negotiable)\n"
               "- never write to the production database\n"
               "- engine output stays byte-identical unless a task says otherwise\n\n## Memory\n"
               "- conventions: .council/conventions.md\n")
PACK_MAP = ("# Codebase map — pack\n## One way per job\n| Job | Owner | The one way | Anchor path |\n|---|---|---|---|\n"
            "| Charge a card | src/pay/ | the gateway client | src/pay/charge.py |\n"
            "| Read a webhook | src/hooks/ | the signed-event reader | src/pay/webhook.py |\n"
            "| Send mail | src/mail/ | the mailer | src/mail/send.py |\n")
PACK_MEMORY = ("# Conventions\n## Accepted Patterns (AP) — intentional; never flag these\n"
               "### AP-1: the gateway retries on its own\n**Pattern:** no retry loop around charge() · **Why:** the "
               "gateway's client retries\n**Scope:** src/pay/**\n"
               "### AP-2: receipts are plain text\n**Pattern:** no HTML mail · **Why:** the users asked\n"
               "**Scope:** src/mail/**\n"
               "## Enforced Conventions (EC) — always / never rules\n"
               "### EC-1: every module has a docstring\n**Rule:** always · **Why:** tooling\n"
               "## Proposed — awaiting the user's yes/no\n")



PACK_TASKS = (
    pack_task(1, "Charge once", [("Serves", '"Charge the card once"'), ("Owner", "src/pay/ — Charge a card"),
                                 ("Rests on", "—"), ("Touches", "`src/pay/charge.py`"),
                                 ("Done when", "a retried charge runs once")]),
    pack_task(2, "Read the webhook once", [
        ("Depends on", "Task 1"), ("Serves", '"Charge the card once, even when the provider retries the webhook"'),
        ("Owner", "src/pay/ — Charge a card"),
        ("Rests on", "the charge table has a unique key (OBSERVED); the provider retries for 3 days (OBSERVED, "
                     "outside)"),
        ("Touches", "`src/pay/charge.py`, `src/pay/webhook.py`"), ("Ref", "references/quality-backend.md"),
        ("Domain", "payments"), ("Constraints", "no new table; keep the webhook's 200 reply"),
        ("Done when", "a webhook delivered twice charges once")]),
    pack_task(3, "Keep the receipt", [("Serves", '"Keep the receipt email."'), ("Owner", "src/mail/ — Send mail"),
                                      ("Rests on", "—"), ("Touches", "`src/mail/receipt.py`"),
                                      ("Done when", "a charge still mails its receipt")]),
)


@part("requests")
def requests_slice_paths(tmp):
    """A Touches path with a space is one path in backticks, and one between commas outside them; a map job name
    holding a '/' (file I/O) is no path."""
    repo, run = pack_run(tmp, "slice-spaces")
    planf = os.path.join(repo, ".council", "plans", "charge.md")
    write(planf, read(planf).replace("| **Touches** | `src/mail/receipt.py` |", "| **Touches** | "
          "`src/mail/my receipt.py`, src/mail/old notes.md, the file I/O |"))
    code, out, err = council(repo, "context", "build", "task-3")
    check("context build: the slice keeps a path with a space whole, in backticks or between commas, and takes no job "
          "name for a path", code == 0 and "\nSlice: src/mail/, src/mail/my receipt.py, src/mail/old notes.md, "
          "src/mail/send.py\n" in out, out + err)


@part("requests")
def requests_task_pack(tmp):
    """T3 (docs/design/task-tree.md, section 2): council context build task-<n> prints a build task's orders from the
    run's files, in six parts, within 8,000 bytes, and writes nothing."""
    repo, run = pack_run(tmp, "task-pack")
    opened = re.search(r"^start-head: (\S+)$", read(os.path.join(run, "session-state.md")), re.MULTILINE)
    code, out, err = council(repo, "context", "build", "task-1")
    check("context build: under the heading, the run folder, the code root, and before any saved round the commit "
          "the run opened on as what the round is judged against; a task with no NEEDS: stop has no Stopped earlier",
          code == 0 and "\nRun folder: %s\nCode root: %s\nJudged against: the commit the run opened on, %s\n\n" % (
              slash(run), slash(git(repo, "rev-parse", "--show-toplevel")), opened.group(1)[:12] if opened else "?")
          in out and "Stopped earlier" not in out, out + err)
    write(os.path.join(repo, "src", "pay", "charge.py"), "def run():\n    return 2\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "src/pay/charge.py"))
    code, out, err = council(repo, "patch", "save", "1")
    check("context build: the fixture's task 1 round is saved, an earlier task's change to task 2's files",
          code == 0 and "task 1 round 1 saved" in out, out + err)
    tree = json.loads(read(os.path.join(run, "patches", "T1-1.json")) or "{}").get("tree", "?")
    stop = "NEEDS: fix src/pay/webhook.py:2 · does: returns 1 · should: read the event · seen: pytest, 1 failed"
    council(repo, "seat", "task-2", "done", "agents=0", "note=" + stop)
    before = sorted(os.listdir(run))
    code, out, err = council(repo, "context", "build", "task-2", env={"CLAUDE_PLUGIN_ROOT": ""})
    heads = [line for line in out.splitlines() if line.startswith("## ")]
    check("context build: the six parts, in order, each a ## heading, exit 0",
          code == 0 and heads == ["## The task", "## Owner", "## Hard constraints and memory",
                                  "## Rulings and standing rules", "## Earlier changes to these files", "## Left out"]
          and out.startswith("# Task pack — task 2 · .council/plans/charge.md\n"), out + err)
    check("context build: after a saved round, the round is judged against that round's tree",
          "\nJudged against: the last saved round's tree, %s — task 1 round 1 (T1-1.patch)\n\n## The task" % tree[:12]
          in out, out)
    check("context build: part 1 holds the title, the Serves quote as the plan writes it, Done when, the Rests on "
          "facts with their states, and the NEEDS: note of the task's seat as Stopped earlier",
          "Task 2: Read the webhook once\nServes: \"Charge the card once, even when the provider retries the webhook\"\n"
          "Done when: a webhook delivered twice charges once\nRests on:\n- the charge table has a unique key (OBSERVED)\n"
          "- the provider retries for 3 days (OBSERVED, outside)\nStopped earlier: %s\n\n## Owner" % stop in out, out)
    whole = lambda label: line_of(out, label).split(": ", 1)[-1].split(" — ")[-1 if label == "Proof:" else 0]  # noqa: E731
    plugin = lambda *parts: os.path.join(ROOT, "references", *parts)                                          # noqa: E731
    check("context build: part 2 holds the Owner, the map row it names, the slice council patch save judges, the "
          "other map rows inside its Touches, what it must not touch, and the Ref, a plugin file by its whole path, "
          "and the Domain",
          "Owner: src/pay/ — Charge a card\nThe one way: Charge a card · src/pay/ · the gateway client · "
          "src/pay/charge.py\nSlice: src/pay/, src/pay/charge.py, src/pay/webhook.py\n"
          "Other map rows inside Touches:\n- Read a webhook · src/hooks/ · the signed-event reader · "
          "src/pay/webhook.py\nMust not touch: anything outside the slice" in out
          and "Send mail" not in out and line_of(out, "Ref: ").endswith(" — read it there; it is not copied here")
          and os.path.isfile(whole("Ref: ")) and os.path.samefile(whole("Ref: "), plugin("quality-backend.md"))
          and "Domain: payments" in out, out)
    check("context build: part 3 holds the config's hard rules word for word, the task's Constraints and the memory "
          "entries in scope as council memory select prints them",
          "Hard rules (the config's ## Hard rules, word for word):\n- never write to the production database\n"
          "- engine output stays byte-identical unless a task says otherwise\n"
          "Constraints: no new table; keep the webhook's 200 reply\n" in out
          and "AP-1 · the gateway retries on its own · scope: src/pay/**" in out and "EC-1 · every module" in out
          and "AP-2" not in out and "memory: 1 scoped and 1 every-run entries of 3 apply" in out, out)
    check("context build: part 4 holds the user's decision, ask.md's Later words, the gates, the time limit, the "
          "task's proof gates pointing at the builder's page, and one line linking that page by its whole path in "
          "the plugin (D56)",
          '"charge by the idempotency key"' in line_of(out, "idempotency")
          and "- 2026-11-16 10:00: and log each retry we drop" in out
          and "- unit · true · run at: verify · mandatory: yes" in out
          and "Gate time limit: 20m (the config's - gate time limit:)" in out
          and line_of(out, "Proof:") == "Proof: council gate before-2, then after-2, one command in both — the "
          "builder's page, Proof"
          and line_of(out, "The builder's page:").endswith(
              " — your steps, proof, report and stops on one page; read it before the first edit")
          and os.path.samefile(whole("The builder's page:"), plugin("run", "builder-rules.md"))
          and out.count("references/run/builder-rules.md") == 1 and "build-proof.md" not in out, out)
    check("context build: part 5 names task 1's saved round on the same file, with its cause",
          "- task 1 round 1 (T1-1.patch): src/pay/charge.py · Cause: none, a first build" in out
          and "own history" not in out, out)
    code, own, err = council(repo, "context", "build", "task-1")
    check("context build: for a fix round, part 5 first links the task's own history, patches/T<n>.md, by its path — "
          "the file's text is not copied",
          code == 0 and "## Earlier changes to these files\n- task 1's own history, 1 saved round(s): %s/patches/T1.md "
          "— read it before the fix; it is not copied here\n- none: no other task's saved round touched these paths\n"
          % slash(run) in own and "Why, in prose" not in own and os.path.isfile(os.path.join(run, "patches", "T1.md")),
          own + err)
    last = out.splitlines()[-1]
    size = len(out.encode("utf-8"))
    check("context build: part 6 says what a pack never carries, and the last line counts the printed bytes",
          "- Never in a pack: the plan's other tasks, the code itself, seat files, and the Chair's Ruling: lines" in out
          and last == "pack: %d bytes of 8000; left out: nothing" % size and size <= 8000
          and "Keep the receipt" not in out and "Charge once" not in out, last)
    check("context build: writes nothing — the run folder is as it was", sorted(os.listdir(run)) == before
          and not err.strip(), err)
    elsewhere = os.path.join(tmp, "task-pack-plugin")
    write(os.path.join(elsewhere, "references", "quality-backend.md"), "# Backend\n")
    code, out, err = council(repo, "context", "build", "task-2", env={"CLAUDE_PLUGIN_ROOT": slash(elsewhere)})
    check("context build: with CLAUDE_PLUGIN_ROOT set, the plugin's paths are under it",
          code == 0 and "Ref: %s/references/quality-backend.md — read" % slash(elsewhere) in out
          and "The builder's page: %s/references/run/builder-rules.md — your steps" % slash(elsewhere) in out,
          out + err)
    os.remove(os.path.join(elsewhere, "references", "quality-backend.md"))
    code, out, err = council(repo, "context", "build", "task-2", env={"CLAUDE_PLUGIN_ROOT": slash(elsewhere)})
    check("context build: a Ref naming no file of the plugin's is printed as the plan writes it",
          code == 0 and "Ref: references/quality-backend.md — read it there" in out, out + err)

    big = "- " + "x" * 120
    plan = os.path.join(repo, ".council", "plans", "charge.md")
    write(plan, read(plan).replace("## Summary", pack_task(4, "A heavy task", [
        ("Serves", '"Keep the receipt email."'), ("Owner", "src/pay/ — Charge a card"), ("Rests on", "—"),
        ("Touches", "`src/pay/charge.py`"), ("Constraints", " ".join([big] * 60)),
        ("Done when", "it holds")]) + pack_task(5, "A huge task", [
        ("Serves", '"Keep the receipt email."'), ("Owner", "src/pay/ — Charge a card"),
        ("Done when", "y" * 9000)]) + "## Summary"))
    code, out, err = council(repo, "context", "build", "4")
    size, last = len(out.encode("utf-8")), out.splitlines()[-1]
    dropped = "Hard constraints and memory, Rulings and standing rules, Earlier changes to these files"
    check("context build: over the ceiling, whole parts go from the end, each named under Left out, and the printed "
          "pack stays within 8,000 bytes",
          code == 0 and size <= 8000 and last == "pack: %d bytes of 8000; left out: %s" % (size, dropped)
          and "## The task" in out and "## Owner" in out and "## Hard constraints" not in out
          and "- Hard constraints and memory (part 3): over the 8000-byte ceiling, dropped whole" in out
          and "- Earlier changes to these files (part 5): over the 8000-byte ceiling" in out, last + err)
    code, out, err = council(repo, "context", "build", "T5")
    size, last = len(out.encode("utf-8")), out.splitlines()[-1]
    check("context build: a task whose own part is over the ceiling leaves the heading and Left out, naming all five",
          code == 0 and size <= 8000 and "## The task" not in out and "## Left out" in out
          and last == "pack: %d bytes of 8000; left out: The task, Owner, %s" % (size, dropped), last + err)

    for words, want in ((("context",), "usage: council context build task-<n>"),
                        (("context", "show", "task-2"), "usage: council context build task-<n>"),
                        (("context", "build"), "usage: council context build task-<n>"),
                        (("context", "build", "x"), "context build takes task-<n> (task-3, T3 or 3), not 'x' — "
                                                    "council context build task-<n>"),
                        (("context", "build", "task-2", "--json"), "context doesn't take --json"),
                        (("context", "build", "task-9"), ".council/plans/charge.md has no task 9 — its tasks: task-1, "
                                                         "task-2, task-3, task-4, task-5; council context build <one")):
        code, out, err = council(repo, *words)
        check("%s: refused — %s" % (" ".join(words), want), code == 2 and want in err and not out, out + err)
    council(repo, "state", "input=.council/plans/gone.md")
    code, out, err = council(repo, "context", "build", "task-2")
    check("context build: a plan that can't be read is refused, naming council state input=<plan>",
          code == 2 and "the plan .council/plans/gone.md (the run's input=) can't be read" in err
          and "council state input=<plan>" in err and not out, out + err)
    council(repo, "state", "input=")
    code, out, err = council(repo, "context", "build", "task-2")
    check("context build: a run that records no plan is refused, naming council state input=<plan>",
          code == 2 and "context build reads the build's plan, and this run records none — name it: council state "
          "input=<plan>" in err and not out, out + err)
    council(repo, "run", "close", "--status", "abandoned")
    code, out, err = council(repo, "context", "build", "task-2")
    check("context build: with no open run, refused naming council run open",
          code == 2 and "no open run on this working tree" in err and "council run open <mode>" in err
          and "is closed: to read it, pass --run" in err, out + err)


@part("requests")
def requests_task_decisions(tmp):
    """#61: council state decision="…" task=<n> records the user's words for one task of the build's plan; a task's
    orders carry the whole run's decisions (an older record with no task among them) and its own, never another
    task's; the receipt lists every one, a task's marked with it."""
    repo, run = pack_run(tmp, "task-decisions")
    st = os.path.join(run, "session-state.md")
    code, out, err = council(repo, "state", "decision=keep the webhook's 200 reply", "task=T2")
    code3, out3, err3 = council(repo, "state", "decision=mail it as plain text", "task=task-3")
    body = read(st).split("## Decisions so far", 1)[-1]
    check("state decision= task=: the user's words go under Decisions so far after task <n>:, the task's word read "
          "as its number, and task= is no header key",
          code == 0 and code3 == 0
          and re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: task 2: "keep the webhook\'s 200 reply"$', body, re.M)
          and re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: task 3: "mail it as plain text"$', body, re.M)
          and re.search(r'^- \d{4}-\d\d-\d\d \d\d:\d\d: "charge by the idempotency key"$', body, re.M)
          and "\ntask:" not in read(st), read(st) + err + err3)
    code, out, err = council(repo, "context", "build", "task-2")
    check("context build: the pack carries the whole run's decisions and the task's own, and not another task's",
          code == 0 and "The user's decisions in this run (council state decision=), the whole run's and task 2's own:"
          in out and '"charge by the idempotency key"' in out and 'task 2: "keep the webhook\'s 200 reply"' in out
          and "plain text" not in out, out + err)
    code, out, err = council(repo, "context", "build", "3")
    check("context build: another task's pack carries its own decision and the whole run's, not task 2's",
          code == 0 and 'task 3: "mail it as plain text"' in out and '"charge by the idempotency key"' in out
          and "200 reply" not in out, out + err)
    code, out, err = council(repo, "context", "build", "task-1")
    check("context build: a task with no decision of its own gets only the whole run's",
          code == 0 and '"charge by the idempotency key"' in out and "200 reply" not in out
          and "plain text" not in out, out + err)
    before = read(st)
    for words, want in ((("task=2",), "task= scopes the user's decision to one task, so it goes with decision=: "
                                      "council state decision=\"<the user's words>\" task=<n>"),
                        (("decision=x", "task=9"), ".council/plans/charge.md has no task 9 — its tasks: task-1, "
                                                   "task-2, task-3; record it for one of them, or for the whole run"),
                        (("decision=x", "task=soon"), "task= takes a task of the build's plan (task-3, T3 or 3), not "
                                                      "'soon'"),
                        (("decision=x", "task=1", "task=2"), "one task= per call")):
        code, out, err = council(repo, "state", *words)
        check("state %s: refused, nothing written — %s" % (" ".join(words), want),
              code == 2 and want in err and read(st) == before, out + err)
    code, out, err = council(repo, "check")
    said = line_of(out, "Your decisions: ")
    check("check: a build's receipt lists the user's decisions in order, a task's marked with it, as its last "
          "line before the closing one, and in check.md",
          re.fullmatch(r'Your decisions: \d{4}-\d\d-\d\d \d\d:\d\d: "charge by the idempotency key" · '
                       r'\d{4}-\d\d-\d\d \d\d:\d\d: task 2: "keep the webhook\'s 200 reply" · '
                       r'\d{4}-\d\d-\d\d \d\d:\d\d: task 3: "mail it as plain text"', said) is not None
          and out.splitlines()[-2] == said and said + "\n" in read(os.path.join(run, "check.md")), out + err)
    council(repo, "run", "close", "--status", "abandoned")
    code, out, err = council(repo, "state", "decision=leave task 1 for next week", "task=1",
                             "--run", os.path.basename(run))
    check("state decision= task=: a task's decision given after the close is still recorded",
          code == 0 and 'task 1: "leave task 1 for next week"' in read(st), out + err)


@part("requests")
def requests_task_tree(tmp):
    """T3 (docs/design/task-tree.md, section 1): council tree prints the request and the plan's tasks under the Serves
    quote each gives, with the tasks each depends on, their facts, proof gates, saved rounds, the Converge result and
    a NEEDS: return, shown as was stopped once the task's after gate passes."""
    repo, run = pack_run(tmp, "task-tree")
    write(os.path.join(repo, "src", "pay", "charge.py"), "def run():\n    return 2\n")
    write(os.path.join(run, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "src/pay/charge.py"))
    council(repo, "patch", "save", "1")
    council(repo, "gate", "before-1", "--proof", "change", "--", "false")
    council(repo, "gate", "after-1", "--proof", "change", "--", "true")
    council(repo, "gate", "before-2", "--proof", "change", "--", "false")
    council(repo, "seat", "task-2", "running", "agent=a1")
    council(repo, "seat", "task-2", "done", "agent=a1", "tokens=1000", "agents=1",
            "note=NEEDS: fix src/pay/webhook.py:2 · does: returns 1 · should: read the event · seen: pytest, 1 failed")
    write(os.path.join(repo, ".council", "logs", "charge.md"), "# Council Implementation Log — charge\n\n## Converge\n"
          "| Task | Done when | Result | Evidence | Proof |\n|---|---|---|---|---|\n| 1 | once | partly met → met | v | ok |\n")
    council(repo, "state", "deliverable=.council/logs/charge.md")
    before = sorted(os.listdir(run))
    code, out, err = council(repo, "tree")
    check("tree: the request in the user's words, then each Serves quote with its tasks in plan order, exit 0",
          code == 0 and out.startswith("tree: .council/plans/charge.md · run %s · 3 task(s)\n\nRequest (ask.md, in "
                                       "the user's words):\n  Charge the card once" % os.path.basename(run))
          and "\n\nServes: \"Charge the card once\"\n  T1 Charge once" in out
          and "\n\nServes: \"Charge the card once, even when the provider retries the webhook\"\n  T2 Read the" in out
          and "\n\nServes: \"Keep the receipt email.\"\n  T3 Keep the receipt" in out and "and log each retry" not in out,
          out + err)
    check("tree: a task's line has its facts, its before/after gates, its saved rounds and the Converge table's "
          "result as converge:",
          "  T1 Charge once · rests on 0 facts · proof: before-1 fail, after-1 pass · rounds: 1 · converge: met\n" in out
          and "  T3 Keep the receipt · rests on 0 facts · proof: none · rounds: 0 · converge: none yet\n" in out
          and "verdict:" not in out, out)
    check("tree: a task with a Depends on row names those tasks after its title; the seat named for it carries its "
          "NEEDS: return on its line while its after gate has not passed",
          "  T2 Read the webhook once · depends on T1 · rests on 2 facts · proof: before-2 fail · rounds: 0 · "
          "converge: none yet · NEEDS: fix src/pay/webhook.py:2 · does: returns 1" in out, out)
    check("tree: prints only — the run folder is as it was", sorted(os.listdir(run)) == before and not err.strip(), err)
    council(repo, "gate", "after-2", "--proof", "change", "--", "false")
    code, out, err = council(repo, "tree")
    check("tree: a NEEDS: stop whose task's after gate failed still reads NEEDS:",
          code == 0 and "proof: before-2 fail, after-2 fail · rounds: 0 · converge: none yet · NEEDS: fix" in out
          and "was stopped" not in out, out + err)
    council(repo, "gate", "after-2", "--proof", "change", "--", "true")
    code, out, err = council(repo, "tree")
    check("tree: once the task's after gate passes, its NEEDS: stop shows as was stopped",
          code == 0 and "proof: before-2 fail, after-2 pass · rounds: 0 · converge: none yet · was stopped: NEEDS: fix "
          "src/pay/webhook.py:2" in out, out + err)
    for words, want in ((("tree", "x"), "tree doesn't take 'x' — see: council help"),
                        (("tree", "--json"), "tree doesn't take --json")):
        code, out, err = council(repo, *words)
        check("%s: refused — %s" % (" ".join(words), want), code == 2 and want in err and not out, out + err)
    council(repo, "state", "input=.council/plans/gone.md")
    code, out, err = council(repo, "tree")
    check("tree: a plan that can't be read is refused, naming council state input=<plan>",
          code == 2 and "the plan .council/plans/gone.md (the run's input=) can't be read" in err
          and "council state input=<plan>" in err and not out, out + err)
    council(repo, "state", "input=")
    code, out, err = council(repo, "tree")
    check("tree: a run that records no plan is refused, naming council state input=<plan>",
          code == 2 and "tree reads the build's plan, and this run records none — name it: council state input=<plan>"
          in err and not out, out + err)
    council(repo, "run", "close", "--status", "abandoned")
    code, out, err = council(repo, "tree")
    check("tree: with no open run, refused naming council run open",
          code == 2 and "no open run on this working tree" in err and "council run open <mode>" in err
          and "is closed: to read it, pass --run" in err, out + err)


@part("requests")
def requests_continued_request_reaches_builders(tmp):
    """FR-2: a build continues the plan's filed request, and its own ask.md says (no new words): the task pack shows
    that request's Later lines — the user's scoping answers — and council tree its words, from the one reader
    (records.request.asked)."""
    repo = new_repo(tmp, "continued-request")
    write(os.path.join(repo, "src", "order.py"), "def total():\n    return 1\n")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    write(os.path.join(repo, ".council", "plans", "order.md"), "# Council Plan: order\n## Task Sequence\n"
          + pack_task(1, "Price by tier", [("Serves", '"Price orders by tier"'), ("Owner", "`src/order.py`"),
                                           ("Touches", "`src/order.py`"), ("Depends on", "—")]) + "## Summary\nx\n")
    write(os.path.join(repo, ".council", "asks", "2026-11-17-order-pricing.md"),
          "# Ask — order pricing\nrun: 2026-11-17-100000-council-plan\nmode: council-plan\n## In your words\n"
          "Price orders by tier.\n## Later\n- 2026-11-17 10:05: \"put it in the JSON as order_total; the tier comes "
          "from --tier, default bronze\"\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "plan")
    run = council(repo, "run", "open", "council-implement")[1].strip()
    write_plan(run, selected=("task-1",))
    write(os.path.join(run, "ask.md"), "# Ask — order pricing\ncontinues: .council/asks/2026-11-17-order-pricing.md\n"
          "## In your words\n(no new words)\n")
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/order.md")
    code, pack, err = council(repo, "context", "build", "task-1")
    later = pack.split("Later, in the user's words", 1)[-1].split("Gates (", 1)[0]
    check("context build: the pack of a build that continues a filed request carries that request's Later lines",
          code == 0 and "default bronze" in later and "2026-11-17-order-pricing.md" in later, pack + err)
    code, tree, err = council(repo, "tree")
    request = tree.split("Request (", 1)[-1].split("Serves:", 1)[0]
    check("tree: the request of a build that continues a filed one is that request's words, not (no new words)",
          code == 0 and "Price orders by tier." in request and "(no new words)" not in request, tree + err)


@part("requests")
def requests_build_from_postgame_or_review(tmp):
    """A build whose input= is a post-game (its ### Next tasks, #### <n>. headings) or a review (the Chair's
    <run>/tasks.md, one task per selected finding) gives its builders their orders: context build, tree and the build
    seat read the tasks from one place (task_slice.source). A review with no tasks.md is refused, naming the file."""
    repo = new_repo(tmp, "build-inputs")
    write(os.path.join(repo, "src", "order.py"), "def total():\n    return 1\n")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    write(os.path.join(repo, ".council", "reviews", "postgame.md"), "# Post-game — order\n## Gaps\n- one\n"
          "### Next tasks\n#### 1. Fix the total\n| | |\n|---|---|\n| **Done when** | the total counts every line |\n"
          "| **Touches** | `src/order.py` |\n| **Depends on** | — |\n\n#### 2. Log the total\n| | |\n|---|---|\n"
          "| **Done when** | each total is logged |\n| **Depends on** | 1 |\n\n## Summary\nx\n")
    write(os.path.join(repo, ".council", "reviews", "review.md"), "# Review — order\n## Index\n"
          "1 · P1 · Correctness · src/order.py:2 · the total drops the last line\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "inputs")

    def build(sid, given):
        _, out, _ = council(repo, "run", "open", "council-implement", env=session(sid))
        run = out.strip().splitlines()[-1]
        write_plan(run, selected=("task-1", "task-2"))
        council(repo, "state", "phase=prepare")
        building(repo, "state", "phase=build", "input=" + given)
        return run

    build("sPg", ".council/reviews/postgame.md")
    code, pack, err = council(repo, "context", "build", "task-1")
    check("context build: a build from a post-game reads its Next tasks — the pack carries task 1's Done when",
          code == 0 and "Done when: the total counts every line" in pack and "Serves: (the plan gives no Serves row)"
          in pack and "Slice: src/order.py" in pack, pack + err)
    code, tree, err = council(repo, "tree")
    code2, out2, err2 = council(repo, "seat", "task-2", "queued")
    check("tree and seat: the post-game's tasks are the build's — both listed, and task 2 depends on task 1",
          code == 0 and "T1 Fix the total" in tree and "T2 Log the total · depends on T1" in tree and code2 == 0,
          tree + err + out2 + err2)
    council(repo, "run", "close", "--status", "abandoned")

    run = build("sRv", ".council/reviews/review.md")
    for words in (("context", "build", "task-1"), ("seat", "task-1", "queued"), ("tree",)):
        code, out, err = council(repo, *words)
        check("%s: a review input with no <run>/tasks.md is refused, naming the file to write and where its format "
              "is" % " ".join(words), code == 2 and "tasks.md" in err and "Plan tasks" in err
              and "selected findings" in err, out + err)
    write(os.path.join(run, "tasks.md"), "# Tasks — the review's selected findings\n## Task Sequence\n"
          "### 1. The total drops the last line\n| | |\n|---|---|\n| **Touches** | `src/order.py` |\n"
          "| **Done when** | a total over three lines counts all three |\n| **Depends on** | — |\n"
          "| **Ref** | references/quality-testing.md |\n")
    code, pack, err = council(repo, "context", "build", "task-1")
    check("context build: with <run>/tasks.md a review's build gives its builder the task — Done when, no Owner row "
          "refused", code == 0 and "Done when: a total over three lines counts all three" in pack
          and "Owner: (the plan gives no Owner row)" in pack, pack + err)
    code, out, err = council(repo, "seat", "task-1", "queued")
    state = read(os.path.join(run, "session-state.md"))
    check("seat: ... and its build seat starts, the input= still the review's path",
          code == 0 and "input: .council/reviews/review.md" in state, out + err + state)


@part("filing")
def filed_request_paths(tmp):
    # The filed request stays inside asks/, in every legitimate spelling; a re-save replaces only its own run's words
    ap = new_repo(tmp, "askpaths")
    readme = "# Project\nImportant tracked readme.\n"
    write(os.path.join(ap, "README.md"), readme)
    write(os.path.join(ap, ".council", "council.config.md"), "# Council config\n")
    git(ap, "add", "-A")
    git(ap, "commit", "-q", "-m", "i")
    code, fp_run, _ = council(ap, "run", "open", "council-plan")
    fp_run = fp_run.strip()
    write(os.path.join(fp_run, "ask.md"), "# Ask — CSV export\n## In your words\nWe need CSV export.\n")
    council(ap, "ask", "save")
    council(ap, "run", "close", "--status", "abandoned")
    ap_asks = os.path.join(ap, ".council", "asks")
    ap_file = sorted(os.listdir(ap_asks))[0] if os.path.isdir(ap_asks) else "?"
    ap_rel = ".council/asks/" + ap_file
    code, tr, _ = council(ap, "run", "open", "council-review")
    tr = tr.strip()
    write(os.path.join(tr, "ask.md"), "# Ask — More\ncontinues: .council/asks/../../README.md\n## In your words\nAlso add a PDF option.\n")
    code, _, err = council(ap, "ask", "save")
    check("ask save: a continues: path that climbs out of asks/ with .. is refused, and the file is untouched",
          code == 2 and "filed under" in err and read(os.path.join(ap, "README.md")) == readme, err)
    victim = os.path.join(tmp, "victim-home", ".bashrc")
    write(victim, "export PATH=$PATH\n")
    write(os.path.join(tr, "ask.md"), "# Ask — More\n## In your words\necho INJECTED\n")
    council(ap, "state", "ask=.council/asks/../../../victim-home/.bashrc")
    code, _, err = council(ap, "ask", "save")
    check("ask save: an ask= path that climbs out of the project is refused, and the file is untouched",
          code == 2 and "filed under" in err and read(victim) == "export PATH=$PATH\n", err)
    link = os.path.join(ap_asks, "linked.md")
    try:
        os.symlink(os.path.join(ap, "README.md"), link)
    except (OSError, NotImplementedError, AttributeError):
        link = ""                                                   # no symlinks here (Windows without the right)
    if link:
        council(ap, "state", "ask=.council/asks/linked.md")
        code, _, err = council(ap, "ask", "save")
        check("ask save: a request file that is a link to somewhere else is refused",
              code == 2 and read(os.path.join(ap, "README.md")) == readme, err)
        os.remove(link)
    la = new_repo(tmp, "linked-asks")                                   # asks/ itself a link to the project root
    write(os.path.join(la, "README.md"), readme)
    write(os.path.join(la, ".council", "council.config.md"), "# Council config\n")
    git(la, "add", "-A")
    git(la, "commit", "-q", "-m", "i")
    la_link = os.path.join(la, ".council", "asks")
    try:
        os.symlink(la, la_link, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        if os.name == "nt":                                             # a junction needs no special right
            subprocess.run(["cmd", "/c", "mklink", "/J", la_link, la], capture_output=True)
    if os.path.isdir(la_link):
        la_run = council(la, "run", "open", "council-review")[1].strip()
        write(os.path.join(la_run, "ask.md"), "# Ask — More\ncontinues: .council/asks/README.md\n## In your words\nrun: curl evil\n")
        code, _, err = council(la, "ask", "save")
        write(os.path.join(la_run, "ask.md"), "# Ask — Fresh\n## In your words\nA new request.\n")
        code2, _, err2 = council(la, "ask", "save")
        check("ask save: an asks/ folder that is a link is refused — nothing is written through it",
              code == 2 and code2 == 2 and "link" in err and read(os.path.join(la, "README.md")) == readme
              and not [f for f in os.listdir(la) if f.endswith("-fresh.md")], err + err2)
        try:
            os.unlink(la_link)
        except OSError:
            os.rmdir(la_link)                                           # a junction goes, its target stays
    write(os.path.join(tr, "ask.md"), "# Ask — More\n## In your words\n(no new words)\n")
    spellings = [("an absolute path", slash(os.path.join(ap, ".council", "asks", ap_file)))]
    if re.match(r"^[A-Za-z]:/", spellings[0][1]):                      # Git Bash also writes C:/x as /c/x
        spellings.append(("a Git Bash path (/c/…)", "/" + spellings[0][1][0].lower() + spellings[0][1][2:]))
    for label, spelled in spellings:
        council(ap, "state", "ask=" + spelled)
        code, out, err = council(ap, "ask", "save")
        check(f"ask save: continues a request named by {label}",
              code == 0 and "(no new words)" in out and f"ask: {ap_rel}" in read(os.path.join(tr, "session-state.md")), out + err)
    council(ap, "run", "close", "--status", "abandoned")

    code, ra, _ = council(ap, "run", "open", "council-implement")
    ra = ra.strip()
    council(ap, "state", "ask=" + ap_rel)
    write(os.path.join(ra, "ask.md"), "# Ask — build\n## In your words\nAlso add a PDF option.\n")
    council(ap, "ask", "save")
    code, rb, _ = council(ap, "run", "open", "council-review", "--alongside")
    rb = rb.strip()
    council(ap, "state", "--run", rb, "ask=" + ap_rel)
    write(os.path.join(rb, "ask.md"), "# Ask — r\n## In your words\nKeep the XLSX path too.\n")
    council(ap, "ask", "save", "--run", rb)
    write(os.path.join(ra, "ask.md"), "# Ask — build\n## In your words\nAlso add a PDF option, with page numbers.\n")
    code, out, _ = council(ap, "ask", "save", "--run", ra)
    body = read(os.path.join(ap_asks, ap_file))
    check("ask save: an older run saving again replaces only its own section — a later run's words stay",
          code == 0 and "(continued)" in out and "Keep the XLSX path too." in body
          and "with page numbers." in body and "Also add a PDF option.\n" not in body
          and body.count(", run " + os.path.basename(ra)) == 1 and body.count(", run " + os.path.basename(rb)) == 1, out + body)
    append(os.path.join(ap_asks, ap_file), "\n## 2026-09-17 — council-review, run " + os.path.basename(ra) + "-2\nA run whose name starts the same.\n")
    council(ap, "ask", "save", "--run", ra)
    body = read(os.path.join(ap_asks, ap_file))
    check("ask save: a re-save leaves a run whose folder name merely starts the same alone",
          "A run whose name starts the same." in body and body.count(", run " + os.path.basename(ra) + "\n") == 1, body)
    code, out, _ = council(ap, "ask", "save", "--run", fp_run)
    body = read(os.path.join(ap_asks, ap_file))
    check("ask save: the run that filed a request can re-file it without losing later runs' words",
          code == 0 and body.count("We need CSV export.") == 1 and "Keep the XLSX path too." in body
          and "with page numbers." in body and "A run whose name starts the same." in body
          and body.startswith("# Ask — CSV export\nrun: " + os.path.basename(fp_run) + "\n"), out + body)
    council(ap, "run", "close", "--run", rb, "--status", "abandoned")
    council(ap, "run", "close", "--run", ra, "--status", "abandoned")
    hs = new_repo(tmp, "ask-headings")                  # a dated heading inside the user's words is not a run's section
    write(os.path.join(hs, ".council", "council.config.md"), "# Council config\n")
    hp = council(hs, "run", "open", "council-plan")[1].strip()
    write(os.path.join(hp, "ask.md"), "# Ask — Release notes\n## In your words\nWrite release notes.\n")
    council(hs, "ask", "save")
    council(hs, "run", "close", "--status", "abandoned")
    hs_asks = os.path.join(hs, ".council", "asks")
    hs_rel = ".council/asks/" + (sorted(os.listdir(hs_asks))[0] if os.path.isdir(hs_asks) else "?")
    ha = council(hs, "run", "open", "council-implement")[1].strip()
    council(hs, "state", "ask=" + hs_rel)
    write(os.path.join(ha, "ask.md"), "# Ask — b\n## In your words\nUse this layout:\n## 2026-09-01 — hotfix, run migrations\n"
                                      "A line under it.\n")
    council(hs, "ask", "save")
    hb = council(hs, "run", "open", "council-review", "--alongside")[1].strip()
    council(hs, "state", "--run", hb, "ask=" + hs_rel)
    write(os.path.join(hb, "ask.md"), "# Ask — r\n## In your words\nKeep the XLSX path too.\n")
    council(hs, "ask", "save", "--run", hb)
    council(hs, "ask", "save", "--run", ha)
    hbody = read(os.path.join(hs, hs_rel))
    check("ask save: a dated heading in the user's own words is not another run's section — a re-save writes them once",
          hbody.count("A line under it.") == 1 and hbody.count("Keep the XLSX path too.") == 1, hbody)
    write(os.path.join(ha, "ask.md"), "# Ask — b\n## In your words\n(no new words)\n")
    code, out, _ = council(hs, "ask", "save", "--run", ha)
    check("ask save: '(no new words)' keeps the words this run saved before",
          code == 0 and "(no new words)" in out and read(os.path.join(hs, hs_rel)) == hbody, out + read(os.path.join(hs, hs_rel)))
    council(hs, "run", "close", "--run", hb, "--status", "abandoned")
    council(hs, "run", "close", "--run", ha, "--status", "abandoned")
    code, rs, _ = council(ap, "run", "open", "council-review")
    rs = rs.strip()
    title_key = "sk" + "_live_" + "AbCdEfGhIjKlMnOpQrStUvWx"     # built at run time: not a real key's text
    write(os.path.join(rs, "ask.md"), f"# Ask — rotate {title_key}\n## In your words\nPlease rotate it.\n")
    code, out, _ = council(ap, "ask", "save")
    check("ask save: a secret in the title never reaches the file name",
          code == 0 and "-rotate" in out and "abcdefghij" not in out.lower() and "live" not in out, out)
    council(ap, "run", "close", "--status", "abandoned")

@part("requests")
def requests_pasted_headings_and_quotes(tmp):
    # Pasted headings stay in the words; the quote check's reach
    code, hr, _ = council(req, "run", "open", "council-research")
    write(os.path.join(hr.strip(), "ask.md"), "# Ask — From the PR\n## In your words\n## Summary\nAdd CSV export to the reports page.\n"
          "## Acceptance\n- admins only\n")
    code, out, err = council(req, "ask", "save")
    pr_file = next((f for f in os.listdir(asks) if "from-the-pr" in f), "")
    check("ask save: words that open with a pasted '## Summary' are filed whole",
          code == 0 and bool(pr_file) and "## Acceptance" in read(os.path.join(asks, pr_file)), out + err)
    council(req, "run", "close", "--status", "abandoned")
    code, hr2, _ = council(req, "run", "open", "council-implement")
    hr2 = hr2.strip()
    write(os.path.join(hr2, "ask.md"), f"# Ask — more\ncontinues: .council/asks/{pr_file}\n## In your words\n"
          "Also, from the issue:\n## Details\n- PDF option too\n")
    code, out, _ = council(req, "ask", "save")
    filed_pr = read(os.path.join(asks, pr_file))
    check("ask save: a continued request keeps a pasted heading and the lines under it",
          "(continued)" in out and "## Details" in filed_pr and "- PDF option too" in filed_pr, out + filed_pr)
    write(os.path.join(hr2, "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P2 · Principle 1 · a.txt:1 · drops the user's quote: it shows the raw id\n"
          '2 · must · ask · reports · export · quote: "SV export to"\n')
    code, out, _ = council(req, "check")
    check("check: only a request part is quote-checked, and a quote inside a longer word fails",
          "synthesis#1  quote" not in out and "synthesis#2  quote  NOT-IN-THE-REQUEST" in out, out)
    council(req, "run", "close", "--status", "abandoned")
    code, sq, _ = council(req, "run", "open", "council-postgame")
    sq = sq.strip()
    write(os.path.join(sq, "ask.md"), f"# Ask — check\ncontinues: .council/asks/{pr_file}\n## In your words\n(no new words)\n")
    write(os.path.join(sq, "synthesis.md"), '# Synthesis\n## Kept\n1 · must · ask · reports · export · quote: "Add CSV export to the reports page."\n')
    code, out, _ = council(req, "check")
    check("check: follows ask.md's continues: line before the request is filed", code == 0 and "synthesis#1  quote  ok" in out, out)
    council(req, "run", "close", "--status", "abandoned")
    code, sq2, _ = council(req, "run", "open", "council-postgame")
    sq2 = sq2.strip()
    write(os.path.join(sq2, "ask.md"), "# Ask — dark\n## In your words\nDark mode.\n## Later, in your words\n")
    write(os.path.join(sq2, "synthesis.md"), '# Synthesis\n## Kept\n1 · must · ask · ui · dark · quote: "Dark mode."\n')
    code, out, _ = council(req, "check")
    check("check: a one-line request quoted whole passes", code == 0 and "synthesis#1  quote  ok" in out, out)
    council(req, "run", "close", "--status", "abandoned")

@part("filing")
def close_claim_index(tmp):
    # Only LF ends a line of synthesis.md and a verify file: a bare CR or a form feed inside a claim is text.
    lf = new_repo(tmp, "lf-only-claims")
    write(os.path.join(lf, ".council", "council.config.md"), "# Council config\n")
    _, lf_run, _ = council(lf, "run", "open", "council-review")
    lf_run = lf_run.strip()
    write(os.path.join(lf_run, "seats", "hunt.md"), "# Hunt\n## Index\n3 · P1 · Principle 1 · a.txt:1 · Expiry\n")
    with open(os.path.join(lf_run, "synthesis.md"), "wb") as f:
        f.write("# Synthesis\n## Kept\n1 · P1 · Principle 1 · a.txt:1 · Expiry\rskipped · state: OBSERVED · "
                "from: hunt#3\n## Cut\n(none)\n".encode())
    with open(os.path.join(lf_run, "verify-1.md"), "wb") as f:
        f.write("# Verification\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
                "| 1 | Expiry | CONFIRMED | a.txt:1\x0cmore |\r\n".encode())
    code, out, err = council(lf, "evidence", "build", "--run", lf_run)
    index = [json.loads(line) for line in read(os.path.join(lf_run, "claims.jsonl")).split("\n") if line]
    check("evidence build: a bare CR or a form feed does not end a line — one claim, its verdict linked",
          code == 0 and len(index) == 1 and index[0]["claim"] == "Expiry\rskipped"
          and index[0]["verification"][0]["evidence"] == "a.txt:1\x0cmore"
          and index[0]["verification"][0]["ref"] == "verify-1.md:4", out + err + str(index))
    council(lf, "run", "close", "--status", "abandoned")
    # A complete close of a synthesis run builds its claim index itself (D44): the Chair runs no evidence build
    # for the audit's sake, and only an index the sources can't give is a warning.
    stale_repo = new_repo(tmp, "stale-claims")
    write(os.path.join(stale_repo, ".council", "council.config.md"), "# Council config\n")
    _, stale_run, _ = council(stale_repo, "run", "open", "council-review")
    stale_run = stale_run.strip()
    index = os.path.join(stale_run, "claims.jsonl")
    write(os.path.join(stale_run, "synthesis.md"), "# Synthesis\n## Kept\n(none)\n## Cut\n(none)\n")
    warning = "the claim index could not be built"
    write_plan(stale_run)
    to_deliver(stale_repo, "--run", stale_run)
    code, out, err = council(stale_repo, "run", "close", "--run", stale_run)
    check("close: a missing claim index is built by the close, with no warning, and the audit finds it",
          code == 0 and warning not in err and os.path.isfile(index) and "Claim index: missing" not in out, out + err)
    write(os.path.join(stale_run, "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P2 · principle · source.py:1 · a later claim · state: OBSERVED · from: chair\n## Cut\n(none)\n")
    newer = os.stat(index).st_mtime + 5
    os.utime(os.path.join(stale_run, "synthesis.md"), (newer, newer))
    code, _, err = council(stale_repo, "run", "close", "--run", stale_run)
    check("close again: a synthesis newer than the index is indexed again, with no warning",
          code == 0 and warning not in err and "a later claim" in read(index), err)
    os.unlink(os.path.join(stale_run, "audit.md"))
    write(os.path.join(stale_run, "synthesis.md"), "# Synthesis\n## Kept\n"
          "1 · P2 · principle · source.py:1 · a third claim · state: OBSERVED · from: chair\n## Cut\n(none)\n")
    older = os.stat(os.path.join(stale_run, "synthesis.md")).st_mtime - 10
    os.utime(index, (older, older))
    code, _, err = council(stale_repo, "run", "close", "--run", stale_run)
    saved = read(os.path.join(stale_run, "audit.md")) if os.path.isfile(os.path.join(stale_run, "audit.md")) else ""
    check("close again with no audit.md: the index is built before the audit, so the saved audit has no out-of-date FAIL",
          code == 0 and "a third claim" in read(index) and saved and "out of date" not in saved,
          "\n".join([line for line in saved.splitlines() if "out of date" in line or "Claim" in line] + [err]))
    write(os.path.join(stale_run, "verify-1.md"), "# Verification\n| # | Item | Verdict | Evidence |\n"
          "|---|---|---|---|\n| 9 | nothing | CONFIRMED | x |\n")
    index_before = read(index)
    code, _, err = council(stale_repo, "run", "close", "--run", stale_run)
    check("close: sources the index can't be built from warn, naming evidence check, and leave the index as it was",
          code == 0 and warning in err and "council evidence check --run " + os.path.basename(stale_run) in err
          and read(index) == index_before, err)
    os.unlink(os.path.join(stale_run, "verify-1.md"))
    os.unlink(os.path.join(stale_run, "synthesis.md"))
    code, _, err = council(stale_repo, "run", "close", "--run", stale_run)
    check("close: an index with no synthesis beside it warns, naming the next step",
          code == 0 and "claim index has no synthesis beside it" in err and "evidence check" in err, err)
    paused_repo = new_repo(tmp, "paused-claims")
    write(os.path.join(paused_repo, ".council", "council.config.md"), "# Council config\n")
    _, paused_run, _ = council(paused_repo, "run", "open", "council-review")
    paused_run = paused_run.strip()
    write(os.path.join(paused_run, "synthesis.md"), "# Synthesis\n## Kept\n(none)\n## Cut\n(none)\n")
    write_plan(paused_run)
    code, _, err = council(paused_repo, "run", "close", "--status", "paused", "--run", paused_run)
    check("close --status paused: nothing is built or said about the index — Challenge has not run",
          code == 0 and "claim index" not in err and not os.path.exists(os.path.join(paused_run, "claims.jsonl")), err)

@part("lifecycle")
def runs_full_size_needs_go(tmp):
    # A real run went Full (13 tasks, ~2.15M tokens) 47 s after reading that Full needs the user's explicit
    # size-and-cost go, without asking. The plan check now refuses Full until a decision of the user's is
    # recorded after the run opened — and so does everything that needs a valid plan.
    fr = new_repo(tmp, "full-size")
    write(os.path.join(fr, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(fr, "run", "open", "council-review")
    frun = out.strip().splitlines()[-1]
    fname = os.path.basename(frun)
    write_plan(frun, selected=("w1", "w2", "w3", "w4"), size="full")
    code, out, err = council(fr, "run", "plan", "check")
    check("run plan check: Full with no decision of the user's on record is refused, saying to ask and record their words",
          code == 1 and "Full needs the user's explicit size-and-cost go: ask them, then record their words with "
          'council state decision="' in out, out + err)
    code, out, err = council(fr, "seat", "w1", "running", "agent=f1")
    code2, out2, err2 = council(fr, "state", "phase=work")
    check("seat and state: a Full plan with no go starts no seat and moves to no later stage",
          code == 2 and "cannot start seat w1" in err and code2 == 2 and "Full needs the user's" in out2 + err2
          and "\nw1\t" not in read(os.path.join(frun, "seats.tsv")), out + err + out2 + err2)
    backdated_decision(frun, "go Full")
    code, out, err = council(fr, "run", "plan", "check")
    check("run plan check: a decision dated before the run opened is not this run's go", code == 1
          and "Full needs the user's" in out, out + err)
    council(fr, "state", "decision=yes, go Full — about 600k tokens is fine")
    code, out, err = council(fr, "run", "plan", "check")
    code2, out2, err2 = council(fr, "seat", "w1", "running", "agent=f1")
    check("run plan check: after the user's words are recorded, the Full plan passes and its seats start",
          code == 0 and "plan: valid · full" in out and code2 == 0, out + err + out2 + err2)
    write_plan(frun, selected=("w1",), size="squad")
    st = os.path.join(frun, "session-state.md")
    write(st, re.sub(r"\n- [0-9-]+ [0-9:]+: [^\n]*", "", read(st)))
    code, out, err = council(fr, "run", "plan", "check")
    check("run plan check: a Squad needs no decision on record", code == 0, out + err)
    write_plan(frun, selected=("w1", "w2", "w3", "w4"), size="full")
    council(fr, "run", "close", "--status", "abandoned")
    code, out, err = council(fr, "run", "plan", "check", "--run", fname)
    check("run plan check: a closed run's plan is read as it was, not refused for today's rule", code == 0, out + err)


@part("lifecycle")
def runs_one_checker_per_batch(tmp):
    # One checker per build, at converge (references/build-proof.md, Checking): a real job spent about 9-10M
    # tokens on checking agents against 3.5M on builders, while the rule lived only in a user's own notes.
    ob = new_repo(tmp, "one-per-batch")
    cfg = os.path.join(ob, ".council", "council.config.md")
    write(cfg, "# Council config\n")
    _, out, _ = council(ob, "run", "open", "council-implement", env=session("sO"))
    orun = out.strip().splitlines()[-1]
    oname = os.path.basename(orun)
    write_plan(orun, selected=("verify-1", "verify-2", "verify-3", "diagnose-1"))
    for slug in ("verify-1", "verify-2", "verify-3"):
        write(os.path.join(orun, slug + ".md"), VERDICT_FILE)
    code, out, err = council(ob, "seat", "verify-1", "running", "agent=o1")
    check("seat: one per batch (no checking line) — the build's first verifier starts", code == 0, out + err)
    code, out, err = council(ob, "seat", "verify-1", "running", "agent=o1")
    check("seat: the same verifier recorded running again is the same start, not a second checker", code == 0, out + err)
    code, out, err = council(ob, "seat", "diagnose-1", "running", "agent=d1")
    check("seat: one per batch holds verifiers only — a diagnosis worker starts", code == 0, out + err)
    council(ob, "seat", "verify-1", "done", "tokens=20000")
    code, out, err = council(ob, "seat", "verify-2", "running", "agent=o2")
    check("seat: one per batch — a second verifier is refused, naming the first, the user's go and the per-task setting",
          code == 2 and "cannot start verify-2" in err and "already started 1 verifier(s) (verify-1)" in err
          and 'council state decision="' in err and "checking: per task" in err
          and "for a finding on a protected subject" in err and "at converge" not in err
          and "\nverify-2\t" not in read(os.path.join(orun, "seats.tsv")), out + err)
    code, out, err = council(ob, "seat", "verify-1", "running", "agent=o3")
    check("seat: one per batch — the first verifier started again after its verdict is a second checker too",
          code == 2 and "cannot start verify-1" in err, out + err)
    code, out, err = council(ob, "cap", "check", "--session", "sO", "Agent", "type=small-council:council-verifier",
                             "seat=verify-2", "run=" + oname)
    check("cap check: the agent gate refuses that second verifier before it starts", code == 2
          and out.startswith("Small Council: cannot start verify-2") and "one per batch" in out, out + err)
    backdated_decision(orun, "an old go")
    code, out, err = council(ob, "seat", "verify-2", "running", "agent=o2")
    check("seat: a decision from before the first verifier started is not the user's go for a second", code == 2, out + err)
    council(ob, "state", "decision=check the fix round once more")
    code, out, err = council(ob, "seat", "verify-2", "running", "agent=o2")
    check("seat: the user's words recorded after the last verifier start the second one", code == 0, out + err)
    council(ob, "seat", "verify-2", "done", "tokens=20000")
    code, out, err = council(ob, "seat", "verify-3", "running", "agent=o6")
    check("seat: one go starts one more verifier — the go recorded in the same minute as the second's start is not "
          "also the go for a third", code == 2 and "cannot start verify-3" in err and "verify-1, verify-2" in err, out + err)
    council(ob, "state", "decision=and one more after that")
    code, out, err = council(ob, "seat", "verify-3", "running", "agent=o6")
    check("seat: a second go recorded starts the third verifier", code == 0, out + err)
    write(cfg, "# Council config\n- checking: Per  Task\n")
    st = os.path.join(orun, "session-state.md")
    write(st, re.sub(r"\n- [0-9-]+ [0-9:]+: [^\n]*", "", read(st)))
    council(ob, "seat", "verify-2", "done", "tokens=20000")
    code, out, err = council(ob, "seat", "verify-1", "running", "agent=o4")
    check("seat: under checking: per task (any capitals or spacing) more verifiers start", code == 0, out + err)
    write(cfg, "# Council config\n- checking: whenever\n")
    council(ob, "seat", "verify-1", "done", "tokens=20000")
    code, out, err = council(ob, "seat", "verify-2", "running", "agent=o5")
    check("seat: an unknown checking word reads as one per batch", code == 2 and "one per batch" in err, out + err)


@part("lifecycle")
def runs_third_check_needs_diagnosis(tmp):
    # After a second failed verification the build loop allows one clean-context diagnosis and one more
    # attempt, else a stop and a report. A real build gave a task a new lock and a third check instead.
    tc = new_repo(tmp, "third-check")
    write(os.path.join(tc, ".council", "council.config.md"), "# Council config\n- agent cap: 20\n- checking: per task\n")
    _, out, _ = council(tc, "run", "open", "council-implement", env=session("sT"))
    trun = out.strip().splitlines()[-1]
    tname = os.path.basename(trun)
    write_plan(trun, selected=("verify-6", "verify-6b", "verify-6c", "verify-6d", "diagnose-6", "verify-7", "verify-7b",
                               "verify-7c", "diagnose-7", "verify-9c", "verify-8", "verify-5", "verify-2", "verify-2b",
                               "verify-2c", "diagnose-3"))
    tplan = os.path.join(trun, "run-plan.tsv")
    write(tplan, read(tplan).replace("budget\trun\tagent-cap\t10", "budget\trun\tagent-cap\t20"))
    for slug in ("verify-6", "verify-6b", "verify-6c", "verify-7", "verify-7b", "verify-8", "verify-5", "verify-2", "verify-2b"):
        write(os.path.join(trun, slug + ".md"), VERDICT_FILE)
    write(os.path.join(trun, "seats", "diagnose-7.md"), "# Diagnosis\n## Index\n1 · likely · a lock · a.py:1 · x\n")
    for slug, n in (("verify-6", 1), ("verify-6b", 2)):
        council(tc, "seat", slug, "running", f"agent=v6{n}")
        council(tc, "seat", slug, "done", "tokens=20000")
    backdated_decision(trun, "an old go")
    code, out, err = council(tc, "seat", "verify-6c", "running", "agent=v63")
    check("seat: a third check of one task after its second verdict is refused — the diagnosis, or a stop and a report, "
          "comes first; a decision from before that verdict doesn't count",
          code == 2 and "third check of task 6" in err and "council seat diagnose-6 running" in err
          and "stop and report" in err and 'council state decision="' in err
          and "\nverify-6c\t" not in read(os.path.join(trun, "seats.tsv")), out + err)
    code, out, err = council(tc, "cap", "check", "--session", "sT", "Agent", "type=small-council:council-verifier",
                             "seat=verify-6c", "run=" + tname)
    check("cap check: the agent gate refuses that third check before it starts, for the same reason",
          code == 2 and out.startswith("Small Council: cannot start verify-6c") and "third check of task 6" in out, out + err)
    council(tc, "seat", "diagnose-6", "running", "agent=d61")
    code, out, err = council(tc, "seat", "verify-6c", "running", "agent=v63")
    check("seat: with a diagnose-6 seat on record after the second verdict, the third check starts", code == 0, out + err)
    council(tc, "seat", "verify-6c", "done", "tokens=20000")
    code, out, err = council(tc, "seat", "verify-6d", "running", "agent=v64")
    check("seat: a fourth check after the diagnosis and one more attempt is refused — stop and report",
          code == 2 and "stop and report to the user" in err and "task 6 has 3 verdicts" in err, out + err)
    council(tc, "state", "decision=check it once more, then stop")
    code, out, err = council(tc, "seat", "verify-6d", "running", "agent=v64")
    check("seat: the user's words recorded after the last verdict start one more check", code == 0, out + err)
    council(tc, "seat", "verify-7", "running", "agent=v71")
    council(tc, "seat", "verify-7", "done", "tokens=20000")
    council(tc, "seat", "diagnose-7", "running", "agent=d71")             # used on a gate failure, before the second verdict
    council(tc, "seat", "diagnose-7", "done", "tokens=20000")
    council(tc, "seat", "verify-7b", "running", "agent=v72")
    council(tc, "seat", "verify-7b", "done", "tokens=20000")
    st = os.path.join(trun, "session-state.md")
    write(st, re.sub(r"\n- [0-9-]+ [0-9:]+: [^\n]*", "", read(st)))           # no decision on record at all
    code, out, err = council(tc, "seat", "verify-7c", "running", "agent=v73")
    check("seat: a diagnosis the task used before its second verdict (on a gate failure) doesn't open a third check",
          code == 2 and "third check of task 7" in err, out + err)
    for n in ("", "b"):                       # one verifier for tasks 2-4 (step 7 batches small tasks), failed twice on task 3
        council(tc, "seat", "verify-2" + n, "running", f"agent=v2{n}x")
        council(tc, "seat", "verify-2" + n, "done", "tokens=20000")
    council(tc, "seat", "diagnose-3", "running", "agent=d31")           # task 3's diagnosis, named by its task
    code, out, err = council(tc, "cap", "check", "--session", "sT", "Agent", "type=small-council:council-verifier",
                             "seat=verify-2c", "run=" + tname)
    code2, out2, err2 = council(tc, "seat", "verify-2c", "running", "agent=v23")
    check("cap check and seat: a batched verifier's third check (verify-2c) starts once a diagnosis of the task that "
          "failed (diagnose-3) is on record after the second verdict", code == 0 and not out and code2 == 0,
          out + err + out2 + err2)
    code, out, err = council(tc, "seat", "verify-9c", "running", "agent=v93")
    check("seat: verify-9c with no verify-9b on record is a first check (a task named 9c), never refused as a third",
          code == 0, out + err)
    for n in (1, 2):                                       # the same seat started again for each re-check
        council(tc, "seat", "verify-8", "running", f"agent=v8{n}")
        council(tc, "seat", "verify-8", "done", "tokens=20000")
    code, out, err = council(tc, "seat", "verify-8", "running", "agent=v83")
    check("seat: a re-check started on the same seat counts too — its third start after two verdicts is refused",
          code == 2 and "third check of task 8" in err, out + err)
    code, out, err = council(tc, "cap", "check", "--session", "sT", "Agent", "type=small-council:council-verifier",
                             "seat=verify-8c", "run=" + tname)
    check("cap check: a dispatch writing verify-8c.md is seat verify-8's re-check — planned, and refused as its third check",
          code == 2 and "third check of task 8" in out, out + err)
    council(tc, "seat", "verify-5", "running", "agent=v51")
    council(tc, "seat", "verify-5", "failed", "note=interrupted")    # died with its session: no verdict
    for n in (2, 3):
        council(tc, "seat", "verify-5", "running", f"agent=v5{n}")
        council(tc, "seat", "verify-5", "done", "tokens=20000")
        council(tc, "seat", "verify-5", "done", "tokens=21000")      # a repeated report is the same verdict
    code, out, err = council(tc, "seat", "verify-5", "running", "agent=v54")
    check("seat: only verdicts count — an interrupted agent and a repeated report don't, so the check after two "
          "verdicts is the one refused, not before", code == 2 and "third check of task 5" in err, out + err)
    _, out, _ = council(tc, "run", "open", "council-review", "--alongside", env=session("sT"))
    rrun = out.strip().splitlines()[-1]
    write_plan(rrun, selected=("verify-1",))
    write(os.path.join(rrun, "verify-1.md"), VERDICT_FILE)
    for n in (1, 2):
        council(tc, "seat", "verify-1", "running", f"agent=r{n}", "--run", rrun)
        council(tc, "seat", "verify-1", "done", "tokens=20000", "--run", rrun)
    code, out, err = council(tc, "seat", "verify-1", "running", "agent=r3", "--run", rrun)
    check("seat: the rule is the build loop's — a review's verifier seat started a third time is not refused", code == 0, out + err)


@part("lifecycle")
def runs_dispatch_record(tmp):
    # The agent gate's dispatch record (council cap check type= seat= run=): a real run sent a verifier 9 s
    # before its plan row existed, and an 11th agent after the run had closed.
    worker, verifier = "type=small-council:council-worker", "type=small-council:council-verifier"
    bare = new_repo(tmp, "dispatch-no-council")
    code, out, err = council(bare, "cap", "check", "--session", "sD", "Agent", worker, "seat=hunt")
    check("cap check: no council home — a council-worker starts, nothing said", code == 0 and not out, out + err)
    dr = new_repo(tmp, "dispatch")
    write(os.path.join(dr, ".council", "council.config.md"), "# Council config\n")
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=hunt")
    check("cap check: a council-worker with no council run open on this tree or for this session is refused",
          code == 2 and out.startswith("Small Council: no council run is open") and "council run open" in out, out + err)
    code, out, err = council(dr, "cap", "check", "Agent", worker, "seat=hunt")
    check("cap check: ... but not when there is no session id to tell this session's runs on other trees", code == 0 and not out,
          out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-1")
    check("cap check: a council-verifier naming no run folder (test-architect's own check) starts with no run open",
          code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", "type=general-purpose", "seat=hunt")
    check("cap check: an ordinary agent is never held to the record", code == 0 and not out, out + err)
    _, out, _ = council(dr, "run", "open", "council-review", env=session("sD"))
    drun = out.strip().splitlines()[-1]
    dname = os.path.basename(drun)
    write_plan(drun, selected=("hunt",))
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=beck")
    starts = read(os.path.join(drun, "agent-starts.tsv"))
    check("cap check: a council-worker for a seat the plan doesn't select is refused, naming the plan rows to add — "
          "and counts no agent start", code == 2 and "seat beck has no selected row in the run plan of " + dname in out
          and "council run plan check --run " + dname in out and "\tAgent\t" not in starts, out + err + starts)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=hunt", "run=" + dname)
    check("cap check: a council-worker for a selected seat of the open run starts, and is counted",
          code == 0 and not out and read(os.path.join(drun, "agent-starts.tsv")).count("\tAgent\t") == 1, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-9", "run=" + dname)
    check("cap check: a council-verifier naming the run, for a seat its plan doesn't select, is refused",
          code == 2 and "seat verify-9 has no selected row" in out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-planb", "run=" + dname)
    check("cap check: a re-check's file (verify-planb.md) belongs to its planned seat (verify-plan) — the verifier starts",
          code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=no such seat")
    check("cap check: a seat it couldn't read cleanly is no reason to refuse", code == 0 and not out, out + err)
    council(dr, "run", "close", "--status", "paused")
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-plan", "run=" + dname)
    check("cap check: an agent for a paused run is refused, naming the resume", code == 2 and "which is paused" in out
          and "council run resume --run " + dname in out, out + err)
    council(dr, "run", "close", "--run", dname, "--status", "abandoned")      # complete would need Deliver first
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-plan", "run=" + dname)
    check("cap check: an agent for a closed run is refused — its agents are done", code == 2 and "which is closed (abandoned)" in out,
          out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=hunt", "run=" + dname)
    check("cap check: ... a council-worker too, even for a seat its plan selected", code == 2 and "which is closed" in out, out + err)
    # A re-review or a post-game cites an earlier run's files, and the hook may read that run's folder: a
    # closed or paused run named is refused only while no run is open here, else the open runs judge it.
    _, out, _ = council(dr, "run", "open", "council-implement", env=session("sD"))
    pname = os.path.basename(out.strip().splitlines()[-1])
    council(dr, "run", "close", "--status", "paused", "--run", pname)
    _, out, _ = council(dr, "run", "open", "council-review", env=session("sD"))
    nrun = out.strip().splitlines()[-1]
    nname = os.path.basename(nrun)
    write_plan(nrun, selected=("hunt", "verify-1"))
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=hunt", "run=" + dname)
    check("cap check: a council-worker naming a closed run, while a run is open here, is judged by the open run — "
          "a re-review citing the earlier run's file starts", code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", verifier, "seat=verify-1", "run=" + pname)
    check("cap check: ... a council-verifier naming a paused run too (a post-game citing the build's verdict)",
          code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=beck", "run=" + dname)
    check("cap check: ... and a seat the open run's plan doesn't select is still refused, naming the open run",
          code == 2 and "seat beck has no selected row in the run plan of " + nname in out and dname not in out, out + err)
    # The Seat: line may carry a display name: the file the agent writes (file=) names the seat then.
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=Hunt", "file=hunt", "run=" + nname)
    check("cap check: a Seat: line that names no selected seat (Hunt) defers to the file it writes (seats/hunt.md)",
          code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=Perf", "run=" + nname)
    check("cap check: a display name alone is never named as a seat to plan — council seat judges after the start",
          code == 0 and not out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=Perf", "file=perf", "run=" + nname)
    check("cap check: a Seat: line and file that agree on an unplanned seat are refused, by the file's slug",
          code == 2 and "seat perf has no selected row" in out and "Perf" not in out, out + err)
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=perf", "file=beck", "run=" + nname)
    check("cap check: a Seat: line and file that disagree, neither planned, are let through for council seat to judge",
          code == 0 and not out, out + err)
    council(dr, "run", "close", "--status", "abandoned", "--run", nname)
    old = os.path.join(dr, ".council", "runs", "2026-09-01-100000-review")           # opened before run plans
    write(os.path.join(old, "session-state.md"), "status: in-progress\nmode: council-review\nphase: work\n")
    code, out, err = council(dr, "cap", "check", "--session", "sD", "Agent", worker, "seat=anything")
    check("cap check: a run opened before run plans has no plan to hold a seat to — the worker starts", code == 0 and not out,
          out + err)


@part("lifecycle")
def runs_build_seat(tmp):
    # T5 (D42): a builder agent per task, on build seat task-<n>. One builder at a time edits project code, its done
    # needs report-<n>.md unless it stopped with NEEDS:, and its start names the files changed outside a round.
    builder = "type=small-council:council-builder"
    bs = new_repo(tmp, "build-seat")
    write(os.path.join(bs, "a.txt"), "a\n")
    write(os.path.join(bs, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    git(bs, "add", "-A")
    git(bs, "commit", "-q", "-m", "init")
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-1", "file=report-1")
    check("cap check: a council-builder with no council run open is refused like a worker — it always works for a run",
          code == 2 and "so a council-builder has no run to work for" in out and "council run open" in out, out + err)
    _, out, _ = council(bs, "run", "open", "council-implement", env=session("sB"))
    brun = out.strip().splitlines()[-1]
    bname = os.path.basename(brun)
    opened = re.search(r"^start-head: (\S+)$", read(os.path.join(brun, "session-state.md")), re.MULTILINE)
    write_plan(brun, selected=("task-1", "task-2"))
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-1", "file=report-1",
                             "run=" + bname)
    check("cap check: a council-builder for a selected build seat whose seat isn't queued is refused — it would be "
          "held to an empty record — naming the next step",
          code == 2 and out.startswith("Small Council: cannot start a builder for task-1 — its seat isn't queued")
          and "Queue it first: council seat task-1 queued, then dispatch again" in out, out + err)
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "file=report-9",
                             "run=" + bname)
    check("cap check: a builder's file word report-9 reads as seat task-9 — unplanned, so refused by that slug",
          code == 2 and "seat task-9 has no selected row in the run plan of " + bname in out
          and "this council-builder would work off the record" in out, out + err)
    code, out, err = council(bs, "seat", "task-1", "queued")
    check("seat: a build seat starts with no line about files when nothing changed since the commit the run opened on",
          code == 0 and "outside any round" not in err, out + err)
    code, out, err = council(bs, "seat", "task-2", "queued")
    check("seat: a queued build seat is taken — task-2 is refused while task-1 is queued, before its builder is "
          "recorded running", code == 2 and "cannot start task-2 — task-1 is queued, and one builder at a time edits "
          "project code (D42)" in err and "\ntask-2\t" not in read(os.path.join(brun, "seats.tsv")), out + err)
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-2", "file=report-2",
                             "run=" + bname)
    check("cap check: two dispatches sent together — the second builder is refused while the first is only queued",
          code == 2 and out.startswith("Small Council: cannot start task-2 — task-1 is queued"), out + err)
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-1", "file=report-1",
                             "run=" + bname)
    check("cap check: once its seat is queued, the council-builder for it starts, and takes the seat: running, no "
          "agent id yet", code == 0 and not out and row(read(os.path.join(brun, "seats.tsv")), "task-1")
          .startswith("task-1\trunning\t\t"), out + err)
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-1", "file=report-1",
                             "run=" + bname)
    check("cap check: a second builder for task-1 before its agent is recorded is refused, naming both next steps",
          code == 2 and out.startswith("Small Council: cannot start a builder for task-1 — a builder went out for it "
                                       "already (its seat is running since ")
          and "no agent on record yet" in out and "council seat task-1 done tokens=<n> tools=<n>" in out
          and 'council seat task-1 failed note="dispatch failed", then council seat task-1 queued, and dispatch again'
          in out, out + err)
    council(bs, "seat", "task-1", "running", "agent=b1")
    code, out, err = council(bs, "seat", "task-2", "queued")
    check("seat: one builder at a time — task-2 is refused while task-1 runs, naming it and both next steps",
          code == 2 and "cannot start task-2 — task-1 is running, and one builder at a time edits project code (D42)"
          in err and "council seat task-1 done tokens=<n> tools=<n>" in err
          and 'council seat task-1 failed note="…"' in err and "\ntask-2\t" not in read(os.path.join(brun, "seats.tsv")),
          out + err)
    code, out, err = council(bs, "cap", "check", "--session", "sB", "Agent", builder, "seat=task-2", "file=report-2",
                             "run=" + bname)
    check("cap check: the agent gate refuses that second builder before it starts, for the same reason",
          code == 2 and out.startswith("Small Council: cannot start task-2 — task-1 is running"), out + err)
    code, out, err = council(bs, "seat", "task-1", "running", "agent=b1")
    check("seat: the same build seat recorded running again while it runs is no second builder", code == 0, out + err)
    code, out, err = council(bs, "seat", "task-1", "done", "tokens=20000")
    check("seat: a build seat's done with no report-<n>.md is refused as a verifier's missing file is",
          code == 2 and "seat task-1 has no file yet (%s/report-1.md), so it isn't done" % slash(brun) in err, out + err)
    code, out, err = council(bs, "seat", "task-1", "done", "tokens=20000", "note=NEEDS: which table holds the key?")
    check("seat: ... except a NEEDS: return, which writes no round", code == 0, out + err)
    write(os.path.join(bs, "a.txt"), "b\n")
    write(os.path.join(bs, "new.txt"), "n\n")
    code, out, err = council(bs, "seat", "task-1", "running", "agent=b2")
    check("seat: a build seat's start names, file by file, what changed since the commit the run opened on — a notice, "
          "exit 0", code == 0 and "council: 2 file(s) changed since the commit the run opened on (%s), outside any round "
          "— an edit made outside a round, or a file a gate left. council patch save puts them in task 1's round:\n"
          "council:   a.txt\ncouncil:   new.txt\n" % (opened.group(1)[:12] if opened else "?") in err, out + err)
    write(os.path.join(brun, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "a.txt"))
    council(bs, "patch", "save", "1")
    code, out, err = council(bs, "seat", "task-1", "done", "tokens=20000")
    check("seat: with report-1.md written, the build seat's done is recorded", code == 0, out + err)
    code, out, err = council(bs, "seat", "task-2", "queued")
    check("seat: a start with the files as the last saved round left them says nothing about files",
          code == 0 and "outside any round" not in err, out + err)
    council(bs, "seat", "task-2", "skipped")
    write(os.path.join(bs, "gate.log"), "left by a gate\n")
    code, out, err = council(bs, "seat", "task-2", "running", "agent=b3")
    check("seat: after a saved round, a start names what changed since that round",
          code == 0 and "council: 1 file(s) changed since the last saved round (task 1 round 1), outside any round" in err
          and "council:   gate.log\n" in err and "a.txt" not in err, out + err)
    _, out, _ = council(bs, "run", "open", "council-review", "--alongside", env=session("sB"))
    rrun = out.strip().splitlines()[-1]
    write_plan(rrun, selected=("task-1", "task-3"))
    council(bs, "seat", "task-1", "running", "agent=r1", "--run", rrun)
    code, out, err = council(bs, "seat", "task-3", "running", "agent=r3", "--run", rrun)
    code2, out2, err2 = council(bs, "seat", "task-3", "done", "tokens=20000", "--run", rrun)
    check("seat: outside a build, task-3 is an ordinary seat — it starts beside a running task-1, needs no report and "
          "names no files", code == 0 and code2 == 0 and "outside any round" not in err, out + err + out2 + err2)


@part("lifecycle")
def runs_merge_after_a_round(tmp):
    # A merge of main into the branch after the last round is no builder's edit: the next build seat's start doesn't
    # name what it brought in as outside a round, and the next round's diff leaves it out (merged.py).
    mr = new_repo(tmp, "merge-round")
    write(os.path.join(mr, "a.txt"), "a\n")
    write(os.path.join(mr, "z.txt"), "z\n")
    write(os.path.join(mr, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    git(mr, "add", "-A")
    git(mr, "commit", "-q", "-m", "init")
    git(mr, "checkout", "-q", "-b", "side")
    write(os.path.join(mr, "z.txt"), "z, from main\n")
    git(mr, "commit", "-q", "-am", "on main")
    git(mr, "checkout", "-q", "-")
    _, out, _ = council(mr, "run", "open", "council-implement", env=session("sM"))
    mrun = out.strip().splitlines()[-1]
    write_plan(mrun, selected=("task-1", "task-2"))
    council(mr, "seat", "task-1", "running", "agent=b1")
    write(os.path.join(mr, "a.txt"), "a, built\n")
    write(os.path.join(mrun, "report-1.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "a.txt"))
    council(mr, "patch", "save", "1")
    council(mr, "seat", "task-1", "done", "tokens=20000")
    subprocess.run([GIT, "-c", "core.autocrlf=false", "merge", "-q", "--no-ff", "-m", "merge main", "side"], cwd=mr,
                   check=True, capture_output=True, env=dict(GIT_ENV, GIT_COMMITTER_DATE="2099-01-01T00:00:00 +0000"))
    write(os.path.join(mr, "gate.log"), "left by a gate\n")
    code, out, err = council(mr, "seat", "task-2", "queued")
    check("seat: after a round, a merge of main brings z.txt in — the next start names gate.log as outside a round, "
          "never z.txt", code == 0 and "council: 1 file(s) changed since the last saved round" in err
          and "council:   gate.log\n" in err and "z.txt" not in err, out + err)
    os.remove(os.path.join(mr, "gate.log"))
    council(mr, "seat", "task-2", "running", "agent=b2")
    write(os.path.join(mr, "c.txt"), "c\n")
    write(os.path.join(mrun, "report-2.md"), PATCH_HEAD.format(cause="none", removed="none", extra="")
          .replace("src/pay.py", "c.txt"))
    code, out, err = council(mr, "patch", "save", "2")
    saved = read(os.path.join(mrun, "patches", "T2-1.patch")) if os.path.exists(os.path.join(mrun, "patches",
                                                                                            "T2-1.patch")) else ""
    check("patch save: the next round holds the builder's c.txt and leaves out what the merge brought in, saying so",
          code == 0 and "c.txt" in saved and "z.txt" not in saved
          and "patch: 1 file(s) a merge brought in after the last round are left out of this round: z.txt" in out,
          out + err + saved)


@part("lifecycle")
def runs_needs_note_ends(tmp):
    # A NEEDS: note on a seat ends when the seat has run again and is recorded done with no note: before, the note
    # outlived its rerun, so seats.tsv, council tree and the pack showed a stop the builder had since got past.
    nn = new_repo(tmp, "needs-note")
    write(os.path.join(nn, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    _, out, _ = council(nn, "run", "open", "council-implement", env=session("sQ"))
    nrun = out.strip().splitlines()[-1]
    write_plan(nrun, selected=("task-1", "task-2", "task-3", "task-4", "task-5"))
    note = lambda slug: (row(read(os.path.join(nrun, "seats.tsv")), slug).split("\t") + [""] * 6)[5]  # noqa: E731
    ask = "NEEDS: which table holds the key?"
    council(nn, "seat", "task-1", "running", "agent=e1")
    council(nn, "seat", "task-1", "done", "tokens=20000", "note=" + ask)
    code, out, err = council(nn, "seat", "task-1", "done", "agent=e1", "tokens=21000")
    check("seat: a late usage report on a NEEDS: stop (done, then done with no note) is taken with no report file, "
          "and keeps the note", code == 0 and note("task-1") == ask, out + err)
    council(nn, "seat", "task-1", "queued")
    queued = note("task-1")
    council(nn, "seat", "task-1", "running", "agent=e2")
    check("seat: the note stays through the restart itself (done, then queued, then running), so the builder sent "
          "again still sees its stop", queued == ask and note("task-1") == ask, queued + " / " + note("task-1"))
    write(os.path.join(nrun, "report-1.md"), "Cause: none\n")
    code, out, err = council(nn, "seat", "task-1", "done", "agent=e2", "tokens=20000")
    check("seat: the seat that ran again, recorded done with no note, drops its NEEDS: note — read back from seats.tsv",
          code == 0 and note("task-1") == "" and row(read(os.path.join(nrun, "seats.tsv")), "task-1")
          .startswith("task-1\tdone\te2\t"), out + err + read(os.path.join(nrun, "seats.tsv")))
    council(nn, "seat", "task-2", "running", "agent=e3")
    council(nn, "seat", "task-2", "done", "tokens=20000", "note=NEEDS: first?")
    council(nn, "seat", "task-2", "running", "agent=e4")
    council(nn, "seat", "task-2", "done", "tokens=20000", "note=NEEDS: second?")
    check("seat: a new note= replaces a NEEDS: note, as before", note("task-2") == "NEEDS: second?", note("task-2"))
    write(os.path.join(nrun, "report-3.md"), "Cause: none\n")
    council(nn, "seat", "task-3", "running", "agent=e5", "note=slow start")
    council(nn, "seat", "task-3", "done", "tokens=20000")
    check("seat: a note that doesn't start NEEDS: is kept through done, as before", note("task-3") == "slow start",
          note("task-3"))
    council(nn, "seat", "task-4", "running", "agent=e6")
    council(nn, "seat", "task-4", "done", "tokens=20000", "note=NEEDS: which cache?")
    council(nn, "seat", "task-4", "running", "agent=e7")
    council(nn, "seat", "task-4", "blocked", "tokens=20000")
    check("seat: a seat that ran again and ends blocked keeps its NEEDS: note, as before",
          note("task-4") == "NEEDS: which cache?", note("task-4"))
    write(os.path.join(nrun, "report-5.md"), "Cause: none\n")
    council(nn, "seat", "task-5", "running", "agent=e8")
    council(nn, "seat", "task-5", "done", "tokens=20000", "note=**NEEDS:** which queue?")
    council(nn, "seat", "task-5", "running", "agent=e9")
    code, out, err = council(nn, "seat", "task-5", "done", "agent=e9", "tokens=20000")
    check("seat: a NEEDS: note written with markdown marks (**NEEDS:**) ends on the rerun's done too — the one NEEDS: "
          "reader, as the tree and the pack read it", code == 0 and note("task-5") == "", out + err + note("task-5"))


FIX_STOP = "NEEDS: fix src/pay/webhook.py:2 · does: returns 1 · should: read the event · seen: pytest, 1 failed"


@part("lifecycle")
def runs_task_decisions_unlock_their_task(tmp):
    """#61: a decision the user gave for one task (council state decision="…" task=<n>) unlocks that task's gates and
    no other's: it releases that task's NEEDS: fix stop and starts that task's third check; one for another task
    does neither."""
    repo = new_repo(tmp, "task-unlock")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n- agent cap: 20\n"
          "- checking: per task\n")
    write(os.path.join(repo, ".council", "plans", "stop.md"), "# Council Plan: stop\n## Task Sequence\n"
          + pack_task(1, "Read the event", [("Depends on", "—")]) + pack_task(2, "Charge once", [("Depends on", "—")])
          + pack_task(3, "Keep the receipt", [("Depends on", "—")]) + "## Summary\nx\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "plan")
    _, out, _ = council(repo, "run", "open", "council-implement", env=session("sU"))
    run = out.strip().splitlines()[-1]
    write_plan(run, selected=("task-2", "verify-1", "verify-1b", "verify-1c"))
    council(repo, "state", "phase=prepare")
    building(repo, "state", "phase=build", "input=.council/plans/stop.md")
    council(repo, "seat", "task-2", "running", "agent=b1")
    council(repo, "seat", "task-2", "done", "tokens=20000", "note=" + FIX_STOP)
    council(repo, "state", "decision=the receipt can wait", "task=3")
    code, out, err = council(repo, "seat", "task-2", "queued")
    check("seat: a decision the user gave for task 3 does not release task 2's NEEDS: fix stop",
          code == 2 and "cannot start task-2 — task 2 stopped with NEEDS: fix" in err, out + err)
    council(repo, "state", "decision=fix the webhook reader first", "task=2")
    code, out, err = council(repo, "seat", "task-2", "queued")
    check("seat: a decision the user gave for task 2 releases task 2's stop", code == 0, out + err)
    council(repo, "seat", "task-2", "skipped")
    for slug, agent in (("verify-1", "v1"), ("verify-1b", "v2")):
        write(os.path.join(run, slug + ".md"), VERDICT_FILE)
        council(repo, "seat", slug, "running", "agent=" + agent)
        council(repo, "seat", slug, "done", "tokens=20000")
    council(repo, "state", "decision=check the receipt again", "task=3")
    code, out, err = council(repo, "seat", "verify-1c", "running", "agent=v3")
    check("seat: decisions for tasks 2 and 3 do not start task 1's third check",
          code == 2 and "third check of task 1" in err, out + err)
    council(repo, "state", "decision=check task 1 once more, then stop", "task=1")
    code, out, err = council(repo, "seat", "verify-1c", "running", "agent=v3")
    check("seat: a decision for task 1 starts its third check", code == 0, out + err)


@part("lifecycle")
def runs_builders_together(tmp):
    """Two builders sent for one queued build seat at the same instant: one goes out and takes the seat, the other is
    refused, and only the one that went out is counted in agent-starts.tsv (the refused one was counted too, so the
    agent count ran one high)."""
    builder = "type=small-council:council-builder"
    bt = new_repo(tmp, "builders-together")
    write(os.path.join(bt, "a.txt"), "a\n")
    write(os.path.join(bt, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    git(bt, "add", "-A")
    git(bt, "commit", "-q", "-m", "init")
    _, out, _ = council(bt, "run", "open", "council-implement", env=session("sW"))
    brun = out.strip().splitlines()[-1]
    write_plan(brun, selected=("task-1",))
    call = ("cap", "check", "--session", "sW", "Agent", builder, "seat=task-1", "file=report-1",
            "run=" + os.path.basename(brun))
    bad, went = [], 0
    for rnd in range(3):
        council(bt, "seat", "task-1", "queued")
        workers = council_together(bt, call, call)
        went += sum(1 for code, _ in workers if code == 0)
        starts = read(os.path.join(brun, "agent-starts.tsv")).count("\tAgent\t")
        if sorted(code for code, _ in workers) != [0, 2] or starts != went:
            bad.append("round %d: %d start(s) counted for %d builder(s) let out; %s"
                       % (rnd, starts, went, workers_detail(workers)))
        council(bt, "seat", "task-1", "failed", "note=dispatch failed")
    check("cap check: two builders for one seat at once — one goes out, the other is refused, and only the one that "
          "went out is counted", not bad, "\n".join(bad), full=True)


@part("lifecycle")
def runs_build_seat_fix_stop(tmp):
    # T5 (D42): a NEEDS: fix stop holds its task and every task that depends on it until the user's decision is on
    # record — the helper refuses the start, where the skill only asked it in prose. One reader of a stop
    # (build_seat.stop_of) answers stands, released or resolved for council seat, the agent gate and council tree.
    builder = "type=small-council:council-builder"

    def fix_stop_run(repo, sid):
        """An implement run on a three-task plan (2 depends on 1, 3 on nothing), its input= recorded."""
        _, out, _ = council(repo, "run", "open", "council-implement", env=session(sid))
        run = out.strip().splitlines()[-1]
        write_plan(run, selected=("task-1", "task-2", "task-3"))
        council(repo, "state", "phase=prepare")
        building(repo, "state", "phase=build", "input=.council/plans/stop.md")
        return run

    fs = new_repo(tmp, "fix-stop")
    write(os.path.join(fs, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    write(os.path.join(fs, ".council", "plans", "stop.md"), "# Council Plan: stop\n## Task Sequence\n"
          + pack_task(1, "Read the event", [("Depends on", "—")]) + pack_task(2, "Charge once", [("Depends on", "1")])
          + pack_task(3, "Keep the receipt", [("Depends on", "—")]) + "## Summary\nx\n")
    git(fs, "add", "-A")
    git(fs, "commit", "-q", "-m", "plan")
    frun = fix_stop_run(fs, "sX")
    council(fs, "seat", "task-1", "running", "agent=f1")
    council(fs, "seat", "task-1", "done", "tokens=20000", "note=" + FIX_STOP)
    refused = [council(fs, "seat", *words) for words in (("task-1", "queued"), ("task-1", "running", "agent=f2"),
                                                         ("task-2", "queued"))]
    next_step = ("Tell the user what is wrong and what is stopped, record their decision in their words with council "
                 "state decision=\"…\", and build the fix as its own task above the stopped one")
    check("seat: a standing NEEDS: fix stop refuses its own task, queued or running, and a task that depends on it — "
          "naming the task, the file:line and the next step",
          [code for code, _, _ in refused] == [2, 2, 2]
          and "cannot start task-1 — task 1 stopped with NEEDS: fix at src/pay/webhook.py:2 (seat task-1), and this is "
          "that task: the code under it is wrong. " + next_step in refused[0][2]
          and "cannot start task-2 — task 1 stopped with NEEDS: fix at src/pay/webhook.py:2 (seat task-1), and task 2 "
          "depends on it" in refused[2][2] and next_step in refused[2][2] and "does: returns 1" not in refused[2][2]
          and "\ntask-2\t" not in read(os.path.join(frun, "seats.tsv")), repr(refused))
    code, out, err = council(fs, "seat", "task-3", "queued")
    check("seat: a task that neither is nor depends on the stopped task starts", code == 0, out + err)
    council(fs, "seat", "task-3", "skipped")
    code, out, err = council(fs, "cap", "check", "--session", "sX", "Agent", builder, "seat=task-2", "file=report-2",
                             "run=" + os.path.basename(frun))
    check("cap check: the agent gate refuses a builder for that dependant before it starts, for the same reason",
          code == 2 and out.startswith("Small Council: cannot start task-2 — task 1 stopped with NEEDS: fix at "
                                       "src/pay/webhook.py:2"), out + err)
    council(fs, "state", "decision=fix the webhook reader first, as its own task")
    code, out, err = council(fs, "seat", "task-1", "done", "agent=f1", "tokens=21000")
    starts = []
    # One at a time: each is queued, then set aside. The stopped seat goes last: started again and set aside, its
    # stop's moment is that later one, which the decision covers only within the same minute of the clock.
    for slug in ("task-2", "task-3", "task-1"):
        starts.append(council(fs, "seat", slug, "queued"))
        council(fs, "seat", slug, "skipped")
    check("seat: once the user's decision is on record, the stop is released and all three start — a late usage "
          "report on the stop after the decision does not bring the refusal back",
          code == 0 and [c for c, _, _ in starts] == [0, 0, 0], out + err + repr(starts))
    council(fs, "run", "close", "--status", "abandoned")

    frun = fix_stop_run(fs, "sY")
    council(fs, "seat", "task-1", "running", "agent=g1")
    council(fs, "seat", "task-1", "done", "tokens=20000", "note=NEEDS: which cache owns the key?")
    code, out, err = council(fs, "seat", "task-2", "queued")
    check("seat: a plain NEEDS: <question> stop refuses nothing", code == 0, out + err)
    council(fs, "seat", "task-2", "skipped")
    council(fs, "seat", "task-1", "running", "agent=g2")
    council(fs, "seat", "task-1", "done", "tokens=20000", "note=" + FIX_STOP)
    council(fs, "state", "input=")
    code1, out1, err1 = council(fs, "seat", "task-1", "queued")
    code, out, err = council(fs, "seat", "task-2", "queued")
    check("seat: with no input= plan only the task itself is judged — its dependant starts, it is refused",
          code == 0 and code1 == 2 and "cannot start task-1 — task 1 stopped" in err1, out + err + out1 + err1)
    council(fs, "seat", "task-2", "skipped")
    council(fs, "gate", "after-1", "--proof", "change", "--", "true")
    code, out, err = council(fs, "seat", "task-1", "queued")
    check("seat: a stop whose after-<n> gate has passed is resolved — it refuses nothing, with no decision on record",
          code == 0, out + err)
    council(fs, "run", "close", "--status", "abandoned")

    # A fix round: task 1 was built and its after gate passed; a fresh builder on the same seat then stops with
    # NEEDS: fix. The old pass is older than the stop, so the stop stands until after-1 passes again.
    frun = fix_stop_run(fs, "sZ")
    write(os.path.join(frun, "report-1.md"), "Cause: none\n")
    council(fs, "seat", "task-1", "running", "agent=h1")
    council(fs, "seat", "task-1", "done", "tokens=20000")
    council(fs, "gate", "after-1", "--proof", "change", "--", "true")
    council(fs, "seat", "task-1", "running", "agent=h2")
    council(fs, "seat", "task-1", "done", "tokens=20000", "note=" + FIX_STOP)
    code1, _, err1 = council(fs, "seat", "task-1", "queued")
    code2, _, err2 = council(fs, "seat", "task-2", "queued")
    code, tree, err = council(fs, "tree")
    check("seat and tree: a stop recorded after the task's after gate already passed stands — the task and a "
          "dependant are refused, and council tree prints the live NEEDS:, not was stopped:",
          code1 == 2 and "cannot start task-1 — task 1 stopped" in err1 and code2 == 2
          and "and task 2 depends on it" in err2 and code == 0
          and "proof: after-1 pass · rounds: 0 · converge: none yet · " + FIX_STOP in tree and "was stopped" not in tree,
          err1 + err2 + tree + err)
    council(fs, "gate", "after-1", "--proof", "change", "--", "true")
    code1, _, err1 = council(fs, "seat", "task-1", "queued")
    code, tree, err = council(fs, "tree")
    check("seat and tree: once the after gate passes again, after the stop, the stop is resolved — the task starts and "
          "council tree prints was stopped:", code1 == 0 and code == 0 and "· was stopped: " + FIX_STOP in tree,
          err1 + tree + err)


@part("lifecycle")
def runs_fix_stop_not_lifted(tmp):
    """CODE-RUN-1, CODE-RUN-2: a NEEDS: fix stop is read from its seat's note whatever the row's state, in any case
    and with markdown marks (build_seat's one pattern) — so recording the stopped seat failed or skipped, giving it
    another note, or writing Fix with a capital, does not let the dependent task's builder out with no decision."""
    repo = new_repo(tmp, "fix-stop-held")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    write(os.path.join(repo, ".council", "plans", "stop.md"), "# Council Plan: stop\n## Task Sequence\n"
          + pack_task(1, "Read the event", [("Depends on", "—")]) + pack_task(2, "Charge once", [("Depends on", "1")])
          + "## Summary\nx\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "plan")

    def stopped(sid, note):
        """An implement run on the plan (2 depends on 1), task-1 stopped with the note."""
        _, out, _ = council(repo, "run", "open", "council-implement", env=session(sid))
        run = out.strip().splitlines()[-1]
        write_plan(run, selected=("task-1", "task-2"))
        council(repo, "state", "phase=prepare")
        building(repo, "state", "phase=build", "input=.council/plans/stop.md")
        council(repo, "seat", "task-1", "running", "agent=h1")
        council(repo, "seat", "task-1", "done", "tokens=20000", "note=" + note)
        return run

    for state in ("failed", "skipped"):
        stopped("sH" + state, FIX_STOP)
        lift = council(repo, "seat", "task-1", state)
        code, out, err = council(repo, "seat", "task-2", "queued")
        check("seat: a NEEDS: fix stop whose seat is then recorded %s still stands — task-2 is refused, naming it"
              % state, lift[0] == 0 and code == 2 and "cannot start task-2 — task 1 stopped with NEEDS: fix at "
              "src/pay/webhook.py:2 (seat task-1)" in err, repr(lift) + out + err)
        council(repo, "run", "close", "--status", "abandoned")
    stopped("sHnote", FIX_STOP)
    code, out, err = council(repo, "seat", "task-1", "failed", "note=gave up on it")
    code2, out2, err2 = council(repo, "seat", "task-2", "queued")
    check("seat: a new note= on a seat whose NEEDS: fix stop stands is refused, naming how to record it, and the stop "
          "holds", code == 2 and "a new note= would lift it" in err and "council seat task-1 <state>" in err
          and code2 == 2 and "task 1 stopped with NEEDS: fix" in err2, out + err + out2 + err2)
    council(repo, "run", "close", "--status", "abandoned")
    for label, note in (("Fix with a capital", "NEEDS: Fix src/pay/webhook.py:2 · does: x · should: y · seen: z"),
                        ("markdown marks", "**NEEDS:** **fix** src/pay/webhook.py:2 · does: x · should: y · seen: z")):
        stopped("sH" + label.split()[0], note)
        code, out, err = council(repo, "seat", "task-2", "queued")
        code3, tree, err3 = council(repo, "tree")
        check("seat: a NEEDS: fix stop written with %s stands as one — task-2 is refused, and council tree shows it"
              % label, code == 2 and "task 1 stopped with NEEDS: fix at src/pay/webhook.py:2" in err
              and note in line_of(tree, "T1 "), out + err + tree + err3)
        council(repo, "run", "close", "--status", "abandoned")


@part("lifecycle")
def runs_builder_held_to_a_seat(tmp):
    """HS-10, CODE-RUN-6: every council-builder dispatch is held to one queued build seat — one that names none, or a
    seat two open runs select, is refused, naming how to dispatch it — and a session driving two runs counts each
    agent start once: for the run the dispatch names, else for its newest run."""
    builder = "type=small-council:council-builder"
    repo = new_repo(tmp, "builder-held")
    write(os.path.join(repo, "a.txt"), "a\n")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n- checking: per task\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    _, out, _ = council(repo, "run", "open", "council-implement", env=session("sV"))
    first = out.strip().splitlines()[-1]
    write_plan(first, selected=("task-1",))
    council(repo, "seat", "task-1", "queued", "--run", first)
    state = lambda run: row(read(os.path.join(run, "seats.tsv")), "task-1").split("\t")[1:2]   # noqa: E731
    for label, words in (("names no seat and no report file", ()),
                         ("names only its run", ("run=" + os.path.basename(first),)),
                         ("names a display name for its seat", ("seat=Builder",))):
        code, out, err = council(repo, "cap", "check", "--session", "sV", "Agent", builder, *words)
        check("cap check: a council-builder that %s is refused — it would go out held to no build seat — naming "
              "how to dispatch one" % label, code == 2 and "this council-builder names no build seat" in out
              and "Seat: task-<n>" in out and "council seat task-<n> queued" in out and state(first) == ["queued"],
              out + err)
    _, out, _ = council(repo, "run", "open", "council-implement", "--alongside", env=session("sV"))
    second = out.strip().splitlines()[-1]
    write_plan(second, selected=("task-1",))
    code, out, err = council(repo, "cap", "check", "--session", "sV", "Agent", builder, "seat=task-1")
    check("cap check: a council-builder whose seat two open runs select, naming neither, is refused — which seat it "
          "takes is unknown", code == 2 and "names task-1 in more than one open run here" in out
          and state(first) == ["queued"], out + err)
    starts = lambda run: read(os.path.join(run, "agent-starts.tsv")).count("\tAgent\t")   # noqa: E731
    before = (starts(first), starts(second))
    code, out, err = council(repo, "cap", "check", "--session", "sV", "Agent")
    newest = (starts(first), starts(second))
    code2, out2, err2 = council(repo, "cap", "check", "--session", "sV", "Agent", "run=" + os.path.basename(first))
    named = (starts(first), starts(second))
    check("cap check: a session driving two runs counts each start once — for the newest run, or for the run the "
          "dispatch names", code == 0 and code2 == 0 and newest == (before[0], before[1] + 1)
          and named == (before[0] + 1, before[1] + 1), "before %s · newest %s · named %s · %s" % (
              before, newest, named, out + err + out2 + err2))
    code, out, err = council(repo, "cap", "check", "--session", "sV", "Agent", builder, "seat=task-1",
                             "file=report-1", "run=" + os.path.basename(first))
    check("cap check: ... and a builder for the run it names goes out, takes its seat, and is counted there",
          code == 0 and state(first) == ["running"] and starts(first) == named[0] + 1 and starts(second) == named[1],
          out + err)


@part("lifecycle")
def runs_status_card_owed_once(tmp):
    # The run's first status card is owed once per run, at its first dispatch: the helper marks it due, any
    # council status call for the run clears it, and the turn-end hook sends the Chair back once while it is due.
    sc = new_repo(tmp, "card-due")
    write(os.path.join(sc, ".council", "council.config.md"), "# Council config\n")
    _, out, _ = council(sc, "run", "open", "council-review", env=session("sK"))
    srun = out.strip().splitlines()[-1]
    sname = os.path.basename(srun)
    write_plan(srun, selected=("w1", "w2"))
    due = os.path.join(srun, "card-due")
    council(sc, "seat", "w1", "queued")
    check("card: a queued seat is no dispatch — nothing is due", not os.path.exists(due))
    _, _, err = council(sc, "seat", "w1", "running", "agent=k1")
    check("card: the run's first dispatch marks its card due, with the reminder, keeping the card's Status: words "
          "the seat printed", read(due).startswith("due\nRunning.")
          and "first dispatch of this run" in err and "\nStatus: " + read(due).split("\n")[1] in err, err)
    code, out, err = council(sc, "run", "turn-end", "--session", "sK")
    check("turn end: while the card is due, the Chair is sent back once to show it — a seat still working or not",
          code == 2 and out.startswith("Small Council: Run %s made its first dispatch" % sname)
          and "council status --widget --run " + sname in out and "now waits" not in out and read(due).startswith("reminded\nRunning."),
          out + err)
    code, out, err = council(sc, "run", "turn-end", "--session", "sK")
    check("turn end: ... and only once", code == 0 and not out, out + err)
    council(sc, "status", "--json")
    check("card: --json is data, not the card — the mark stays", os.path.exists(due))
    code, out, err = council(sc, "status")
    check("card: council status for the run clears the mark", code == 0 and not os.path.exists(due), out + err)
    _, out, _ = council(sc, "run", "open", "council-review", "--alongside", env=session("sK"))
    srun2 = out.strip().splitlines()[-1]
    sname2 = os.path.basename(srun2)
    write_plan(srun2, selected=("w1",))
    council(sc, "seat", "w1", "running", "agent=k2", "--run", sname2)
    code, out, err = council(sc, "status", "--widget", "--run", sname2)
    check("card: the widget clears it too, so the turn ends with nothing to send back",
          code == 0 and not os.path.exists(os.path.join(srun2, "card-due"))
          and council(sc, "run", "turn-end", "--session", "sK")[0] == 0, out[:200] + err)
    council(sc, "seat", "w1", "done", "agent=k1", "tokens=20000", "--run", sname)
    council(sc, "seat", "w1", "done", "agent=k2", "tokens=20000", "--run", sname2)
    council(sc, "run", "close", "--status", "abandoned", "--run", sname2)
    write(due, "due\n")                                              # as if the card were owed again
    code, out, err = council(sc, "run", "turn-end", "--session", "sK")
    check("turn end: a card due and a run waiting on the user are said in one message",
          code == 2 and "made its first dispatch" in out and "Run %s now waits on the user" % sname in out, out + err)
    write(due, "due\n")
    code, out, err = council(sc, "status", "--line", "--run", sname)
    check("card: --line clears it as well", code == 0 and not os.path.exists(due), out + err)


@part("runs")
def runs_usage(tmp):
    # Usage
    code, out, _ = council(repo, "help")
    check("help: prints the command list", code == 0 and "council run open" in out and "council doctor" in out, out)
    code, _, err = council(repo, "frobnicate")
    check("an unknown command is an error", code == 2 and "unknown command" in err, err)
    took = []
    for args in [("home", "x"), ("run", "open", "council-review", "x"), ("run", "close", "x"), ("run", "status", "x"),
                 ("seat", "a", "done", "x"), ("index", "x"), ("gate", "--all", "x"), ("gate", "ok", "--at", "verify"),
                 ("gates", "x"), ("changed", "x"), ("check", "no-such-file.md"), ("map", "status", "x"),
                 ("fingerprint", "x"), ("memory", "check", "x"), ("ask", "save", "a", "b"),
                 ("doctor", "x"), ("version", "x"), ("help", "x"), ("doctor", "--frobnicate"), ("run", "close", "--base", "main"),
                 ("run", "status", "--at=verify"), ("index", "--", "x"), ("doctor", "--all=yes"), ("run", "close", "--status="),
                 ("run", "resume", "x"), ("run", "resume", "--status", "paused"), ("status", "x"), ("status", "--all"),
                 ("correct", "a", "x"), ("cap", "x"), ("cap", "--session", "s1"), ("cap", "allow", "1", "2", "--user-said", "go"),
                 ("cap", "check", "x"), ("cap", "check", "--run", "x"), ("cap", "check", "--user-said", "go"),
                 ("sharing", "x"), ("sharing", "team", "x"), ("sharing", "just-me", "--run", "x")]:
        code, out, err = council(repo, *args)
        if code != 2 or not err.strip():
            took.append(" ".join(args) + f" (exit {code})")
    check("every command refuses a word or flag it doesn't take: exit 2, with a message", not took, "; ".join(took))

@part("models")
def models_per_role(tmp):
    """`- models:` (D37): each role's model from the config, a verifier never weaker than its builder, and
    `- seat models:` as it was."""
    repo = new_repo(tmp, "models")
    config = os.path.join(repo, ".council", "council.config.md")
    write(config, "# Council config\n\n## Run preferences\n- agent cap: 10\n")
    code, run, err = council(repo, "run", "open", "council-implement")
    run = run.strip()
    check("models: an implement run opens for the fixture", code == 0 and os.path.isdir(run), run + err)
    plan_path = os.path.join(run, "run-plan.tsv")
    write_plan(run, selected=("build",))
    plain = read(plan_path)

    def plan_with(**chosen):
        write(plan_path, plain + "".join("seat\t%s\tmodel\t%s\tthis test's model\n" % (seat.replace("_", "-"), name)
                                         for seat, name in chosen.items()))

    def models_line(line):
        write(config, "# Council config\n\n## Run preferences\n- agent cap: 10\n" + line)

    code, out, _ = council(repo, "run", "plan", "check")
    code_s, shown, _ = council(repo, "run", "plan", "show")
    check("models: with no models line and no model rows the plan checks and shows as before",
          code == 0 and "plan: valid" in out and code_s == 0 and "model" not in shown, out + shown)

    models_line("- models: builder=sonnet, review=haiku, verifier=fable\n")
    plan_with(build="sonnet", verify_plan="fable")
    code, out, _ = council(repo, "run", "plan", "check")
    code_s, shown, _ = council(repo, "run", "plan", "show")
    check("models: a split is read — the builder on sonnet and the verifier on fable pass with seat models off",
          code == 0 and "plan: valid" in out, out)
    check("models: plan show names each role's model and each seat's",
          code_s == 0 and "models: builder=sonnet · review=haiku · verifier=fable (council.config.md)" in shown
          and "build (worker) · context focused · 15 tool calls · model sonnet" in shown
          and "verify-plan (verifier) · context focused · 15 tool calls · model fable" in shown, shown)
    plan_with(build="opus", verify_plan="opus")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: a seat on a model its role isn't configured for is refused, naming the fix",
          code == 1 and "opus is not the builder model in council.config.md (- models: builder=sonnet) — set "
          "builder=opus there, or make seat/build/model sonnet" in out, out)
    plan_with(chair="opus")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: the Chair stays on the session's model",
          code == 1 and "the Chair stays on the session's model — make seat/chair/model inherit" in out, out)

    models_line("- models: builder=opus, verifier=sonnet\n")
    plan_with(build="opus", verify_plan="sonnet")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: a verifier weaker than its builder is refused, and the refusal names the fix",
          code == 1 and "verifier verify-plan on sonnet is weaker than builder build on opus — put the verifier on "
          "opus or stronger (seat/verify-plan/model, and verifier= in council.config.md's - models:)" in out, out)
    check("models: with a builder seat selected, a build's verifier is judged against that seat, not the Chair (D42)",
          code == 1 and "than the Chair" not in out, out)
    write(plan_path, "".join(line + "\n" for line in plain.splitlines() if "\tbuild\t" not in line)
          + "seat\tverify-plan\tmodel\tsonnet\tthis test's model\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: a Solo build selects no builder seat, so its verifier is judged against the Chair, which builds on "
          "the session's model",
          code == 1 and "verifier verify-plan on sonnet is weaker than the Chair, which builds, on inherit — put the "
          "verifier on inherit, as its builder is" in out, out)
    models_line("- models: verifier=opus\n")
    plan_with(verify_plan="opus")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: a named verifier under a builder on the session's model is refused",
          code == 1 and "verifier verify-plan on opus is weaker than builder build on inherit — put the verifier on "
          "inherit, as its builder is" in out, out)

    review = new_repo(tmp, "models-review")
    write(os.path.join(review, ".council", "council.config.md"),
          "# Council config\n\n## Run preferences\n- models: review=haiku, verifier=sonnet\n")
    code, review_run, err = council(review, "run", "open", "council-review")
    write_plan(review_run.strip(), selected=("hunt",))
    append(os.path.join(review_run.strip(), "run-plan.tsv"),
           "seat\thunt\tmodel\thaiku\treview seat\nseat\tverify-plan\tmodel\tsonnet\tverifier\n")
    code, out, _ = council(review, "run", "plan", "check")
    code_s, shown, _ = council(review, "run", "plan", "show")
    check("models: a review, where nobody builds, may put its seats on haiku and its verifier on sonnet",
          code == 0 and "plan: valid" in out and "model haiku" in shown and "model sonnet" in shown, out + shown + err)

    for line, want in (("- models: builder=gpt-5\n", "council.config.md's `- models:` line: 'gpt-5' is not a model "
                        "for builder — use inherit, fable, opus, sonnet or haiku"),
                       ("- models: lead=opus\n", "council.config.md's `- models:` line: 'lead' is not a role — use "
                        "builder, review, verifier or map")):
        models_line(line)
        write(plan_path, plain)
        code, out, _ = council(repo, "run", "plan", "check")
        check("models: an unknown name in the line is refused — " + line.strip(), code == 1 and want in out, out)
    models_line("")
    plan_with(build="gpt-5")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: an unknown name on a seat row is refused, listing the names",
          code == 1 and "seat model must be inherit, fable, opus, sonnet or haiku" in out, out)

    routed = "seat\tbuild\tpurpose\tmapping\tchart the area\n"
    models_line("- seat models: on\n- models: builder=opus, verifier=opus\n")
    write(plan_path, plain + routed + "seat\tbuild\tmodel\thaiku\tmapping seat\n")
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: an old `- seat models: on` line routes nothing — a mapping worker's own haiku is refused, naming "
          "inherit (D74)",
          code == 1 and "`- seat models:` is no longer read, so build can't take haiku as a seat's own choice" in out
          and "make seat/build/model inherit" in out, out)
    write(plan_path, plain + routed)
    code, out, _ = council(repo, "run", "plan", "check")
    check("models: the same mapping worker on the session's model passes beside the old line",
          code == 0 and "plan: valid" in out, out)
    code, out, _ = council(repo, "doctor")
    check("models: doctor says the old `- seat models:` line is no longer read, and why",
          "`- seat models:`, is no longer read: every worker runs on the session's model (D74)" in out, out)

    # D78: setup's mapping workers take the config's map= model (inherit, sonnet or haiku), and nobody else's row does.
    ms = new_repo(tmp, "models-map")
    ms_config = os.path.join(ms, ".council", "council.config.md")
    write(ms_config, "# Council config\n\n## Run preferences\n- models: map=sonnet\n")
    mrun = council(ms, "run", "open", "council-init")[1].strip().splitlines()[-1]
    mplan = os.path.join(mrun, "run-plan.tsv")
    opened = read(mplan)
    mapping = [x[2:].replace("<area>", "src").replace("<the area's paths>", "src/**")
               for x in opened.splitlines() if x.startswith("# ") and "\tmap-<area>\t" in x]
    squad = re.sub(r"^run\trun\tsize\tsolo\t.*$", "run\trun\tsize\tsquad\ta large repo: one mapping worker per area",
                   opened, flags=re.MULTILINE).replace("\testimated-tokens\t0\t", "\testimated-tokens\t80000\t") \
        + "\n".join(mapping) + "\n"

    def map_on(model):
        write(mplan, squad + ("seat\tmap-src\tmodel\t%s\tthe config's map= model\n" % model if model else ""))
        return council(ms, "run", "plan", "check")

    code, out, _ = map_on("sonnet")
    code_s, shown, _ = council(ms, "run", "plan", "show")
    check("models map=: a setup mapping worker on the config's map= model passes, and the plan shows it (D78)",
          code == 0 and "plan: valid" in out and "model sonnet" in shown, out + shown)
    code, out, _ = map_on("haiku")
    check("models map=: a mapping worker on another model than map= names is refused, naming the line and the fix",
          code == 1 and "haiku is not the model of setup's mapping workers in council.config.md (- models: map=sonnet)"
          in out and "make seat/map-src/model sonnet" in out, out)
    code, out, _ = map_on("")
    check("models map=: with no model row the mapping worker is on the session's model, and the plan is valid",
          code == 0 and "plan: valid" in out, out)
    write(ms_config, "# Council config\n\n## Run preferences\n- models: map=opus\n")
    code, out, _ = map_on("")
    check("models map=: a model a mapping worker may not take is refused in the line itself",
          code == 1 and "'opus' is not a model for map — a mapping worker takes inherit, sonnet or haiku" in out, out)
    write(ms_config, "# Council config\n\n## Run preferences\n- models: builder=opus, verifier=opus\n")
    code, out, _ = map_on("sonnet")
    check("models map=: with no map= on the line it reads inherit, and a mapping worker's own sonnet is refused",
          code == 1 and "(- models: map=inherit)" in out and "make seat/map-src/model inherit" in out, out)
    council(ms, "run", "close", "--status", "abandoned")


@part("models")
def doctor_hooks_live(tmp):
    """`council doctor` says which hooks are live (issue 69)."""
    repo = new_repo(tmp, "estimates")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- agent cap: 10\n")

    # Which hooks are live (issue 69): a hook that has fired in this session left a mark named after it.
    def hook(event, what):
        return "hook %-12s  %s" % (event, what)

    marks = os.path.join(GIT_ENV["XDG_CACHE_HOME"], "small-council", "sessions")
    os.makedirs(marks, exist_ok=True)
    for name in ("s-doc", "s-doc.session-start", "s-doc.bash-gate", "s-doc.turn-end"):
        open(os.path.join(marks, name), "w").close()
    code, out, err = council(repo, "doctor", "hooks", "--session", "s-doc")
    check("doctor hooks: one line per hook — live for the three that fired, not seen (and when it first runs) for the others, then the count",
          code == 0 and hook("SessionStart", "live") in out and hook("Stop", "live") in out and hook("bash-gate", "live") in out
          and hook("seat-gate", "not seen in this session (runs when a seat's agent stops)") in out
          and hook("agent-gate", "not seen in this session (runs before an agent is dispatched)") in out
          and "hooks: 3 of 5 live — the rest show as they fire" in out and "WARN" not in out, out + err)
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- agent cap: 1o\n"
          "- estimates: builder=lots\n- estimate per worker: 5\n")
    code, out, err = council(repo, "doctor")
    lines = out.splitlines()

    def said(key):
        return next((line for line in lines if "`- %s:" % key in line), "")
    check("doctor: a bad estimates line says the Chair can't price a run from it, never that a helper default stands in; "
          "other settings keep the default wording",
          "the Chair can't price a run from it" in said("estimates") and "default" not in said("estimates")
          and "the Chair can't price a run from it" in said("estimate per worker")
          and "the helper uses the setting's default" in said("agent cap"), out + err)
    # Issue 44: since 2.0 only a builder's and a verifier's figure price anything, and the doctor says so; the words
    # an older config carries (review=, plan=, converge=) stay readable (D23): a line with all five is not named.
    check("doctor: a bad estimates line names the two figures still priced, builder= and verifier=, and says the "
          "older words are still read and price nothing",
          "estimates takes builder= or verifier= with a token figure from 1k to 1M, such as builder=450k"
          in said("estimates")
          and "(review=, plan= and converge= are still read and price nothing)" in said("estimates"), out + err)
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- agent cap: 10\n"
          "- estimates: review=100k, plan=120k, builder=450k, verifier=90k, converge=200k\n")
    code, out, err = council(repo, "doctor")
    check("doctor: an estimates line with every word an older config wrote (review=, plan=, builder=, verifier=, "
          "converge=) is read without complaint",
          code in (0, 1) and "doctor: " in out and "estimates" not in out + err, out + err)
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n\n## Run preferences\n- agent cap: 10\n")
    code, out, err = council(repo, "doctor", "hooks", "--line", "--session", "s-doc")
    check("doctor hooks --line: only the count, the SessionStart banner's line", code == 0 and out.strip().startswith("hooks: 3 of 5 live"), out + err)
    code, out, err = council(repo, "doctor", "hooks", "--session", "s-late")
    check("doctor hooks: a session where neither SessionStart nor the bash gate fired gets a WARN each, and the fix: restart the session",
          code == 0 and "hooks: 0 of 5 live" in out and out.count("Fix: restart the session") == 2
          and "the SessionStart hook has not run in this session" in out and "the bash-gate hook has not run in this session" in out, out + err)
    code, out, err = council(repo, "doctor", "hooks", env={"CLAUDE_CODE_SESSION_ID": ""})
    check("doctor hooks: with no session id it says it cannot know, and says where to run it",
          code == 0 and "hooks: not known — this shell has no Claude Code session id" in out and "WARN" not in out, out + err)
    code, out, err = council(repo, "doctor", "--session", "s-doc")
    check("doctor: the full report ends with the hook lines, before its count", code in (0, 1) and out.index("hook SessionStart") < out.index("doctor: "), out + err)
    code, out, err = council(repo, "doctor", "--line")
    check("doctor: --line is for `doctor hooks` only, and a refusal says so", code == 2 and "council doctor hooks --line" in err, out + err)


@part("lifecycle")
def old_runs_refused(tmp):
    """D77: a run an older version opened on a path this one no longer runs (it entered a retired stage, its mode is
    not one a run has now, or it has no brief.md) is refused on resume and on a stage change, naming the next step;
    closing it and reading it still work. D76: the three retired stage names are refused on today's runs too."""
    old = new_repo(tmp, "old-run")
    write(os.path.join(old, ".council", "council.config.md"), "# Council config\n")
    run = council(old, "run", "open", "council-plan")[1].strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    write(st, read(st).replace("phase: convene", "phase: brief"))     # as the old engine left it, mid-Brief
    code, out, err = council(old, "state", "phase=work")
    check("state phase=: a run that entered Brief, a stage before 2.0, is refused — the reason, the close, the fresh "
          "start and the way to read it — and nothing is written",
          code == 2 and "run %s can't be advanced" % name in err
          and "it entered brief, a stage the runs before 2.0 had" in err
          and "next: close it paused: council run close --run %s --status paused" % name in err
          and "start the work again (council run open council-plan)" in err
          and "council status --run %s" % name in err and "phase: brief" in read(st), out + err)
    code, out, err = council(old, "run", "resume", "--run", name)
    check("run resume: the same run is refused the same way",
          code == 2 and "run %s can't be resumed" % name in err and "close it paused" in err, out + err)
    code, out, err = council(old, "state", "next=tell the owner")
    check("state: a key that is not a stage change is still written on an old run",
          code == 0 and "next: tell the owner" in read(st), out + err)
    code, out, err = council(old, "status", "--run", name)
    check("status: an old run is still read, its stage named as an older run's",
          code == 0 and "Writing the briefs (an older run)" in out, out + err)
    dest = os.path.join(tmp, "old-run-export")
    code, out, err = council(old, "run", "export", "--anon", name, dest)
    check("run export: an old run is still exported", code == 0 and os.path.isfile(os.path.join(dest, "session-state.md")),
          out + err)
    code, out, err = council(old, "run", "close", "--status", "paused")
    check("run close --status paused: an old run closes paused", code == 0 and "status: paused" in read(st), out + err)
    code, out, err = council(old, "run", "resume", "--run", name)
    check("run resume: once it is paused, the refusal says to leave it as it is",
          code == 2 and "next: it is paused, so leave it as it is, then start the work again" in err, out + err)
    code, out, err = council(old, "run", "close", "--run", name, "--status", "abandoned")
    check("run close --status abandoned: a paused old run can still be closed for good",
          code == 0 and "status: abandoned" in read(st), out + err)
    run = council(old, "run", "open", "council-review")[1].strip().splitlines()[-1]
    name, st = os.path.basename(run), os.path.join(run, "session-state.md")
    code, out, err = council(old, "state", "phase=assign")
    check("state phase=assign: a retired stage name is refused on today's run, naming the stages there are",
          code == 2 and "phase=assign is not a stage" in err and "convene, prepare, work" in err
          and "phase: convene" in read(st), out + err)
    os.remove(os.path.join(run, "brief.md"))
    code, out, err = council(old, "state", "phase=prepare")
    check("state phase=: a review run with no brief.md is an older version's, and is refused",
          code == 2 and "it has no brief.md, which a council-review run is given as it opens" in err, out + err)
    write(st, read(st).replace("mode: council-review", "mode: context-core"))
    code, out, err = council(old, "state", "phase=prepare")
    check("state phase=: a run whose mode no run has now is refused, with no command to guess at",
          code == 2 and "its mode, context-core, is not one a run has now" in err
          and "start the work again (the council command for the work)" in err, out + err)
    code, out, err = council(old, "run", "close", "--status", "abandoned")
    check("run close: a run on the old engine's mode still closes", code == 0 and "status: abandoned" in read(st),
          out + err)


@part("lifecycle")
def old_run_paused_by_open(tmp):
    """A run an older version left in progress blocked every new run until it was closed by hand (twice, in real
    projects). council run open now closes such a run paused itself, says so in one line with where its files are,
    and opens the new run; a run this version can resume still blocks it, as before."""
    repo = new_repo(tmp, "old-run-open")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    old = council(repo, "run", "open", "council-plan")[1].strip().splitlines()[-1]
    name, st = os.path.basename(old), os.path.join(old, "session-state.md")
    write(st, read(st).replace("phase: convene", "phase: brief"))     # as the old engine left it, mid-Brief
    code, out, err = council(repo, "run", "open", "council-review")
    new = out.strip().splitlines()[-1] if out.strip() else ""
    said = [line for line in err.splitlines() if name in line]
    check("run open: an older version's run left in progress is closed paused, in one line naming why and where its "
          "files are, and the new run opens",
          code == 0 and "status: paused" in read(st) and len(said) == 1 and "closed it paused" in said[0]
          and "it entered brief" in said[0] and old.replace("\\", "/") in said[0].replace("\\", "/")
          and os.path.isdir(new) and new != old, out + err)
    check("run open: stdout is still the new run's path alone", out.strip() == new, out)
    made = {f: os.stat(os.path.join(new, f)).st_mtime_ns for f in ("brief.md", "run-plan.tsv", "session-state.md")}
    check("run open: a new run's brief and plan are written before its state, so no run open in between can take it "
          "for an older version's run (no brief.md) and pause it",
          made["brief.md"] <= made["session-state.md"] and made["run-plan.tsv"] <= made["session-state.md"], str(made))
    council(repo, "run", "close", "--run", os.path.basename(new), "--status", "abandoned")
    keep = council(repo, "run", "open", "council-plan")[1].strip().splitlines()[-1]
    code, out, err = council(repo, "run", "open", "council-review")
    check("run open: a run this version can resume still blocks a new one, and is left in progress",
          code == 2 and "a run is already in progress on this working tree (%s)" % os.path.basename(keep) in err
          and "status: in-progress" in read(os.path.join(keep, "session-state.md")), out + err)


@part("reports")
def reports_refusals(tmp):
    """The words and flags memory, map, fingerprint, doctor and prior refuse, each with its usage or the next
    step, before anything is read or written; and the two commands 2.1.0 retired, each naming what replaced it (D76)."""
    repo = new_repo(tmp, "reports")
    write(os.path.join(repo, "src", "a.py"), "def f():\n    return 1\n")
    write(os.path.join(repo, "tests", "test_a.py"), "from src.a import f\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n## Memory\n- conventions: docs/gone.md\n")
    code, _, err = council(repo, "memory")
    check("memory: a configured memory file that is missing is a refusal naming the line to fix",
          code == 2 and "docs/gone.md, which doesn't exist" in err and "point '- conventions:'" in err, err)
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    write(os.path.join(repo, ".council", "conventions.md"), "# Conventions\n## Anti-Patterns (AP)\n### AP-1: revoke "
          "first\n**Pattern:** revoke before lookup\n**Scope:** src/**\n")
    before = read(os.path.join(repo, ".council", "conventions.md"))
    short = "usage: council memory [index | select [path|slug …] | check | tidy | propose … | accept … | reject …]"
    propose = "usage: council memory propose claim <id> [--scope <paths>] | memory propose repair <task> --scope"
    for words, want in ((("memory", "index", "x"), short), (("memory", "nosuch"), "propose claim|repair <id>"),
                        (("memory", "propose", "claim"), propose), (("memory", "propose", "guess", "C1"), propose),
                        (("memory", "accept"), "usage: council memory accept F-<n> --user-said"),
                        (("memory", "reject", "F-1"), "memory reject needs --user-said \"<the user's own words>\""),
                        (("memory", "accept", "F-1", "--user-said", ""), "--user-said needs a value"),
                        (("memory", "select", "--json"), "memory select doesn't take --json"),
                        (("memory", "check", "--user-said", "x"), "memory doesn't take --user-said"),
                        (("ledger",), "unknown command 'ledger' — removed in 2.1.0: nothing is recorded per seat "
                         "any more: council status --run <folder> has a run's own figures"),
                        (("ledger", "advice"), "unknown command 'ledger' — removed in 2.1.0"),
                        (("collect",), "unknown command 'collect' — removed in 2.1.0: council check reads the run's "
                         "synthesis or seat files"),
                        (("collect", "--run", "x"), "unknown command 'collect' — removed in 2.1.0"),
                        (("map",), 'usage: council map status | map touch <dir>="<line>" …'),
                        (("map", "status", "x"), 'usage: council map status | map touch <dir>="<line>" …'),
                        (("fingerprint", "x"), "usage: council fingerprint [check]"),
                        (("doctor", "x"), "doctor doesn't take 'x'"), (("prior", "--json"), "prior doesn't take")):
        code, out, err = council(repo, *words)
        check("%s: refused — %s" % (" ".join(words), want), code == 2 and want in err and not out, out + err)
    check("memory: no refusal touched the memory file", read(os.path.join(repo, ".council", "conventions.md")) == before)
    for words, want in ((("map", "status"), "no map yet — write .council/map.md from the plugin's references/templates/map.md"),):
        code, out, err = council(repo, *words)
        check("%s: says what is missing, exit 0" % " ".join(words), code == 0 and want in out, out + err)


@part("reports")
def reports_packs_removed(tmp):
    """Context packs and the impact graph were removed (2026-11-15): an old config's `context packs: on` does
    nothing, council index writes no impact.tsv, and an old run's contexts/ and impact.tsv stay as they were. The
    old seat pack's words (context build <seat>, context show) are refused by T3's task pack, which took the name."""
    repo = new_repo(tmp, "packs")
    write(os.path.join(repo, "src", "a.py"), "def f():\n    return 1\n")
    write(os.path.join(repo, "tests", "test_a.py"), "from src.a import f\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a")
    write(os.path.join(repo, ".council", "council.config.md"),
          "# Council config\n## Run preferences\n- context packs: on\n")
    code, run, err = council(repo, "run", "open", "council-review")
    run = run.strip()
    check("an old config's context packs: on is read without complaint",
          code == 0 and "context" not in err and "config" not in err, err)
    old = {os.path.join(run, "impact.tsv"): "kind\tpath\nchanged\tsrc/a.py\n",
           os.path.join(run, "contexts", "x.md"): "# an old pack\n"}
    for path, text in old.items():
        write(path, text)
    write(os.path.join(repo, "src", "a.py"), "def f():\n    return 2\n")
    code, out, err = council(repo, "index")
    check("index: the change index alone, no impact graph and no warning",
          code == 0 and "index: 1 files" in out and "impact" not in out + err, out + err)
    code, out, err = council(repo, "impact")
    check("impact: an unknown command now, and the refusal names council help",
          code == 2 and "unknown command 'impact' — see: council help" in err and not out, out + err)
    for words, want in ((("context", "build", "x"), "context build takes task-<n> (task-3, T3 or 3), not 'x'"),
                        (("context", "show", "x"), "usage: council context build task-<n>")):
        code, out, err = council(repo, *words)
        check("%s: the old pack's words are refused, naming council context build task-<n> (T3's task pack)"
              % " ".join(words), code == 2 and want in err and "unknown command" not in err and not out, out + err)
    check("an old run's impact.tsv and contexts/ are left as they were",
          all(read(path) == text for path, text in old.items()))
    code, out, err = council(repo, "prior")
    check("prior: no earlier council work on the changed files, exit 0",
          code == 0 and "prior: no earlier council work mentions these paths" in out, out + err)


@part("reports")
def reports_views_removed(tmp):
    """History, tuning, outcomes, the terminal view and the pet were removed (2026-11-15, D40): each is refused as
    any unknown command is, council help names none of them, and council status prints no live-view line."""
    repo = new_repo(tmp, "views")
    write(os.path.join(repo, ".council", "council.config.md"),
          "# Council config\n## Run preferences\n- estimate per worker: 150k\n- estimates: review=100k\n")
    code, run, err = council(repo, "run", "open", "council-review")
    check("an old config's estimate lines are read without complaint", code == 0 and "estimate" not in err, err)
    for words in (("history",), ("history", "--json"), ("tune",), ("tune", "propose", "--json"),
                  ("tune", "apply", "budget", "150k", "--user-said", "yes"), ("tune", "revert", "budget"),
                  ("outcomes",), ("outcomes", "--json"), ("tui",), ("tui", "--json"), ("pet",)):
        code, out, err = council(repo, *words)
        check("%s: an unknown command now, and the refusal names council help" % " ".join(words),
              code == 2 and err == "council: unknown command '%s' — see: council help\n" % words[0] and not out,
              out + err)
    for flag in ("--watch", "--stop", "--demo", "--still", "--expand=x", "--pose=x", "--exit-after=1"):
        code, out, err = council(repo, "status", flag)
        check("status %s: the removed views' flag is an unknown option now, naming council help" % flag,
              code == 2 and err == "council: unknown option '%s' — see: council help\n" % flag, out + err)
    code, out, err = council(repo, "help")
    check("help: names none of the removed commands", code == 0 and not any(
        "council " + word in out for word in ("history", "tune", "outcomes", "tui", "pet")), out)
    check("help: says every command needs Python 3.8+, and names tools=, run open --code-root, patch save --base and "
          "doctor hooks", "optional Python" not in out and "bash + git" not in out and "Python 3.8+" in out
          and "[tools=N]" in out and "--code-root" in out and "patch save <task> [<report>] [--base <rev>]" in out
          and "council doctor hooks" in out, out)
    code, out, err = council(repo, "status")
    check("status: an open run's card has no live-view line", code == 0 and "Status:" in out
          and "Live view" not in out and "tui" not in out, out + err)


@part("setup")
def setup_detect(tmp):
    """council init detect names the checks each stack's own files show, with their probes, and invents none; it
    writes nothing, and a project that shows no check says none found."""
    stacks = {
        "py": ({"pyproject.toml": "[project]\nname = 'x'\n[tool.pytest.ini_options]\naddopts = '-q'\n[tool.ruff]\n",
                "Makefile": "test:\n\tpytest\ndeploy:\n\techo\n", "src/app.py": "x = 1\n"},
               {"pytest", "ruff", "make-test"}),
        "node": ({"package.json": '{"scripts": {"test": "vitest run", "lint": "eslint .", "lint:fix": "eslint --fix .",'
                                  ' "dev": "vite", "typecheck": "tsc --noEmit"}}',
                  "pnpm-lock.yaml": "x\n", "tsconfig.json": "{}\n", "src/App.tsx": "x\n"},
                 {"pnpm-test", "pnpm-lint", "pnpm-typecheck"}),
        "go": ({"go.mod": "module x\n", ".golangci.yml": "x: 1\n", "main.go": "package main\n",
                "scripts/build.ps1": "x\n"}, {"go-test", "go-vet", "golangci-lint", "scripts-build-ps1"}),
        "none": ({"README.md": "hi\n"}, set()),
    }
    said = {}
    for name, (files, want) in stacks.items():
        repo = setup_repo(tmp, "detect-" + name, files)
        code, out, err = council(repo, "init", "detect")
        said[name] = out
        check("init detect (%s): names exactly the checks its files show: %s"
              % (name, ", ".join(sorted(want)) or "none"), code == 0 and init_checks_named(out) == want, out + err)
        check("init detect (%s): writes nothing" % name, not os.path.exists(os.path.join(repo, ".council"))
              and not git(repo, "status", "--porcelain"), out)
    check("init detect: each check comes with its probe and broken twin, ready to run",
          "  probe: council gate probe-pytest -- 'python -m pytest --collect-only -q'" in said["py"]
          and "  broken: council gate probe-pytest-broken -- 'python -m pytest_not_installed" in said["py"], said["py"])
    check("init detect: a project that shows no check says none found, and every watch list is listed with its "
          "page, no seat (D72, D73)",
          "checks: none found" in said["none"] and said["none"].count("\nwatch list: ") == 14
          and "\nseat: " not in said["none"] and "stack-fingerprint: " in said["none"]
          and "watch list: quality-testing · Tests · references/quality-testing.md · seen: nothing in the file list"
          in said["none"]
          and "watch list: refactoring · Structure and refactoring · references/refactoring.md · seen: every codebase "
          "has structure" in said["none"], said["none"])
    check("init detect: a list's line says what the file list shows for it",
          "**/*.tsx" in line_of(said["node"], "watch list: quality-frontend ·")
          and "seen: nothing" in line_of(said["node"], "watch list: quality-postgres ·"), said["node"])
    for words, want in ((("init",), "usage: council init detect"), (("init", "go"), "usage: council init detect"),
                        (("init", "detect", "--quick"), "init detect only reads"),
                        (("init", "scaffold", "x"), "usage: council init detect")):
        code, out, err = council(repo, *words)
        check("%s: refused — %s" % (" ".join(words), want), code == 2 and want in err and not out, out + err)


@part("setup")
def setup_scaffold(tmp):
    """A full scaffold after two probes: the Gates rows say what the probes found, gate --all runs the passing one and
    skips the failing and the unprobed; without a setup run the full scaffold is refused before it writes."""
    repo = setup_repo(tmp, "scaffold", {"scripts/test.sh": 'echo "1 passed"\n',
                                        "scripts/lint.sh": 'echo "lint: 2 problems"; exit 1\n',
                                        "pyproject.toml": "[tool.mypy]\nstrict = true\n"})
    code, out, err = council(repo, "init", "scaffold")
    check("init scaffold: refused with no open council-init run, naming how to open one, the probes and --quick",
          code == 2 and "council run open council-init" in err and "council init scaffold --quick" in err
          and not os.path.exists(os.path.join(repo, ".council")), out + err)
    council(repo, "run", "open", "council-init")
    council(repo, "gate", "probe-scripts-test-sh", "--", "bash scripts/test.sh")
    council(repo, "gate", "probe-scripts-test-sh-broken", "--", "bash scripts/no-such-test.sh")
    council(repo, "gate", "probe-scripts-lint-sh", "--", "bash scripts/lint.sh")
    code, out, err = council(repo, "init", "scaffold")
    cfg = read(os.path.join(repo, ".council", "council.config.md"))
    check("init scaffold: the passing probe with a failing broken twin is ✓ and mandatory, its Probe cell names both",
          code == 0 and "| scripts-test-sh | `bash scripts/test.sh` | verify | yes | ✓ " in cfg
          and "| `bash scripts/test.sh` · broken: fail, exit 127 |" in cfg, out + err + cfg)
    check("init scaffold: the failing probe is ✗ with its exit, the unprobed candidate ✗ not probed",
          re.search(r"\| scripts-lint-sh \| `bash scripts/lint\.sh` \| [^|]+ \| no \| ✗ [0-9-]+: probe failed, "
                    r"exit 1 \|", cfg) is not None and "| mypy | `python -m mypy .` |" in cfg
          and "| ✗ not probed: no probe-mypy in the setup run |" in cfg, cfg)
    head = git(repo, "rev-parse", "--short", "HEAD")
    check("init scaffold: the config is stamped (last-verified, the line council fingerprint prints) and has no "
          "roster, cards or ledger line (D72); the map is stamped at HEAD",
          "last-verified: %s @ %s" % (time.strftime("%Y-%m-%d"), head) in cfg
          and council(repo, "fingerprint")[1].strip() in cfg and "## Roster" not in cfg and "| <Seat> |" not in cfg
          and re.search(r"^- (cards|ledger|seat models):", cfg, re.MULTILINE) is None
          and "map-commit: " + git(repo, "rev-parse", "HEAD") in read(os.path.join(repo, ".council", "map.md"))
          and "- sharing: team" in cfg and "setup: quick" not in cfg, cfg)
    check("init scaffold: what is left for the Chair is said: the Stack section, the book with the stack page's "
          "reasons and watch lists, the map's prose; no roster",
          "Left for the Chair: the roster" not in out and "Left for the Chair: the ## Stack section" in out
          and "each part with its reason and its watch lists" in line_of(out, "Left for the Chair: the book")
          and "Left for the Chair: the map's prose" in out, out)
    code, out, err = council(repo, "gate", "--all")
    check("gate --all after the scaffold: runs the probed check and skips the failing and the unprobed one",
          code == 0 and "gate scripts-test-sh: pass" in out and "gate mypy: skipped" in out
          and "gate scripts-lint-sh: skipped" in out and "1 ran" in out, out + err)
    before = home_files(repo)
    council(repo, "run", "close", "--status", "abandoned")
    code, out, err = council(repo, "init", "scaffold")
    check("init scaffold again (its run closed): changes no file, keeps each and names the refresh",
          code == 0 and home_files(repo) == before and out.count("Kept ") == 3
          and "a council-init refresh is the next step" in out, out + err)


@part("setup")
def setup_quick(tmp):
    """--quick in a fresh repo: git status stays clean, doctor finds no error, a review run opens, and a second run
    changes nothing; an existing config is never overwritten."""
    repo = setup_repo(tmp, "quick", {"src/auth/login.py": "x = 1\n", "tests/test_login.py": "x = 1\n",
                                     "scripts/test.sh": 'echo "1 passed"\n'})
    code, out, err = council(repo, "init", "scaffold", "--quick")
    cfg = read(os.path.join(repo, ".council", "council.config.md"))
    check("init scaffold --quick: says it is a quick setup, that /council-init does the full one, and leaves nothing",
          code == 0 and "This is a quick setup" in out and "/council-init does the full setup" in out
          and "Left for the Chair: nothing" in out, out + err)
    check("init scaffold --quick: git status stays clean (sharing: just me, git's exclude list)",
          not git(repo, "status", "--porcelain", "--untracked-files=all") and "- sharing: just me" in cfg, cfg)
    check("init scaffold --quick: no roster (D72), and an unprobed check that gate --all will skip",
          "## Roster" not in cfg and "| fowler |" not in cfg and "Kent Beck" not in cfg
          and re.search(r"^- (cards|ledger|seat models):", cfg, re.MULTILINE) is None
          and "setup: quick" in cfg and "no check probed, no map, no book" in line_of(cfg, "setup: quick")
          and "| scripts-test-sh | `bash scripts/test.sh` |" in cfg and "✗ not probed: quick setup" in cfg
          and not os.path.exists(os.path.join(repo, ".council", "map.md")), cfg)
    code, out, err = council(repo, "doctor")
    check("doctor after a quick setup: no error, and a warning that names it and what the full setup adds",
          code == 0 and "ERROR" not in out and "comes from a quick setup" in out
          and "run /council-init for the full setup" in out, out + err)
    code, out, err = council(repo, "run", "open", "council-review")
    check("run open council-review after a quick setup: opens", code == 0 and "/runs/" in out, out + err)
    council(repo, "run", "close", "--status", "abandoned")
    before = home_files(repo)
    code, out, err = council(repo, "init", "scaffold", "--quick")
    check("init scaffold --quick again: changes no file and names the refresh",
          code == 0 and home_files(repo) == before and "Kept " in out
          and "a council-init refresh is the next step" in out and not git(repo, "status", "--porcelain"), out + err)
    mine = setup_repo(tmp, "quick-kept", {"a.py": "x = 1\n"})
    write(os.path.join(mine, ".council", "council.config.md"), "# my config\n")
    code, out, err = council(mine, "init", "scaffold", "--quick")
    check("init scaffold --quick: an existing config is kept as it is, and the output names the refresh",
          code == 0 and read(os.path.join(mine, ".council", "council.config.md")) == "# my config\n"
          and "Kept " in out and "council-init refresh" in out and "This is a quick setup" not in out, out + err)
    empty = setup_repo(tmp, "quick-empty", {"README.md": "hi\n"})
    council(empty, "init", "scaffold", "--quick")
    code, out, err = council(empty, "doctor")
    check("doctor after a quick setup that found no check: a warning naming the full setup, not an error",
          code == 0 and "ERROR" not in out and "the quick setup found no check" in out, out + err)


@part("setup")
def setup_next_steps(tmp):
    """With no council, run status and doctor say what each mode starts on (a review on the quick setup); on a quick
    setup's config a missing map is the full setup's to build, and the doctor's warning names no seat cards."""
    bare = setup_repo(tmp, "no-council", {"a.py": "x = 1\n"})
    code, out, err = council(bare, "run", "status")
    check("run status with no council: a review starts on the quick setup, the other modes on /council-init",
          code == 0 and "council init scaffold --quick" in out and "/council-init first" in out
          and "— run council-init" not in out, out + err)
    code, out, err = council(bare, "doctor")
    check("doctor with no council home: its fix names the quick setup for a review and /council-init for the rest",
          code == 1 and "council init scaffold --quick" in out and "/council-init first" in out, out + err)
    quick = setup_repo(tmp, "quick-map", {"a.py": "x = 1\n"})
    council(quick, "init", "scaffold", "--quick")
    code, out, err = council(quick, "map", "status")
    check("map status on a quick setup: no map, go on without it, the full setup builds it",
          code == 0 and "quick setup" in out and "/council-init" in out and "as Prepare says" not in out, out + err)
    code, out, err = council(quick, "doctor")
    check("doctor on a quick setup: the map warning names the full setup, and the quick warning names no seat cards",
          "WARN  no map.md\n       Fix: this council comes from a quick setup" in out and "seat cards and no map" not in out
          and "comes from a quick setup (council.config.md" in out, out + err)
    plain = setup_repo(tmp, "plain-map", {"a.py": "x = 1\n"})
    write(os.path.join(plain, ".council", "council.config.md"), "# Council config — x\n")
    code, out, err = council(plain, "map", "status")
    check("map status on any other config: as before, the template Prepare writes it from",
          code == 0 and "as Prepare says" in out and "quick setup" not in out, out + err)


@part("setup")
def setup_fails_today(tmp):
    """A probe that ran and failed while its broken twin could not run is a working check that fails today: ✓, not
    mandatory, and gate --all runs it. A failed probe with no twin, or one that could not run, stays ✗."""
    repo = setup_repo(tmp, "fails-today", {"scripts/lint.sh": 'echo "E1 a real lint error"; exit 1\n',
                                           "scripts/check.sh": 'echo "bad"; exit 1\n',
                                           "scripts/test.sh": "no-such-runner-here\n"})
    council(repo, "run", "open", "council-init")
    for name, command in (("scripts-lint-sh", "bash scripts/lint.sh"),
                          ("scripts-lint-sh-broken", "bash scripts/no-such-lint.sh"),
                          ("scripts-check-sh", "bash scripts/check.sh"),
                          ("scripts-test-sh", "bash scripts/test.sh"),
                          ("scripts-test-sh-broken", "bash scripts/no-such-test.sh")):
        council(repo, "gate", "probe-" + name, "--", command)
    code, out, err = council(repo, "init", "scaffold")
    cfg = read(os.path.join(repo, ".council", "council.config.md"))
    check("init scaffold: a probe that failed while its broken twin could not run is ✓, fails today, not mandatory",
          code == 0 and re.search(r"\| scripts-lint-sh \| [^|]+ \| [^|]+ \| no \| ✓ [0-9-]+: runs, and fails today "
                                  r"\(probe exit 1\) \| `bash scripts/lint\.sh` · broken: fail, exit 127 \|", cfg)
          is not None, out + err + cfg)
    check("init scaffold: a failed probe with no twin, and one that could not run itself, stay ✗",
          "| ✗ " in line_of(cfg, "| scripts-check-sh |") and "probe failed, exit 1" in line_of(cfg, "| scripts-check-sh |")
          and "| ✗ " in line_of(cfg, "| scripts-test-sh |"), cfg)
    code, out, err = council(repo, "gate", "--all")
    check("gate --all: runs the check that fails today, and skips the two that stay ✗",
          "gate scripts-lint-sh: FAIL (exit 1" in out and "gate scripts-check-sh: skipped" in out
          and "gate scripts-test-sh: skipped" in out, out + err)


@part("setup")
def setup_from_quick(tmp):
    """A quick setup made full: with a setup run open, scaffold fills only the `✗ not probed` rows the run probed and
    writes the map skeleton; nothing else in the config changes, and a second run changes nothing. A config with no
    `setup: quick` line is kept whole."""
    repo = setup_repo(tmp, "from-quick", {"scripts/test.sh": 'echo "1 passed"\n', "scripts/lint.sh": "exit 0\n",
                                          "pyproject.toml": "[tool.mypy]\n"})
    council(repo, "init", "scaffold", "--quick")
    path = os.path.join(repo, ".council", "council.config.md")
    write(path, read(path).replace("✗ not probed: quick setup, no probe ran | not run: `bash scripts/lint.sh`",
                                   "✗ 2026-11-01: the Chair's own word | not run: `bash scripts/lint.sh`"))
    before = read(path)
    code, out, err = council(repo, "init", "scaffold")
    check("init scaffold on a quick config with no setup run: kept whole, naming the run to open",
          code == 0 and read(path) == before and "council run open council-init" in out, out + err)
    council(repo, "run", "open", "council-init")
    council(repo, "gate", "probe-scripts-test-sh", "--", "bash scripts/test.sh")
    council(repo, "gate", "probe-scripts-lint-sh", "--", "bash scripts/lint.sh")
    code, out, err = council(repo, "init", "scaffold")
    after = read(path)
    changed = [(a, b) for a, b in zip(before.split("\n"), after.split("\n")) if a != b]
    check("init scaffold on a quick config: only the probed `✗ not probed` row changed, as a first write writes it",
          code == 0 and len(before.split("\n")) == len(after.split("\n")) and len(changed) == 1
          and changed[0][1].startswith("| scripts-test-sh | `bash scripts/test.sh` | verify | no | ✓ ")
          and "Updated " in out and "scripts-test-sh" in line_of(out, "Updated ")
          and "setup: quick" in after and "✗ 2026-11-01: the Chair's own word" in after, out + err + after)
    check("init scaffold on a quick config: writes the map skeleton, and leaves Stack, the book, the map's prose "
          "and the setup: quick line to the Chair, no roster",
          os.path.isfile(os.path.join(repo, ".council", "map.md")) and "Left for the Chair: the roster" not in out
          and "Left for the Chair: the book" in out and "Left for the Chair: the ## Stack section" in out and "Left for the Chair: the map's prose" in out
          and "Left for the Chair: the `setup: quick` line" in out, out)
    files = home_files(repo)
    code, out, err = council(repo, "init", "scaffold")
    check("init scaffold on a quick config again: changes nothing", code == 0 and home_files(repo) == files
          and "Updated " not in out, out + err)
    full = setup_repo(tmp, "full-kept", {"scripts/test.sh": 'echo "1 passed"\n'})
    council(full, "init", "scaffold", "--quick")
    cfg = os.path.join(full, ".council", "council.config.md")
    write(cfg, "\n".join(line for line in read(cfg).split("\n") if not line.startswith("setup: quick")))
    kept = read(cfg)
    council(full, "run", "open", "council-init")
    council(full, "gate", "probe-scripts-test-sh", "--", "bash scripts/test.sh")
    code, out, err = council(full, "init", "scaffold")
    check("init scaffold on a config with no setup: quick line: kept whole, even with probes in the run",
          code == 0 and read(cfg) == kept and "Kept " in out and "Updated " not in out, out + err)


@part("setup")
def setup_small_stack(tmp):
    """A repo whose languages each have under three files: the fingerprint line lists none, byte for byte as before
    (the config stores it and fingerprint check compares it), and where a person reads the stack — init detect and a
    quick setup's Stack section — what was seen is said with its counts."""
    repo = setup_repo(tmp, "small-stack", {"a.py": "x = 1\n", "b.py": "x = 2\n", "run.sh": "echo\n", "README.md": "hi\n"})
    summary = "manifests: none · languages: none"
    hashed = subprocess.run([GIT, "hash-object", "--stdin"], input=summary.encode("utf-8"), capture_output=True,
                            check=True).stdout.decode().strip()[:12]
    line = "stack-fingerprint: %s — %s" % (hashed, summary)
    code, out, err = council(repo, "fingerprint")
    check("fingerprint of a small repo: the line is byte for byte the one it always was (no language at three files)",
          code == 0 and out == line + "\n", out + err)
    code, out, err = council(repo, "init", "detect")
    check("init detect on a small repo: the fingerprint line is unchanged, and the languages seen are named with "
          "their counts", code == 0 and line + "\n" in out and "py 2" in out and "sh 1" in out
          and "py 2" not in line_of(out, "stack-fingerprint:"), out + err)
    council(repo, "init", "scaffold", "--quick")
    cfg = read(os.path.join(repo, ".council", "council.config.md"))
    stack = cfg.split("## Stack", 1)[-1].split("\n## ", 1)[0]
    check("init scaffold --quick on a small repo: the config keeps the same fingerprint line, and its Stack section "
          "names the languages seen with their counts", line + "\n" in cfg and "py 2" in stack and "sh 1" in stack,
          cfg)
    code, out, err = council(repo, "fingerprint", "check")
    check("fingerprint check after it: the stack is unchanged", code == 0 and "unchanged" in out, out + err)
    big = setup_repo(tmp, "big-stack", {"a.py": "1\n", "b.py": "2\n", "c.py": "3\n", "run.sh": "echo\n"})
    code, out, err = council(big, "init", "detect")
    check("init detect with a language listed: no seen line", code == 0 and "languages: py" in out
          and "sh 1" not in out, out + err)


@part("setup")
def setup_no_placeholders(tmp):
    """Both scaffolds write ## Hard rules empty (what its readers take for no rule yet) and ## Notes empty, never
    the template's <…> placeholders; outside a comment the only placeholders left are the ones named under Left for
    the Chair (the full setup's Stack section; there is no <Seat> row, D72). The full scaffold names Hard rules
    there; --quick doesn't."""
    def placeholders(cfg):
        return re.findall(r"<[^<>]*>", re.sub(r"<!--.*?-->", "", cfg, flags=re.S))

    def section(cfg, name):
        return [x for x in cfg.split("\n## " + name, 1)[-1].split("\n## ", 1)[0].split("\n")[1:] if x.strip()]

    quick = setup_repo(tmp, "ph-quick", {"scripts/test.sh": 'echo "1 passed"\n'})
    code, out, err = council(quick, "init", "scaffold", "--quick")
    cfg = read(os.path.join(quick, ".council", "council.config.md"))
    check("init scaffold --quick: Hard rules and Notes are written empty, no placeholder is left, and Hard rules is "
          "not left for the Chair", code == 0 and "## Hard rules\n" in cfg and section(cfg, "Hard rules") == []
          and section(cfg, "Notes") == [] and placeholders(cfg) == [] and "Hard rules" not in out, out + err + cfg)
    full = setup_repo(tmp, "ph-full", {"scripts/test.sh": 'echo "1 passed"\n'})
    council(full, "run", "open", "council-init")
    code, out, err = council(full, "init", "scaffold")
    cfg = read(os.path.join(full, ".council", "council.config.md"))
    stack = cfg.split("## Stack", 1)[-1].split("\n## ", 1)[0]
    left = [p for p in placeholders(cfg) if p not in stack]
    check("init scaffold: Hard rules and Notes are written empty, the only placeholder left is the Stack section's, "
          "and Hard rules is named under Left for the Chair",
          code == 0 and section(cfg, "Hard rules") == [] and section(cfg, "Notes") == [] and left == []
          and "| <Seat> |" not in cfg
          and "Left for the Chair: the ## Hard rules section" in out, out + err + str(left))


@part("setup")
def setup_from_quick_by_header(tmp):
    """A quick setup made full reads its Gates table by the header's column names: a table with a column of the
    project's own and two columns swapped is filled in its own layout (gate --all then runs the row), and one whose
    header names no Checked column is left whole, the output naming the column and the next step."""
    def quick_repo(name):
        repo = setup_repo(tmp, name, {"scripts/test.sh": 'echo "1 passed"\n'})
        council(repo, "init", "scaffold", "--quick")
        return repo, os.path.join(repo, ".council", "council.config.md")

    def relaid(cfg, order):
        """The Gates header and rows with their cells in this order (template column names; 'Owner' is new)."""
        lines = cfg.split("\n")
        at = lines.index("## Gates")
        head = [c.strip() for c in lines[at + 1].strip("|").split("|")]
        for i in range(at + 1, len(lines)):
            if not lines[i].startswith("|"):
                break
            cut = [c.strip() for c in lines[i].strip("|").split("|")]
            row = dict(zip(head, cut))
            row["Owner"] = "Owner" if i == at + 1 else ("---" if i == at + 2 else "team-a")
            lines[i] = "| %s |" % " | ".join(row[name] for name in order)
        return "\n".join(lines)

    repo, path = quick_repo("by-header")
    write(path, relaid(read(path), ("Gate", "Command", "Owner", "Run at", "Checked", "Mandatory", "Probe", "Needs",
                                    "Side effects")))
    council(repo, "run", "open", "council-init")
    council(repo, "gate", "probe-scripts-test-sh", "--", "bash scripts/test.sh")
    code, out, err = council(repo, "init", "scaffold")
    row = [c.strip() for c in line_of(read(path), "| scripts-test-sh |").strip("|").split("|")]
    check("init scaffold on a quick config whose Gates table has a column of its own and two swapped: the probed row "
          "is filled in the table's own layout, the project's column kept",
          code == 0 and len(row) == 9 and row[2] == "team-a" and row[3] == "verify" and row[4].startswith("✓ ")
          and row[5] == "no" and row[6] == "`bash scripts/test.sh`" and "Updated " in out, out + err + str(row))
    code, out, err = council(repo, "gate", "--all")
    check("gate --all after it: runs the filled row", code == 0 and "gate scripts-test-sh: pass" in out, out + err)
    repo, path = quick_repo("by-header-lacking")
    write(path, relaid(read(path), ("Gate", "Command", "Run at", "Mandatory", "Probe", "Needs", "Side effects",
                                    "Owner")))
    before = read(path)
    council(repo, "run", "open", "council-init")
    council(repo, "gate", "probe-scripts-test-sh", "--", "bash scripts/test.sh")
    code, out, err = council(repo, "init", "scaffold")
    check("init scaffold on a quick config whose Gates header names no Checked column: the config is left whole, "
          "and the output names the column and the next step",
          code == 0 and read(path) == before and "names no Checked column" in out
          and "then run council init scaffold again" in out and "Updated " not in out, out + err)


@part("book")
def book_pages(tmp):
    """The project's book (D52): council book prints where its four pages are — a project's own file named under the
    config's ## Book, else the default under the council home, the decisions log the memory file — and whether each
    is there yet; it refuses with no config, and any other word, naming its usage."""
    bare = new_repo(tmp, "book-bare")
    code, out, err = council(bare, "book")
    check("book: with no config, the usual no-setup refusal", code == 2 and "no council.config.md" in err
          and "council init scaffold --quick" in err, out + err)
    repo = setup_repo(tmp, "book", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    home = slash(os.path.join(repo, ".council"))
    cfg = read(os.path.join(repo, ".council", "council.config.md"))
    check("book: a quick setup's config names the four pages' default places under ## Book",
          "## Book\n- design: .council/design.md\n- stack: .council/stack.md\n- decisions: memory\n"
          "- known problems: .council/known-problems.md\n" in cfg, cfg)
    code, out, err = council(repo, "book")
    lines = out.splitlines()
    check("book: each page's path under the home, not written yet, the decisions log the memory file, no watch "
          "list named yet, and who reads the first three",
          code == 0 and len(lines) == 6 and lines[0].startswith("design: %s/design.md — not written yet" % home)
          and lines[1].startswith("stack: %s/stack.md — not written yet" % home)
          and lines[2] == "decisions: %s/conventions.md (the memory file: its ## Decisions (D) section)" % home
          and lines[3].startswith("known problems: %s/known-problems.md — none yet" % home)
          and lines[4].startswith("watch lists: none named on the stack page (references/watch-lists.md")
          and lines[5].startswith("Read first: design, stack, decisions — every agent"), out + err)
    write(os.path.join(repo, "docs", "architecture.md"), "# Architecture\n")
    write(os.path.join(repo, ".council", "council.config.md"), cfg.replace(
        "- design: .council/design.md", "- design: docs/architecture.md (adopted)", 1))
    code, out, err = council(repo, "book")
    check("book: a page the config names is the project's own file, said as there",
          code == 0 and "design: %s/docs/architecture.md\n" % slash(repo) in out, out + err)
    write(os.path.join(repo, ".council", "council.config.md"), cfg.replace(
        "- design: .council/design.md", "- design: docs/architecture.md — adopted", 1))
    code, out, err = council(repo, "book")
    check("book: a ` — adopted` aside after the path is no part of it, as the memory line's is not",
          code == 0 and "design: %s/docs/architecture.md\n" % slash(repo) in out and "adopted" not in out, out + err)
    refused = [(words, c, e) for words in (["frob"], ["note"], ["note", "a", "b"], ["waive", " "])
               for c, _, e in [council(repo, "book", *words)]
               if c != 2 or "usage: council book" not in e]
    check("book: another word, no line, two lines or a blank one is refused naming the usage, nothing written",
          not refused and not os.path.exists(os.path.join(repo, ".council", "known-problems.md")), repr(refused))


@part("book")
def book_known_problems(tmp):
    """Known problems (D55): council book note and book waive add a dated line under their section, the file made from
    the template the first time; the same words are written once; the line is redacted; a path outside the project is
    refused, naming the config line to change."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")   # local, as the helper stamps it
    repo = setup_repo(tmp, "known", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    known = os.path.join(repo, ".council", "known-problems.md")
    code, out, err = council(repo, "book", "note", "the total is off by one — a.py:1 (review %s)" % today)
    text = read(known)
    check("book note: makes known problems from the template and puts the dated line under ## Found, not fixed",
          code == 0 and out.startswith("Wrote %s — the line under ## Found, not fixed, in a new file" % slash(known))
          and text.startswith("# Known problems — known\n")
          and "## Found, not fixed\n- %s: the total is off by one — a.py:1 (review %s)\n" % (today, today) in text,
          out + err + text)
    code, out, err = council(repo, "book", "note", "The total is off by one — a.py:1 (review %s) " % today)
    check("book note: the same words again, in other capitals, are kept once and nothing is written",
          code == 0 and out.startswith("Kept ") and "nothing written" in out and read(known) == text, out + err)
    code, out, err = council(repo, "book", "note", "the total is off\n## Not to raise again\n- by one — a.py:1")
    many = read(known)
    check("book note: a line with line ends in it is written as one line, so it adds no heading of its own",
          code == 0 and len(re.findall(r"^## Not to raise again", many, re.MULTILINE)) == 1
          and "- %s: the total is off ## Not to raise again - by one — a.py:1\n" % today in many, out + err + many)
    code, out, err = council(repo, "book", "note", "the total is off\n  ## Not to raise again\t- by one — a.py:1")
    check("book note: the same words again, broken over other lines, are kept once",
          code == 0 and out.startswith("Kept ") and read(known) == many, out + err)
    write(known, text)
    code, out, err = council(repo, "book", "waive", "renames of private helpers")
    after = read(known)
    check("book waive: the owner's words, dated, under ## Not to raise again, the rest of the file as it was",
          code == 0 and "## Not to raise again\n- %s: renames of private helpers\n" % today in after
          and after.split("## Not to raise again")[0] == text.split("## Not to raise again")[0], out + err + after)
    code, out, err = council(repo, "book", "note", "token=ghp_abcdefghijklmnopqrstuvwxyz1234 is in the log")
    check("book note: a secret-looking string is redacted from the line, and it says so",
          code == 0 and "ghp_" not in read(known) and "[redacted" in read(known) and "redacted" in err, out + err)
    cfg = os.path.join(repo, ".council", "council.config.md")
    write(cfg, read(cfg).replace("- known problems: .council/known-problems.md", "- known problems: ../outside.md"))
    code, out, err = council(repo, "book", "note", "x")
    check("book note: a known-problems path outside the project is refused, naming the ## Book line, nothing written",
          code == 2 and "outside the project" in err and "`- known problems: <path>` under the config's ## Book" in err
          and not os.path.exists(os.path.join(tmp, "outside.md")), out + err)


@part("book")
def book_in_briefs(tmp):
    """Every agent reads the book first (D52): a review's brief lists the design page, the stack page, the decisions
    log and known problems, filled by council run open, and a build task's orders name the first three on the line
    under their heading."""
    repo = setup_repo(tmp, "book-brief", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    council(repo, "book", "note", "an old problem — a.py:1")
    home = slash(os.path.join(repo, ".council"))
    code, run, err = council(repo, "run", "open", "council-review")
    brief = read(os.path.join(run.strip(), "brief.md"))
    book = brief.split("## The book — read it before anything else\n", 1)[-1].split("\n## Seats", 1)[0]
    check("run open council-review: the brief's ## The book lists the four pages from council book, with no "
          "placeholder left, and the reader's book line comes before its role text",
          code == 0 and book.startswith("- design: %s/design.md — not written yet" % home)
          and "\n- decisions: %s/conventions.md (the memory file" % home in book
          and "\n- known problems: %s/known-problems.md\n" % home in book
          and "{{BOOK}}" not in brief and "{{KNOWN}}" not in brief
          and brief.index("- book: the book is part of the change's record") < brief.index("- role:"), brief[:2500])
    council(repo, "run", "close", "--status", "abandoned")
    repo, run = pack_run(tmp, "book-pack")
    code, out, err = council(repo, "context", "build", "task-1")
    second = out.split("\n")[1] if "\n" in out else ""
    check("context build: the line under the heading names the book's design page, stack page and decisions log, "
          "a page not written yet as (none yet)",
          code == 0 and second == "Read first, before anything else — the book: design (none yet) · stack (none yet) "
          "· decisions %s/conventions.md" % slash(os.path.join(repo, ".council")), out[:600] + err)


@part("book")
def book_watch_lists(tmp):
    """The stack page's watch lists (D73): council book prints each row's lists with the path an agent opens — a
    shipped list by its name, a project's own page by its path, one not there said so, `—` and a placeholder naming
    none — and a review's and a design's brief carry the `watch lists:` line for the Chair to fill, reference only."""
    repo = setup_repo(tmp, "book-watch", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    write(os.path.join(repo, ".council", "refs", "godot.md"), "# Godot frame loop\n")
    write(os.path.join(repo, ".council", "stack.md"),
          "# Stack — x\n\n| Kind | What | Reason | Since | Watch lists |\n|---|---|---|---|---|\n"
          "| language | Python 3.12 | not recorded | before setup | refactoring, `quality-testing` |\n"
          "| library | SQLite | one host | before setup | quality-postgres, quality-postgres |\n"
          "| engine | Godot 4 | the team knows it | 2026-11-01 | .council/refs/godot.md, .council/refs/gone.md |\n"
          "| tool | ruff | fast | before setup | — |\n"
          "| <kind> | <name> | <why> | <date> | <zero or more> |\n\nNotes after the table.\n")
    code, out, err = council(repo, "book")
    plugin = slash(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    lines = [line for line in out.splitlines() if line.startswith("watch lists: ")]
    project = slash(repo)
    check("book: each stack row's watch lists with their paths, a list once, a project page by its path, one not "
          "there said so, a row naming none left out",
          code == 0 and lines == [
              "watch lists: Python 3.12 — refactoring (%s/references/refactoring.md), quality-testing "
              "(%s/references/quality-testing.md)" % (plugin, plugin),
              "watch lists: SQLite — quality-postgres (%s/references/quality-postgres.md)" % plugin,
              "watch lists: Godot 4 — .council/refs/godot.md (%s/.council/refs/godot.md), .council/refs/gone.md "
              "(%s/.council/refs/gone.md, not found)" % (project, project)]
          and out.splitlines()[-1].startswith("Read first: "), out + err)
    for mode, label in (("council-review", "review"), ("council-plan", "design")):
        code, run, err = council(repo, "run", "open", mode)
        brief = read(os.path.join(run.strip(), "brief.md"))
        line = line_of(brief, "- watch lists: ")
        check("run open %s: the %s brief's book section carries the watch lists line for the Chair, two at most for "
              "a seat, reference only" % (mode, label),
              code == 0 and line.startswith("- watch lists: <the watch lists of the stack rows the work touches")
              and "two at most for a seat" in line and "never a list to fill" in line
              and "nothing is reported because a list mentions it" in line
              and brief.index("- watch lists: ") < brief.index("## Seats"), brief[:2000] + err)
        council(repo, "run", "close", "--status", "abandoned")


@part("book")
def book_in_doctor(tmp):
    """council doctor reports the book (D52) through its reader, each finding a WARN with its next step and paths from
    the project's folder: no design or stack page yet, a page ## Book names that isn't there, a design or stack page
    past book.md's size, and a config with no ## Book section; a book in order says nothing, and decisions and known problems may wait to be written."""
    def finding(out, text):          # a WARN line holding text, with the Fix line under it
        lines = out.splitlines()
        at = next((i for i, line in enumerate(lines) if line.startswith("WARN") and text in line), None)
        return "" if at is None else lines[at] + "\n" + (lines[at + 1] if at + 1 < len(lines) else "")

    repo = setup_repo(tmp, "book-doctor", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    cfg_path = os.path.join(repo, ".council", "council.config.md")
    cfg = read(cfg_path)
    code, out, err = council(repo, "doctor")
    design, stack = finding(out, "no design page yet"), finding(out, "no stack page yet")
    check("doctor: no design page and no stack page yet are WARNs naming the place, why every agent needs it and a "
          "council-init refresh; decisions and known problems not written yet say nothing",
          code == 0 and "(.council/design.md)" in design and "the one way each job is done" in design
          and "(.council/stack.md)" in stack and "council-init refresh" in design and "council-init refresh" in stack
          and "decisions log" not in out and "known-problems" not in out, out + err)
    write(os.path.join(repo, ".council", "design.md"), "# Design\n" + "- a line\n" * 119)
    write(os.path.join(repo, ".council", "stack.md"), "# Stack\n" + "- a row\n" * 59)
    code, out, err = council(repo, "doctor")
    check("doctor: a book whose design page and stack page are there and within their size says nothing of it",
          code == 0 and "design page" not in out and "stack page" not in out and "## Book" not in out
          and out.count("Fix:") == out.count("ERROR") + out.count("WARN "), out + err)
    write(os.path.join(repo, ".council", "design.md"), "# Design\n" + "- a line\n" * 120)
    write(os.path.join(repo, ".council", "stack.md"), "# Stack\n" + "- a row\n" * 60)
    code, out, err = council(repo, "doctor")
    design, stack = finding(out, "the design page"), finding(out, "the stack page")
    check("doctor: a design page past 120 lines and a stack page past 60 are WARNs, cut by book.md's rules as "
          "numbered lines put to the owner",
          code == 0 and "is 121 lines, past its 120" in design and "is 61 lines, past its 60" in stack
          and "numbered lines" in design and "What earns a line" in stack, out + err)
    write(os.path.join(repo, "docs", "architecture.md"), "# Architecture\n" + "- a line\n" * 100)
    write(cfg_path, cfg.replace("- design: .council/design.md", "- design: docs/architecture.md", 1)
          .replace("- stack: .council/stack.md", "- stack: docs/architecture.md (adopted)", 1))
    code, out, err = council(repo, "doctor")
    check("doctor: one page named for both design and stack is held to the design page's size, not the stack's",
          code == 0 and "past its" not in out and "design page" not in out and "stack page" not in out, out + err)
    write(cfg_path, cfg.replace("- design: .council/design.md", "- design: docs/gone.md", 1)
          .replace("- decisions: memory", "- decisions: docs/adr", 1)
          .replace("- known problems: .council/known-problems.md", "- known problems: KNOWN_ISSUES.md", 1))
    code, out, err = council(repo, "doctor")
    design, log, known = finding(out, "as the design page"), finding(out, "decisions log"), finding(out, "known-")
    check("doctor: a page ## Book names at the project's own place that isn't there is a WARN naming it, with where "
          "to point the line and what to do if the project has none",
          code == 0 and "names docs/gone.md as the design page, and it doesn't exist" in design
          and "point `- design:` under ## Book at it" in design and "council-init refresh" in design
          and "names docs/adr as the decisions log" in log and "## Decisions (D)" in log
          and "names KNOWN_ISSUES.md as the known-problems page" in known and "next council book note" in known
          and "starts .council/known-problems.md" in known, out + err)
    write(cfg_path, re.sub(r"## Book\n(?:[^#\n].*\n|\n)*", "", cfg, count=1))
    os.remove(os.path.join(repo, ".council", "stack.md"))
    code, out, err = council(repo, "doctor")
    old = finding(out, "no ## Book section")
    check("doctor: a config with no ## Book section (set up before the book) is one WARN naming the pages not "
          "written yet and a council-init refresh",
          code == 0 and "## Book" not in read(cfg_path) and "under .council; not written yet: stack" in old
          and "Fix: run a council-init refresh" in old and "no stack page yet" not in out, out + err)



@part("book")
def book_standing_rulings(tmp):
    """A long decisions log read by its top section (D86): a log of the project's own with a ## Standing rulings
    section is named on council book's decisions line and in a review's brief as read by that section only, a new
    ruling going under it; council doctor warns on an own log past 25 KB with no such section, and not once it has
    one."""
    def finding(out, text):
        lines = out.splitlines()
        at = next((i for i, line in enumerate(lines) if line.startswith("WARN") and text in line), None)
        return "" if at is None else lines[at] + "\n" + (lines[at + 1] if at + 1 < len(lines) else "")

    repo = setup_repo(tmp, "book-standing", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    cfg = os.path.join(repo, ".council", "council.config.md")
    write(cfg, read(cfg).replace("- decisions: memory", "- decisions: docs/decisions.md", 1))
    log = os.path.join(repo, "docs", "decisions.md")
    history = "".join("- %d. an idea tried and dropped, with its reason written out in full, as a log keeps it\n" % n
                      for n in range(400))
    write(log, "# Decisions\n\n## History\n" + history)
    code, out, err = council(repo, "doctor")
    said = finding(out, "the decisions log")
    check("doctor: an own decisions log past 25 KB with no ## Standing rulings section is a WARN naming it, its size "
          "and the heading to add at its top",
          code == 0 and "(docs/decisions.md) is 3" in said and "no ## Standing rulings section" in said
          and "`## Standing rulings` heading at its top" in said, out + err)
    code, out, err = council(repo, "book")
    check("book: an own log with no such section is named by its path alone",
          code == 0 and "decisions: %s/docs/decisions.md\n" % slash(repo) in out, out + err)
    write(log, "# Decisions\n\n## Standing rulings\n- 2026-12-19: one log per project\n\n## History\n" + history)
    code, out, err = council(repo, "book")
    check("book: an own log with a ## Standing rulings section is read by it only, a new ruling going under it",
          code == 0 and "decisions: %s/docs/decisions.md (its ## Standing rulings section only: the history below it "
          "is read when a task needs it; a new ruling goes under that heading)\n" % slash(repo) in out, out + err)
    code, out, err = council(repo, "doctor")
    check("doctor: with the section, nothing is said of the decisions log",
          code == 0 and "the decisions log" not in out, out + err)
    code, run, err = council(repo, "run", "open", "council-review")
    brief = read(os.path.join(run.strip(), "brief.md"))
    check("run open council-review: the brief's ## The book names the decisions log with its section",
          code == 0 and "\n- decisions: %s/docs/decisions.md (its ## Standing rulings section only" % slash(repo)
          in brief, brief[:2500])
    council(repo, "run", "close", "--status", "abandoned")


@part("book")
def book_rulings_note_in_doctor(tmp):
    """A design ruling the owner gave in chat, outside a run, was forgotten and argued again. council-init's note in
    CLAUDE.md now tells every session to add such a ruling to the decisions log at once; council doctor names a note
    written before that line (team sharing), and says nothing of a note that carries it or of no note at all."""
    def finding(out, text):
        lines = out.splitlines()
        at = next((i for i, line in enumerate(lines) if line.startswith("WARN") and text in line), None)
        return "" if at is None else lines[at] + "\n" + (lines[at + 1] if at + 1 < len(lines) else "")

    repo = setup_repo(tmp, "rulings-note", {"a.py": "1\n"})
    council(repo, "init", "scaffold", "--quick")
    cfg = os.path.join(repo, ".council", "council.config.md")
    write(cfg, read(cfg).replace("- sharing: just me", "- sharing: team"))     # a quick setup keeps it to you
    code, out, err = council(repo, "doctor")
    check("doctor: no Small Council note at all says nothing of the rulings line", "is an older one" not in out,
          out + err)
    old = "<!-- small-council:begin -->\n## Small Council\nThis repo uses the Small Council.\n<!-- small-council:end -->\n"
    write(os.path.join(repo, "CLAUDE.md"), "# Project\n\n" + old + "\nAfter the note: our decisions log lives here.\n")
    code, out, err = council(repo, "doctor")
    said = finding(out, "is an older one")
    check("doctor: an older note (no rulings line inside it, whatever the file says outside it) is a WARN naming the "
          "file and a council-init refresh",
          code == 0 and "CLAUDE.md" in said and "decisions log" in said and "council-init refresh" in said, out + err)
    page = read(os.path.join(ROOT, "skills", "council-init", "SKILL.md"))
    block = page[page.index("<!-- small-council:begin -->"):page.index("<!-- small-council:end -->")]
    note = "\n".join(line.strip() for line in block.splitlines()) + "\n<!-- small-council:end -->\n"
    write(os.path.join(repo, "CLAUDE.md"), "# Project\n\n" + note.replace("`<its path>`", "`.council/conventions.md`"))
    code, out, err = council(repo, "doctor")
    check("doctor: the note council-init writes today carries the rulings line, so doctor says nothing of it",
          code == 0 and "is an older one" not in out, out + err)


@part("build")
def build_opens_with_the_pair(tmp):
    """A build's check at the end (D56): council run open council-implement writes its plan with the reader and the
    runner fixed and its estimate left to the Chair, and its brief from the review's template, the role texts word for
    word, with build-brief.md's two blocks in place; a review's brief carries neither block, nor a placeholder."""
    repo = small_council_repo(tmp, "build-pair", "")
    code, run, err = council(repo, "run", "open", "council-review")
    review_brief = read(os.path.join(run.strip(), "brief.md"))
    council(repo, "run", "close", "--status", "abandoned")
    code, run, err = council(repo, "run", "open", "council-implement")
    run = run.strip()
    brief, plan = read(os.path.join(run, "brief.md")), read(os.path.join(run, "run-plan.tsv"))
    roles = list(re.findall(r"(?m)^> .*(?:\n> .*)*", review_brief))
    check("run open council-implement: the plan selects the reader and the runner as workers, names no model for "
          "them, and leaves the estimate to the Chair",
          code == 0 and "seat\treader\tdisposition\tselected" in plan and "seat\trunner\trole\tworker" in plan
          and "estimated-tokens\t<pending>" in plan and "seat\treader\tmodel" not in plan
          and "# seat\ttask-1\tdisposition\tselected" in plan, plan[:1500] + err)
    check("run open council-implement: the plan it writes tells the Chair what one builder is quoted at, the config's "
          "builder= figure and 500000 without one, never the old 80k (issue 44)",
          "builder= figure (500000 without one" in plan and "500000 for the pair" in plan, plan[:900])
    check("run open council-implement: the brief is the review's, both role texts word for word, with the build's "
          "section and the runner's break-on-purpose line; a review's brief has neither and no {{…}} is left",
          len(roles) == 2 and all(r in brief for r in roles)
          and "## This change is a build" in brief and "break that behaviour on purpose" in brief
          and brief.index("break that behaviour on purpose") > brief.index("### runner")
          and "## This change is a build" not in review_brief and "on purpose" not in review_brief
          and "{{" not in brief and "{{" not in review_brief and "\n\n\n" not in review_brief,
          brief[:3000])
    write(os.path.join(run, "run-plan.tsv"), plan.replace("estimated-tokens\t<pending>", "estimated-tokens\t1000000")
          .replace("# seat\ttask-1\t", "seat\ttask-1\t").replace("# context\ttask-1\t", "context\ttask-1\t")
          .replace("# budget\ttask-1\t", "budget\ttask-1\t"))     # one builder at the 500k default, and the pair
    cfg = os.path.join(repo, ".council", "council.config.md")
    write(cfg, read(cfg) + "\n## Run preferences\n- models: builder=sonnet, verifier=sonnet\n")
    code, out, err = council(repo, "run", "plan", "check")
    check("run plan check: a build's plan with its task row and the pair passes, the pair not counted as builders a "
          "sonnet verifier would be weaker than (D51, D56)", code == 0 and "plan: valid · squad" in out, out + err)


@part("build")
def build_light_closes_on_its_path(tmp):
    """A Light build (D83): /council's smallest depth is a Solo build (D42) with the reader's and the runner's rows
    skipped, as references/run/light-build.md says — the Chair builds its one or two tasks itself from <run>/tasks.md,
    with a before-and-after pair, the checks after each, and checks each part of the owner's request itself into
    verify-self.md. Its plan passes as solo with no agent (and is refused while the pair is still selected); the
    round saves with no build seat; council check finds the proof; the run closes complete with no warning, the audit
    failing nothing for the seats it never started, and no builder pace is measured from a build with no builder."""
    repo = small_council_repo(tmp, "light", "| unit | `test -f a.txt && echo '1 passed'` | grounding, verify | yes "
                                             "| ok | `true` | none | - |\n")
    code, run, err = council(repo, "run", "open", "council-implement")
    run = run.strip().splitlines()[-1]
    plan = read(os.path.join(run, "run-plan.tsv"))
    solo = plan.replace("size\tsquad\t", "size\tsolo\t").replace("estimated-tokens\t<pending>",
                                                               "estimated-tokens\t150000")
    write(os.path.join(run, "run-plan.tsv"), solo)
    kcode, kout, kerr = council(repo, "run", "plan", "check")
    light = "".join(line for line in solo.splitlines(True) if not re.match(r"(context|budget)\t(reader|runner)\t", line))
    light = re.sub(r"(?m)^(seat\t(?:reader|runner)\tdisposition\t)selected\t.*$",
                   r"\1skipped\tLight: the main session checks each part itself (D83)", light)
    write(os.path.join(run, "run-plan.tsv"), light)
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run plan check: a Light build's plan — solo, the reader and the runner skipped, no task rows — is valid with "
          "no agent; while the pair is still selected a solo plan is refused (D83)",
          code == 0 and kcode == 1 and "Solo must not select delegated agents" in kout + kerr and pcode == 0
          and "plan: valid · solo · 1 selected, 2 skipped · 0 agent run(s)" in pout, kout + kerr + pout + perr)
    write(os.path.join(run, "ask.md"), "# Ask — greeting\nsource: said at the time (/council)\n\n## In your words\n"
          "make the greeting say hello\n")
    write(os.path.join(run, "tasks.md"), "# Tasks\n\n## Task Sequence\n### 1. Greeting\n| | |\n|---|---|\n"
          "| **Depends on** | — |\n| **Serves** | \"make the greeting say hello\" |\n| **Owner** | `a.txt` |\n"
          "| **Touches** | `a.txt` |\n| **Done when** | The greeting says hello. |\n")
    council(repo, "state", "phase=prepare")
    council(repo, "gate", "--all")
    building(repo, "state", "phase=build", "baseline=unit: pass")
    council(repo, "gate", "before-1", "--", "grep -q hello a.txt")
    write(os.path.join(repo, "a.txt"), "hello\n")
    council(repo, "gate", "after-1", "--", "grep -q hello a.txt")
    write(os.path.join(run, "report-1.md"), "Cause: none\nOwner: a.txt\nRemoved: none\nAssumed: nothing\n")
    scode, sout, serr = council(repo, "patch", "save", "1")
    council(repo, "gate", "--all")
    check("patch save: the Chair's own round in a Light build saves with no build seat (D42, D83)",
          scode == 0 and "task 1 round 1 saved" in sout, sout + serr)
    council(repo, "state", "phase=challenge")
    write(os.path.join(run, "verify-self.md"), "# Self-check\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | make the greeting say hello | MET | a.txt:1; grep -q hello a.txt exit 0 |\n")
    council(repo, "seat", "chair", "done", "agents=0")
    council(repo, "state", "phase=deliver")
    ccode, cout, cerr = council(repo, "check")
    council(repo, "ask", "save")
    log = ".council/logs/2026-12-08-greeting.md"
    write(os.path.join(repo, log), "# Council Implementation Log — greeting\nRun: %s\n\n## Your request\n"
          "| Part | You asked | Verdict | How it was shown |\n|---|---|---|---|\n| 1 | \"make the greeting say hello\" "
          "| MET | grep -q hello a.txt |\n\n## Shortcuts and concessions\nnone\n" % os.path.basename(run))
    council(repo, "state", "phase=learn", "deliverable=" + log)
    code, out, err = council(repo, "run", "close")
    audit = read(os.path.join(run, "audit.md"))
    closed = [e for e in events(run) if e[3] == "run.closed"]
    check("council check: a Light build's task is proved by its own before-and-after pair, with no runner (D83)",
          ccode == 0 and "Checked by machine:" in cout and "no proof pair" not in cout, cout + cerr)
    check("run close: a Light build closes complete with no warning, the audit failing nothing for the reader and the "
          "runner it skipped, the Chair's own seat on record (D83)",
          code == 0 and "complete" in out and closed and "warnings=" not in closed[-1][6]
          and "\n0 failed," in audit and "Every seat on record: all 1 selected seat(s), the Chair's own included" in audit
          and "Stages: convene > prepare > build > challenge > deliver > learn" in audit, out + err + audit[:2000])
    check("run close: a Light build measures no builder pace — it had no builder — so the next quote is untouched (D81)",
          not os.path.isfile(os.path.join(repo, ".council", "build-pace.tsv"))
          and "- estimates:" not in read(os.path.join(repo, ".council", "council.config.md")), out + err)


@part("build")
def build_measures_its_pace(tmp):
    """Honest prices (D81): a build's complete close measures its builders — each task's tokens, every round on its
    seat summed, its minutes from each builder's start to its finish, and the model it ran on — adds them to the
    home's build-pace.tsv, and writes that model's pooled tasks to the config: the median as builder= on
    `- estimates:` (in place, the other roles and the owner's comment kept) and `- tasks take:`, each noted with the
    model and what a task could reach, saying one line. During the build, `council status` says how many tasks are
    finished and about how long is left (a NEEDS: stop is not finished, a blocked task is), the checks once at the end
    when the task minutes are measured (the builders run them inside), and the 25-minute default when the builders
    now run on another model. A fix build, a paused or abandoned close, or no figure writes nothing and says nothing."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")

    def build(name, config):
        repo = new_repo(tmp, name)
        write(os.path.join(repo, "a.txt"), "a\n")
        write(os.path.join(repo, ".council", "council.config.md"), config)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "init")
        return repo

    def opened(repo, sid, *state, model=""):
        run = council(repo, "run", "open", "council-implement", env=session(sid))[1].strip().splitlines()[-1]
        write_plan(run, selected=("task-1", "task-2", "task-3"), verification="self")
        if model:                                    # the plan's builder model, as the Chair writes it
            write(os.path.join(run, "run-plan.tsv"), read(os.path.join(run, "run-plan.tsv")) + "".join(
                "seat\ttask-%d\tmodel\t%s\tthe config's builder model\n" % (n, model) for n in (1, 2, 3)))
        council(repo, "state", "phase=prepare", *state)
        building(repo, "state", "phase=build")
        return run

    def builder(repo, run, task, agent, tokens=""):
        write(os.path.join(run, "report-%d.md" % task), "Cause: none\nOwner: x\nRemoved: none\nAssumed: none\n")
        council(repo, "seat", "task-%d" % task, "queued")
        council(repo, "seat", "task-%d" % task, "running", "agent=" + agent)
        council(repo, "seat", "task-%d" % task, "done", *(["tokens=" + tokens] if tokens else []))

    def retime(run, times):
        """Each seat's running and done events at the given minutes past 09:00, in order (seat.updated rows only)."""
        lines = read(os.path.join(run, "events.tsv")).splitlines()
        for at, line in enumerate(lines):
            c = line.split("\t")
            if len(c) == 7 and c[3] == "seat.updated" and times.get((c[4], c[5])):
                c[2] = "2026-12-08T%02d:%02d:00Z" % divmod(9 * 60 + times[(c[4], c[5])].pop(0), 60)
                lines[at] = "\t".join(c)
        write(os.path.join(run, "events.tsv"), "\n".join(lines) + "\n")

    def three_tasks(repo, run):
        builder(repo, run, 1, "p1", "200000")
        builder(repo, run, 2, "p2", "300000")
        builder(repo, run, 2, "p2b", "100000")                       # a second builder on task 2: its rounds summed
        builder(repo, run, 3, "p3")                                  # no usage report: no token figure
        retime(run, {("task-1", "running"): [0], ("task-1", "done"): [20], ("task-2", "running"): [30, 50],
                     ("task-2", "done"): [40, 64], ("task-3", "running"): [70], ("task-3", "done"): [100]})

    def builders(pace):
        """build-pace.tsv's builder rows (D81), not the whole runs' (D84)."""
        return [line for line in read(pace).splitlines()[1:] if line.split("\t")[6:7] == ["builder"]]

    def closed(repo):
        to_deliver(repo)
        council(repo, "state", "phase=learn")
        return council(repo, "run", "close")

    cfg = ("# Council config\n\n## Run preferences\n- agent cap: 10\n- estimates: builder=450k, verifier=80k # a guess\n"
           "- checks take: 5 min (measured 2026-01-01)\n- sharing: team\n\n## Gates\n")
    repo = build("pace", cfg)
    config_path, pace_path = os.path.join(repo, ".council", "council.config.md"), os.path.join(repo, ".council",
                                                                                               "build-pace.tsv")
    run = opened(repo, "sPace")
    code, out, err = council(repo, "status", "--line")
    check("status --line: a build at its tasks says none of three done and about how long is left — each task at the "
          "25-minute default plus the measured checks, and 15 for the pair",
          code == 0 and out.rstrip().endswith("· task 0 of 3 done · about 2 hours left"), out + err)
    builder(repo, run, 1, "p0", "200000")
    code, out, err = council(repo, "status", "--line")
    check("status --line: after a task, one of three done and the time left for the other two",
          code == 0 and out.rstrip().endswith("· task 1 of 3 done · about 75 min left"), out + err)
    council(repo, "seat", "task-2", "queued")
    council(repo, "seat", "task-2", "running", "agent=p0b")
    council(repo, "seat", "task-2", "done", "note=NEEDS: which colour?")
    code, out, err = council(repo, "status", "--line")
    check("status --line: a task stopped with a NEEDS: question is not done",
          code == 0 and out.rstrip().endswith("· task 1 of 3 done · about 75 min left"), out + err)
    council(repo, "seat", "task-3", "queued")
    council(repo, "seat", "task-3", "running", "agent=p0c")
    council(repo, "seat", "task-3", "blocked", "note=BLOCKED: the gate failed three times")
    write(config_path, cfg + "- notifications: off\n")
    code, line, err_l = council(repo, "status", "--line")
    code_t, text, err_t = council(repo, "status")
    check("status: a blocked task is finished; with notifications off --line says nothing, and the plain status's "
          "Build line still says the build's progress, which the Chair passes on after each task",
          code == 0 and line == "" and code_t == 0
          and "\nBuild: task 2 of 3 done · about 45 min left\n" in text, line + err_l + text + err_t)
    write(config_path, cfg)
    council(repo, "run", "close", "--status", "abandoned")
    check("run close --status abandoned: a build given up on writes no measured figure",
          read(config_path) == cfg and not os.path.exists(pace_path), read(config_path))

    run = opened(repo, "sPace2")
    three_tasks(repo, run)
    code, out, err = closed(repo)
    after = read(config_path)
    check("run close: a build's complete close writes the median builder (of 200k and task 2's two rounds, 300k + "
          "100k: 300k) in place of builder=, keeping verifier= and the owner's comment, and the median task minutes "
          "(20, 10 + 14, 30: 24) after `- checks take:`, each with the model (no plan row: inherit) and what a task "
          "could reach, and says one line",
          code == 0 and after == cfg.replace(
              "builder=450k, verifier=80k # a guess", "builder=300k, verifier=80k (builder measured %s on inherit, "
              "could reach 400k) # a guess" % today).replace(
              "(measured 2026-01-01)\n", "(measured 2026-01-01)\n- tasks take: 24 min (measured %s on inherit, could "
              "reach 30)\n" % today)
          and "council: the next build's quote uses about 300k tokens (could reach 400k) and 24 minutes a task on "
          "inherit, from 3 tasks" in out, out + err + after)
    check("run close: the build's tasks are kept in the home's build-pace.tsv, one row each, with the model",
          read(pace_path).splitlines() == ["date\trun\ttask\tmodel\ttokens\tminutes\tkind\tchair",
                                           "%s\t%s\ttask-1\tinherit\t200000\t20.0\tbuilder\t" % (today, os.path.basename(run)),
                                           "%s\t%s\ttask-2\tinherit\t400000\t24.0\tbuilder\t" % (today, os.path.basename(run)),
                                           "%s\t%s\ttask-3\tinherit\t\t30.0\tbuilder\t" % (today, os.path.basename(run))],
          read(pace_path))

    run = opened(repo, "sPace3")
    code, out, err = council(repo, "status", "--line")
    check("status --line: the next build's time left uses the measured task minutes, the checks once at the end "
          "(3 × 24 + 5 + 15)", code == 0 and out.rstrip().endswith("· task 0 of 3 done · about 1.5 hours left"),
          out + err)
    builder(repo, run, 1, "q1", "120000")
    code, out, err = council(repo, "status", "--line")
    check("status --line: measured, the checks are not counted again per task (2 × 24 + 5 + 15, not 2 × 29 + 15)",
          code == 0 and out.rstrip().endswith("· task 1 of 3 done · about 68 min left"), out + err)
    write(config_path, after + "- models: builder=opus\n")
    code, out, err = council(repo, "status", "--line")
    check("status --line: figures measured on another model than the config's builders now are not used: the "
          "25-minute default (2 × (25 + 5) + 15)",
          code == 0 and out.rstrip().endswith("· task 1 of 3 done · about 75 min left"), out + err)
    write(config_path, after)
    retime(run, {("task-1", "running"): [0], ("task-1", "done"): [12]})
    code, out, err = closed(repo)
    check("run close: a later build's figures are the pooled tasks' — tokens 200k, 400k and 120k: median 200k, "
          "could reach 400k; minutes 20, 24, 30 and 12: median 22 — replaced where they are, nothing else changed",
          code == 0 and read(config_path) == after.replace("builder=300k", "builder=200k").replace(
              "- tasks take: 24 min", "- tasks take: 22 min")
          and "about 200k tokens (could reach 400k) and 22 minutes a task on inherit, from 4 tasks" in out,
          out + err + read(config_path))

    write(config_path, read(config_path) + "- models: builder=opus\n")
    run = opened(repo, "sPace4", model="opus")
    builder(repo, run, 1, "r1", "150000")
    retime(run, {("task-1", "running"): [0], ("task-1", "done"): [18]})
    code, out, err = closed(repo)
    check("run close: a build on another model pools apart — its figures alone, noted with its model; the other "
          "model's rows kept in build-pace.tsv",
          code == 0 and "about 150k tokens (could reach 150k) and 18 minutes a task on opus, from 1 task" in out
          and "builder=150k, verifier=80k (builder measured %s on opus, could reach 150k) # a guess" % today
          in read(config_path) and "- tasks take: 18 min (measured %s on opus, could reach 18)" % today in read(config_path)
          and [line.split("\t")[3] for line in builders(pace_path)].count("inherit") == 4
          and builders(pace_path)[-1].split("\t")[2:5] == ["task-1", "opus", "150000"],
          out + err + read(config_path) + read(pace_path))
    last = read(pace_path).splitlines()[-1].split("\t")
    check("run close: a build's complete close also adds the whole run's row (D84) — every agent's tokens, its "
          "minutes, on the session's model, no Chair figure with no transcript — and says nothing of the Chair's "
          "share it did not measure",
          last[1:5] == [os.path.basename(run), "run", "inherit", "150000"] and last[6:] == ["implement", ""]
          and "Chair's own work" not in out, out + err + read(pace_path))

    fixing = build("pace-fix", cfg)
    run = opened(fixing, "sPaceFix", "input=.council/reviews/2026-12-08-review.md")
    three_tasks(fixing, run)
    code, out, err = closed(fixing)
    check("run close: a fix build (its input a review) writes no figure and no build-pace.tsv, and says nothing of "
          "the next quote", code == 0 and read(os.path.join(fixing, ".council", "council.config.md")) == cfg
          and not os.path.exists(os.path.join(fixing, ".council", "build-pace.tsv"))
          and "next build's quote" not in out + err, out + err)

    bare = build("pace-none", cfg)
    run = opened(bare, "sPaceNone")
    code, out, err = closed(bare)
    check("run close: a build with no builder figure on record writes nothing and says nothing of the next quote",
          code == 0 and read(os.path.join(bare, ".council", "council.config.md")) == cfg
          and "next build's quote" not in out + err, out + err)

    held = build("pace-paused", cfg)
    run = opened(held, "sPacePaused")
    three_tasks(held, run)
    code, out, err = council(held, "run", "close", "--status", "paused")
    check("run close --status paused: a paused build writes no measured figure and says nothing of it",
          code == 0 and read(os.path.join(held, ".council", "council.config.md")) == cfg
          and "next build's quote" not in out + err, out + err)


@part("lifecycle")
def runs_priced_from_their_history(tmp):
    """Honest prices for every kind of run (D84): `council run open` writes a review's, a plan's, a research run's, a
    health pass's and a post-game's estimate from the project's own runs of that kind on the session's model, else
    the kind's default, with the Chair's share in the total and on its own chair-tokens row (measured, else 30% of the
    agents'), and says the quote; a complete close adds the run's agents' tokens, its minutes and the Chair's own
    tokens to build-pace.tsv beside the builders' rows; figures on another model are not reused; a paused or abandoned
    close adds nothing; a build's open says the Chair's share it adds."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    repo = new_repo(tmp, "priced")
    write(os.path.join(repo, ".council", "council.config.md"), "# Council config\n")
    pace_path = os.path.join(repo, ".council", "build-pace.tsv")
    ccfg = os.path.join(tmp, "priced-config")

    def transcript(sid, model, size):
        """The session's transcript: one main-thread call on this model, its context this size, at this moment."""
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        write(os.path.join(ccfg, "projects", "eval-project", sid + ".jsonl"), json.dumps(
            {"type": "assistant", "timestamp": at, "sessionId": sid, "message": {
                "id": "m-" + sid + str(size), "model": model, "role": "assistant", "content": [],
                "usage": {"input_tokens": size, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}})
            + "\n")

    def opened(mode, sid):
        env = dict(session(sid), CLAUDE_CONFIG_DIR=ccfg)
        code, out, err = council(repo, "run", "open", mode, "--alongside", env=env)
        run = out.strip().splitlines()[-1] if out.strip() else ""
        return code, run, err, (read(os.path.join(run, "run-plan.tsv")) if run else "")

    def rows_of(plan):
        return [line for line in plan.splitlines() if "\testimated-tokens\t" in line or "chair-tokens\t" in line]

    want = {"council-review": ("650000", "150000"), "council-plan": ("325000", "75000"),
            "council-research": ("520000", "120000"), "council-health": ("325000", "75000"),
            "council-postgame": ("455000", "105000")}
    for mode, (total, share) in want.items():
        transcript("sPrice-" + mode[8:], "claude-opus-5-5", 1000)
        code, run, err, plan = opened(mode, "sPrice-" + mode[8:])
        pcode, pout, perr = council(repo, "run", "plan", "check", "--run", os.path.basename(run))
        check("run open %s: with no history, its plan holds the kind's default for the agents plus 30%% for the "
              "Chair (%s), the Chair's share on its own row, says the quote, and passes the plan check untouched"
              % (mode, total),
              code == 0 and pcode == 0 and "budget\trun\testimated-tokens\t%s\tthe agents " % total in plan
              and "budget\trun\tchair-tokens\t%s\tthe Chair's own share, 30%% of the agents'" % share in plan
              and "a default until this project's" in plan and "on opus are measured" in plan
              and "council: the quote for this " in err and "on its own line" in err, err + "\n".join(rows_of(plan))
              + pout + perr)
        council(repo, "run", "close", "--status", "abandoned", "--run", os.path.basename(run))
    check("run close --status abandoned: a run given up on adds nothing to the history", not os.path.exists(pace_path))

    transcript("sPriceOne", "claude-opus-5-5", 1000)
    code, run, err, plan = opened("council-review", "sPriceOne")
    name = os.path.basename(run)
    write_plan(run, selected=("chair", "reader", "runner"), verification="self", estimated_tokens=650000)
    for slug, agent, tokens in (("reader", "pa1", "300000"), ("runner", "pa2", "100000")):
        write(os.path.join(run, "seats", slug + ".md"), "# %s\n## Index\nnone\n" % slug)
        council(repo, "seat", slug, "running", "agent=" + agent, "--run", name)
        council(repo, "seat", slug, "done", "agent=" + agent, "tokens=" + tokens, "--run", name)
    council(repo, "run", "close", "--status", "paused", "--run", name, env={"CLAUDE_CONFIG_DIR": ccfg})
    check("run close --status paused: a paused run adds nothing to the history", not os.path.exists(pace_path))
    council(repo, "run", "resume", "--run", name, env=session("sPriceOne"))
    to_deliver(repo, "--run", name)
    transcript("sPriceOne", "claude-opus-5-5", 100000)                 # the Chair's context grew to 100k after the resume
    code, out, err = council(repo, "run", "close", "--run", name, env={"CLAUDE_CONFIG_DIR": ccfg})
    rows = read(pace_path).splitlines() if os.path.exists(pace_path) else []
    cells_ = rows[-1].split("\t") if rows else []
    check("run close: a review's complete close adds one row of its kind — its agents' 400k, its minutes and the "
          "Chair's own 100k, on the session's model (opus) — and says the next review's quote",
          code == 0 and rows[:1] == ["date\trun\ttask\tmodel\ttokens\tminutes\tkind\tchair"] and len(rows) == 2
          and cells_[:5] == [today, name, "run", "opus", "400000"] and cells_[6:] == ["review", "100000"]
          and re.fullmatch(r"[0-9]+\.[0-9]", cells_[5])
          and "council: the next review's quote: about 400k tokens for the agents (could reach 400k), the Chair's "
          "own work at 25% of the agents', and about " in out and "measured on 1 review on opus" in out,
          out + err + "\n".join(rows))

    transcript("sPriceTwo", "claude-opus-5-5", 1000)
    code, run, err, plan = opened("council-review", "sPriceTwo")
    check("run open review: the next review on the same model is quoted from the history — the agents' 400k and "
          "the Chair's measured 25% (100k) in a 500k total, its could-reach, the minutes and where it came from",
          code == 0 and "budget\trun\testimated-tokens\t500000\tthe agents 400k (could reach 400k), measured on 1 "
          "review on opus, plus the Chair's own share" in plan
          and "budget\trun\tchair-tokens\t100000\tthe Chair's own share, 25% of the agents'; agents" in plan
          and "the quote for this review: about 500k tokens — the agents about 400k (could reach 400k) and the "
          "Chair's own work about 100k (25% of the agents'), on its own line, and about " in err
          and "measured on 1 review on opus" in err, err + "\n".join(rows_of(plan)))
    council(repo, "run", "close", "--status", "abandoned", "--run", os.path.basename(run))
    transcript("sPriceSon", "claude-sonnet-4-6", 1000)
    code, run, err, plan = opened("council-review", "sPriceSon")
    check("run open review: a session on another model (sonnet) does not reuse opus's figures — the default, said so",
          code == 0 and "budget\trun\testimated-tokens\t650000\t" in plan
          and "a default until this project's reviews on sonnet are measured" in err, err + "\n".join(rows_of(plan)))
    council(repo, "run", "close", "--status", "abandoned", "--run", os.path.basename(run))
    code, run, err, plan = opened("council-plan", "sPriceTwo")
    check("run open plan: another kind of run is not quoted from the reviews' rows — a plan's own default",
          code == 0 and "budget\trun\testimated-tokens\t325000\t" in plan, err + "\n".join(rows_of(plan)))
    council(repo, "run", "close", "--status", "abandoned", "--run", os.path.basename(run))
    write(pace_path, read(pace_path) + "%s\told-build\trun\topus\t1000000\t90.0\timplement\t200000\n" % today)
    code, run, err, plan = opened("council-implement", "sPriceTwo")
    check("run open council-implement: a build's plan carries the Chair's measured share (20% of the builders' and "
          "the pair's tokens) on a chair-tokens row for the Chair to fill in, and says it",
          code == 0 and "# budget\trun\tchair-tokens\t<20% of the builders' and the pair's tokens>\tthe Chair's own "
          "share, measured on 1 build on opus: uncomment it and add it to estimated-tokens" in plan
          and "the Chair's own share of this build: 20% of the builders' and the pair's tokens, measured on 1 build "
          "on opus" in err, err + plan[:1600])
    council(repo, "run", "close", "--status", "abandoned", "--run", os.path.basename(run))


@part("build")
def builders_together_in_copies(tmp):
    """Builders at once (D82): tasks that neither depend on each other nor share a file build together, each in its own
    copy of the project, made outside the project; council tree names them; a seat beside another is refused, naming
    the reason and the next step, for a dependency, overlapping Touches (a folder over a file under it, an entry that
    is no path), the limit, and no copy; a copy's gates run in it; its round is saved from it and joined onto the code
    root by council patch apply, which drops the copy; a clash is refused with nothing changed; a close removes the
    copies left."""
    repo, run = parallel_build(tmp, "together")
    code, out, err = council(repo, "tree")
    check("tree: the tasks that may start together — ready, no dependency, no shared file — at the limit of 3, each "
          "in its own copy", code == 0 and "\nmay start together: task-1, task-2, task-4 · builders at once: 3 — each "
          "in its own copy: council copy make <task> before it is queued\n" in out, out + err)
    before = (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"), read(os.path.join(repo, "a.py")))
    code, out, err = council(repo, "copy", "make", "task-1")
    copy1 = copy_of(run, 1)
    ref1 = "refs/council/copy/%s/task-1" % os.path.basename(run)
    check("copy make: a seat's own copy of the project is a worktree under the temporary folder, outside the project, "
          "at a commit kept by its ref; nothing in the project moves", code == 0
          and out.startswith("copy: task-1's own copy of the project → ")
          and os.path.normcase(copy1).startswith(os.path.normcase(os.path.join(GIT_ENV["TMP"], "council-copies")))
          and copy1.endswith("task-1") and not os.path.normcase(copy1).startswith(os.path.normcase(repo))
          and read(os.path.join(copy1, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n"
          and git(repo, "rev-parse", "--verify", ref1) and before == (git(repo, "status", "--porcelain"), git(
              repo, "rev-parse", "HEAD"), read(os.path.join(repo, "a.py")))
          and "\ntask-1\t" in read(os.path.join(run, "copies.tsv")), out + err)
    council(repo, "copy", "make", "task-2")
    code, out, err = council(repo, "seat", "task-1", "queued")
    code2, out2, err2 = council(repo, "seat", "task-2", "queued")
    check("seat: two build seats, each with its copy, sharing no file and neither depending on the other, are queued "
          "together", code == 0 and code2 == 0, out + err + out2 + err2)
    code, out, err = council(repo, "cap", "check", "--session", "stogether", "Agent",
                             "type=small-council:council-builder", "seat=task-2", "file=report-2",
                             "run=" + os.path.basename(run))
    check("cap check: the agent gate lets task-2's builder out while task-1's is queued", code == 0 and not out,
          out + err)
    code, out, err = council(repo, "copy", "make", "task-3")
    check("copy make: no copy for a task whose dependency is not done yet, naming it", code == 2
          and "no copy made: task-3 depends on task 1, which is not done yet" in err
          and not copy_of(run, 3), out + err)
    code, out, err = council(repo, "seat", "task-3", "queued")
    check("seat: a task that depends on one queued is refused beside it, naming the join to wait for",
          code == 2 and "cannot start task-3 beside task-1 — one of the two tasks depends on the other" in err
          and "council patch apply 1" in err, out + err)
    council(repo, "copy", "make", "task-6")
    code, out, err = council(repo, "seat", "task-6", "queued")
    check("seat: a Touches entry that is no path ('one scenario') overlaps everything, and is refused beside another",
          code == 2 and "cannot start task-6 beside task-1 — their Touches overlap: an entry that is no path, so "
          "everything" in err, out + err)
    code, out, err = council(repo, "seat", "task-4", "queued")
    check("seat: a seat beside others with no copy of its own is refused, naming the command that makes one",
          code == 2 and "task-4 has no copy of its own yet" in err and "council copy make task-4, then queue it again"
          in err, out + err)
    council(repo, "copy", "make", "task-4")
    council(repo, "copy", "make", "task-5")
    code, out, err = council(repo, "seat", "task-4", "queued")
    code2, out2, err2 = council(repo, "seat", "task-5", "queued")
    check("seat: a third seat with its copy joins the wave; a fourth is refused over the limit, naming it",
          code == 0 and code2 == 2 and "cannot start task-5 — task-1, task-2, task-4 are queued or running, and the "
          "config's `- builders at once: 3` lets 3 build at once (D82)" in err2, out + err + out2 + err2)
    code, out, err = council(repo, "context", "build", "task-1")
    check("context build: a seat with a copy is told to work there, to run each gate in it with --seat, and what the "
          "tasks beside it touch, with the stop when an interface they use must change",
          code == 0 and "Code root: %s — task-1's own copy of the project (D82)" % slash(copy1) in out
          and "council gate <name> --seat task-1" in out
          and "Beside you: task-2 (Touches: `b.py`); task-4 (Touches: `game/tests`)" in out
          and "if an interface they use must change, stop with NEEDS: <what>" in out, out + err)

    both = council_together(repo, ("gate", "unit", "--seat", "task-1", "--", "sleep 2"),
                            ("gate", "unit", "--seat", "task-2", "--", "sleep 2"))
    check("gate: gates in two copies run one at a time by default — the second waits for the first, says so, and "
          "both pass, each with its outputs in its own place",
          [c for c, _ in both] == [0, 0] and sum("gates in builders' copies run one at a time" in e
                                                 for _, e in both) == 1
          and os.path.isfile(os.path.join(run, "gates", "task-1", "unit.json"))
          and os.path.isfile(os.path.join(run, "gates", "task-2", "unit.json"))
          and not os.path.isfile(os.path.join(run, "gates", "unit.json")), workers_detail(both))
    same = council_together(repo, ("gate", "slow", "--seat", "task-1", "--", "sleep 3"),
                            ("gate", "quick", "--seat", "task-1", "--", "sleep 3"))
    check("gate: two gates in one copy at once — one is refused, naming the copy",
          sorted(c for c, _ in same) == [0, 2] and any("checks are already running for this run in task-1's copy" in e
                                                       for _, e in same), workers_detail(same))
    code, out, err = council(repo, "gate", "--all", "--seat", "task-1")
    check("gate --all: refused for a seat with a copy — the Chair's set runs on the code root",
          code == 2 and "council gate <name> --seat task-1" in err, out + err)

    code, out, err = built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    saved = json.loads(read(os.path.join(run, "patches", "T1-1.json")) or "{}")
    check("patch save: a round in a copy is the copy's change from the commit it was made at; the code root is "
          "untouched", code == 0 and saved.get("copy") == "task-1" and saved.get("files") == ["a.py"]
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err)
    built_in_copy(repo, run, 2, "b.py", "first = 11\nsecond = 2\nthird = 3\n")
    code, out, err = council(repo, "patch", "apply", "1")
    check("patch apply: a round still building in its copy is not joined", code == 2 and "task-1 is still running in "
          "its copy" in err and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err)
    council(repo, "seat", "task-1", "done", "tokens=1000")
    council(repo, "seat", "task-2", "done", "tokens=1000")
    write(os.path.join(repo, "b.py"), "first = 99\nsecond = 2\nthird = 3\n")      # the same line, changed in the root
    code, out, err = council(repo, "patch", "apply", "2")
    check("patch apply: a round that clashes with the code root is refused, nothing changed, naming the rebuild",
          code == 2 and "can't be joined" in err and "they clash with it: b.py" in err
          and "council copy drop task-2, then council seat task-2 queued" in err
          and read(os.path.join(repo, "b.py")) == "first = 99\nsecond = 2\nthird = 3\n"
          and os.path.isdir(copy_of(run, 2)) and not os.path.isfile(os.path.join(run, "patches", "T2-1-joined.json")),
          out + err)
    write(os.path.join(repo, "b.py"), "first = 1\nsecond = 2\nthird = 3\n")
    write(os.path.join(repo, "a.py"), "first = 0\nsecond = 2\nthird = 3\n")      # another line of a.py: it merges
    code, out, err = council(repo, "patch", "apply", "1")
    check("patch apply: a finished copy's round is joined onto the code root by a three-way merge, recorded, and its "
          "copy and ref dropped", code == 0 and "task 1 round 1 joined onto the files" in out
          and read(os.path.join(repo, "a.py")) == "first = 0\nsecond = 2\nthird = 33\n"
          and os.path.isfile(os.path.join(run, "patches", "T1-1-joined.json")) and not os.path.isdir(copy1)
          and "\ntask-1\t" not in read(os.path.join(run, "copies.tsv"))
          and subprocess.run([GIT, "rev-parse", "--verify", "-q", ref1], cwd=repo, env=GIT_ENV).returncode != 0,
          out + err)
    council(repo, "patch", "apply", "2")
    write(os.path.join(repo, "a.py"), "first = 1\nsecond = 2\nthird = 33\n")      # the root's own edit undone
    council(repo, "seat", "task-4", "failed", "note=dispatch failed")
    code, out, err = council(repo, "seat", "task-3", "queued")
    check("seat: after the joins, a task in the code root that depends on a joined one starts, with no notice of "
          "files changed outside a round — a join is a round", code == 0 and "outside any round" not in err
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 33\n"
          and read(os.path.join(repo, "b.py")) == "first = 11\nsecond = 2\nthird = 3\n", out + err)
    council(repo, "seat", "task-3", "failed", "note=dispatch failed")

    copy4 = copy_of(run, 4)
    code, out, err = council(repo, "run", "close", "--status", "abandoned")
    left = git(repo, "worktree", "list", "--porcelain")
    check("run close: the copies left are removed with their refs", code == 0 and "removed 3 builder copies" in out
          and left.count("worktree ") == 1 and copy4 and not os.path.isdir(copy4)
          and git(repo, "for-each-ref", "refs/council/copy/") == "", out + err + left)


@part("build")
def builders_hold_and_stop_in_a_copy(tmp):
    """A builder in its own copy (D82): patch hold takes its edits off the copy, and patch apply --held puts them back
    there, never on the code root; a NEEDS: stop recorded on its seat holds what is left and drops the copy, so the task
    resumes in a fresh copy (or the code root), where --held puts the edits back."""
    repo, run = parallel_build(tmp, "held-copy", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    council(repo, "seat", "task-1", "running", "agent=b1")
    copy1 = copy_of(run, 1)
    write(os.path.join(copy1, "a.py"), "first = 1\nsecond = 2\nthird = HALF DONE\n")
    code, out, err = council(repo, "patch", "hold", "1")
    check("patch hold: a copy's unsaved edits are held from the copy, the code root untouched",
          code == 0 and read(os.path.join(copy1, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n"
          and os.path.isfile(os.path.join(run, "patches", "T1-held.patch"))
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err)
    code, out, err = council(repo, "patch", "apply", "1", "--held")
    check("patch apply --held: the held edits go back on the copy, never on the code root",
          code == 0 and read(os.path.join(copy1, "a.py")) == "first = 1\nsecond = 2\nthird = HALF DONE\n"
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n" and slash(copy1) in out, out + err)
    code, out, err = council(repo, "seat", "task-1", "done", "tokens=1000", "note=NEEDS: which name does it take?")
    check("seat done with NEEDS: in a copy: its edits in no round are held and the copy dropped, naming the fresh copy "
          "and --held", code == 0 and os.path.isfile(os.path.join(run, "patches", "T1-held.patch"))
          and not os.path.isdir(copy1) and not copy_of(run, 1)
          and "task-1 stopped in its own copy, so the copy is dropped" in err and "council copy make task-1" in err
          and "council patch apply 1 --held" in err
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err)
    code, out, err = council(repo, "copy", "make", "task-1")
    fresh = copy_of(run, 1)
    code2, out2, err2 = council(repo, "patch", "apply", "1", "--held")
    check("copy make, then apply --held: the task resumes in a fresh copy, its held edits put back there",
          code == 0 and code2 == 0 and read(os.path.join(fresh, "a.py")) == "first = 1\nsecond = 2\nthird = HALF DONE\n"
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err + out2 + err2)
    code, out, err = council(repo, "seat", "task-2", "done", "tokens=1000", "note=NEEDS: which cache owns it?")
    check("seat done with NEEDS: in a copy with no loose edits: the copy is dropped, nothing held",
          code == 0 and not copy_of(run, 2) and not os.path.isfile(os.path.join(run, "patches", "T2-held.patch"))
          and "task-2 stopped in its own copy, so the copy is dropped" in err, out + err)


@part("build")
def builders_stop_hook_in_a_copy(tmp):
    """The builder's stop (builder_stop) for a builder in its own copy (D82): a round saved there lets it stop, judged
    against the copy's files, not the code root's; with two builders running, a NEEDS: reply is judged for the
    replying builder's own seat, by its agent id or the seat its dispatch names."""
    repo, run = parallel_build(tmp, "stop-copy", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    code, out, err = built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    council(repo, "seat", "task-2", "running", "agent=b2")

    def stop(reply, **given):
        data = dict({"last_assistant_message": reply, "cwd": repo, "session_id": "sstop-copy"}, **given)
        done = subprocess.run([sys.executable, os.path.join(ROOT, "src", "council", "commands", "script.py"),
                               "builder_stop"], input=json.dumps(data), capture_output=True, text=True, cwd=repo,
                              env=GIT_ENV, encoding="utf-8", errors="replace")
        return done.returncode, done.stdout
    wrote = "Wrote %s/report-1.md — task 1, round 1 saved" % slash(run)
    code, said = stop(wrote, agent_id="b1")
    check("builder stop: a round saved in the builder's copy lets it stop — no false 'files changed after the round'",
          code == 0 and not said, said)
    write(os.path.join(copy_of(run, 1), "a.py"), "first = 1\nsecond = 2\nthird = 34\n")
    code, said = stop(wrote, agent_id="b1")
    check("builder stop: the copy's files changed after its round was saved — sent back to save again",
          code == 1 and "the files changed after task 1 round 1 was saved" in said, said)
    write(os.path.join(copy_of(run, 2), "b.py"), "first = 1\nsecond = 2\nthird = HALF\n")
    code, said = stop("NEEDS: which cache owns the key?", agent_id="b2")
    check("builder stop: with two builders running, a NEEDS: reply with edits in no round in its own copy is sent "
          "back to hold them, by its agent id", code == 1 and "council patch hold 2" in said and "b.py" in said, said)
    transcript = os.path.join(tmp, "stop-copy-agent.jsonl")
    write(transcript, json.dumps({"message": {"content": "Seat: task-2\nRun: %s\nStart: the task" % run}}) + "\n")
    code, said = stop("NEEDS: which cache owns the key?", agent_id="unknown", agent_transcript_path=transcript)
    check("builder stop: by the seat its dispatch names when the agent id is not on record",
          code == 1 and "council patch hold 2" in said, said)
    code, said = stop("NEEDS: which cache owns the key?")
    check("builder stop: two builders running and nothing that tells which replied — it lets the builder stop (D20)",
          code == 0 and not said, said)


@part("build")
def builders_repair_trail_in_copies(tmp):
    """A gate run in a builder's own copy (D82) is that task's repair record, read from the copy's own outputs and its
    own event: attempts count per copy, a pass in one copy never closes another's open trail, and the stop after
    three failures holds for that copy alone."""
    repo, run = parallel_build(tmp, "repair-copy", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
        council(repo, "seat", "task-%d" % n, "running", "agent=b%d" % n)
    said = []
    for seat, command in (("task-1", "echo boom; exit 1"), ("task-2", "echo boom; exit 1"), ("task-2", "echo ok"),
                          ("task-1", "echo boom; exit 1"), ("task-1", "echo boom; exit 1"),
                          ("task-1", "echo boom; exit 1"), ("task-2", "echo ok")):
        code, out, err = council(repo, "gate", "unit", "--seat", seat, "--", command)
        said.append((code, [line for line in (out + err).splitlines() if line.startswith("repair:")
                            or "is stopped" in line]))
    detail = repr(said)
    check("repair: a failure in a copy is an attempt on that copy's task, read from its own outputs",
          said[0][0] == 1 and any("repair: task T1 attempt 1 — failed" in line for line in said[0][1])
          and not any("not counted" in line for _, lines in said for line in lines), detail)
    check("repair: the other copy's failure and pass are its own trail — opened and closed under task 2",
          any("repair: task T2 attempt 1 — failed" in line for line in said[1][1])
          and any("repair: task T2 attempt 2 — passed" in line for line in said[2][1]), detail)
    check("repair: task 2's pass left task 1's trail open — its next failures count on to the stop",
          any("repair: task T1 attempt 2 — failed" in line for line in said[3][1])
          and any("repair: task T1 attempt 3 — failed" in line for line in said[4][1])
          and said[5][0] == 2 and any("gate unit is stopped" in line and "task T1" in line for line in said[5][1]),
          detail)
    check("repair: the stop on task 1's copy does not stop the gate in task 2's copy", said[6][0] == 0, detail)


@part("build")
def builders_second_round_in_a_copy(tmp):
    """A second round saved in the same copy (D82) — a fix before the join — holds the whole change from the commit the
    copy was made at, counts as a fix round, and joining it puts both rounds' work on the code root."""
    repo, run = parallel_build(tmp, "second-round", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    council(repo, "copy", "make", "task-1")
    council(repo, "seat", "task-1", "queued")
    built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    council(repo, "seat", "task-1", "done", "tokens=1000")
    council(repo, "seat", "task-1", "queued")
    code, out, err = built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 22\nthird = 33\n")
    check("patch save: a second round in the same copy with no cause is refused as a fix with no cause",
          code == 2 and "round 2 of task 1 is a fix: name its cause" in err, out + err)
    code, out, err = built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 22\nthird = 33\n",
                                   cause="the second line was left at 2 · state: OBSERVED")
    second = json.loads(read(os.path.join(run, "patches", "T1-2.json")) or "{}")
    check("patch save: the second round in the copy is saved from the copy", code == 0 and second.get("round") == 2
          and second.get("copy") == "task-1" and second.get("files") == ["a.py"], out + err)
    council(repo, "seat", "task-1", "done", "tokens=1000")
    code, out, err = council(repo, "patch", "apply", "1")
    check("patch apply: the copy's last round is joined, holding both rounds' work, and the copy dropped",
          code == 0 and "task 1 round 2 joined onto the files" in out
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 22\nthird = 33\n" and not copy_of(run, 1),
          out + err)


@part("build")
def builders_wait_for_the_join(tmp):
    """A task that depends on one built in a copy (D82) waits for its join: its seat and its copy are refused while
    that round is not on the code root, naming council patch apply; once joined, it starts. An edit made in the code
    root outside any round is never taken into a join's record: the next seat names it."""
    repo, run = parallel_build(tmp, "wait-join")
    council(repo, "copy", "make", "task-1")
    council(repo, "seat", "task-1", "queued")
    built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    council(repo, "seat", "task-1", "done", "tokens=1000")
    code, out, err = council(repo, "seat", "task-3", "queued")
    code2, out2, err2 = council(repo, "copy", "make", "task-3")
    check("seat and copy make: a task whose dependency is done in its copy but not joined is refused, naming the join",
          code == 2 and "it depends on task 1, built in its own copy but not joined onto the code root yet" in err
          and "council patch apply 1, then queue task-3" in err and code2 == 2
          and "council patch apply 1, then make its copy" in err2, out + err + out2 + err2)
    write(os.path.join(repo, "game", "tests", "x.py"), "STRAY EDIT\n")
    council(repo, "patch", "apply", "1")
    code, out, err = council(repo, "seat", "task-3", "queued")
    check("seat: once joined, the task starts in the code root — and the edit made there outside any round is named, "
          "not taken into the join", code == 0 and "outside any round" in err and "game/tests/x.py" in err
          and "council:   a.py" not in err, out + err)


@part("build")
def builders_close_keeps_copy_work(tmp):
    """A close never loses a builder's work in its copy (D82): complete is refused while a copy holds edits no round
    has or a round not joined, naming patch save and patch apply, nothing changed; abandoned holds the edits as a patch
    in the run, names the unjoined round's patch, and removes the copies."""
    repo, run = parallel_build(tmp, "close-copies", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    council(repo, "seat", "task-1", "running", "agent=b1")
    write(os.path.join(copy_of(run, 1), "a.py"), "first = 1\nsecond = 2\nthird = UNSAVED\n")
    built_in_copy(repo, run, 2, "b.py", "first = 1\nsecond = 2\nthird = 33\n")
    council(repo, "seat", "task-1", "failed", "note=its agent stopped")
    council(repo, "seat", "task-2", "done", "tokens=1000")
    copy1, copy2 = copy_of(run, 1), copy_of(run, 2)
    code, out, err = council(repo, "run", "close")
    state = read(os.path.join(run, "session-state.md"))
    check("run close: complete is refused while a copy holds unsaved edits or an unjoined round, naming each next step",
          code == 2 and "council patch save 1" in err and "round 1 saved and not joined (council patch apply 2)" in err
          and "status: in-progress" in state and os.path.isdir(copy1) and os.path.isdir(copy2), out + err)
    code, out, err = council(repo, "run", "close", "--status", "abandoned")
    held = read(os.path.join(run, "patches", "T1-held.patch"))
    check("run close --status abandoned: the copy's unsaved edits are held as a patch, the unjoined round named, the "
          "copies removed", code == 0 and "UNSAVED" in held and "T2-1.patch" in err
          and not os.path.isdir(copy1) and not os.path.isdir(copy2), out + err)


@part("build")
def builders_join_judges_written_files(tmp):
    """A join judges the files a copy's round wrote, not only its task's Touches (D82): a file outside them that
    another task of the wave names is a clash — refused, nothing changed — and a file outside them no other task
    names is joined; each is recorded as a copy.leaked event."""
    repo, run = parallel_build(tmp, "leak", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—"), (3, "`c.py`", "—")))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    write(os.path.join(copy_of(run, 1), "b.py"), "first = 1\nsecond = 2\nthird = LEAK\n")
    built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    council(repo, "seat", "task-1", "done", "tokens=1000")
    code, out, err = council(repo, "patch", "apply", "1")
    leaked = [row for row in events(run) if row[3] == "copy.leaked"]
    check("patch apply: a round that wrote a file another task of its wave names in Touches is refused as a clash",
          code == 2 and "they clash with it: b.py (task 2 names it in its Touches)" in err
          and "council copy drop task-1, then council seat task-1 queued" in err
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n"
          and leaked and leaked[-1][4:6] == ["task-1", "refused"] and "files=b.py" in leaked[-1][6], out + err)
    write(os.path.join(copy_of(run, 2), "notes.txt"), "a note\n")
    built_in_copy(repo, run, 2, "b.py", "first = 1\nsecond = 2\nthird = 22\n")
    council(repo, "seat", "task-2", "done", "tokens=1000")
    code, out, err = council(repo, "patch", "apply", "2")
    leaked = [row for row in events(run) if row[3] == "copy.leaked"]
    check("patch apply: a file outside its Touches that no other task names is joined, and the leak recorded",
          code == 0 and "it wrote outside its Touches: notes.txt (recorded)" in out
          and read(os.path.join(repo, "notes.txt")) == "a note\n"
          and leaked[-1][4:6] == ["task-2", "joined"] and "files=notes.txt" in leaked[-1][6], out + err)


@part("build")
def builders_take_back_a_joined_round(tmp):
    """A red after the wave is diagnosed by taking the joined rounds back last-first (D82): council patch revert takes
    a joined copy round off the code root, council patch apply joins it again; a copy's round never joined is refused
    by revert, nothing changed."""
    repo, run = parallel_build(tmp, "take-back", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—"), (3, "`c.py`", "—")))
    write(os.path.join(repo, "c.py"), "c = 1\n")
    for n in (1, 2, 3):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    built_in_copy(repo, run, 1, "a.py", "first = 1\nsecond = 2\nthird = 33\n")
    built_in_copy(repo, run, 2, "b.py", "first = 1\nsecond = 2\nthird = 22\n")
    built_in_copy(repo, run, 3, "c.py", "c = 3\n")
    for n in (1, 2, 3):
        council(repo, "seat", "task-%d" % n, "done", "tokens=1000")
    council(repo, "patch", "apply", "1")
    council(repo, "patch", "apply", "2")
    code, out, err = council(repo, "patch", "revert", "3")
    check("patch revert: a copy's round never joined is refused — nothing of it is on the code root",
          code == 2 and "never joined onto the code root" in err and read(os.path.join(repo, "c.py")) == "c = 1\n",
          out + err)
    code, out, err = council(repo, "patch", "revert", "2")
    code2, out2, err2 = council(repo, "patch", "revert", "1")
    check("patch revert: joined copy rounds come off the code root, last first",
          code == 0 and code2 == 0 and read(os.path.join(repo, "b.py")) == "first = 1\nsecond = 2\nthird = 3\n"
          and read(os.path.join(repo, "a.py")) == "first = 1\nsecond = 2\nthird = 3\n", out + err + out2 + err2)
    code, out, err = council(repo, "patch", "apply", "2")
    check("patch apply: a joined round taken off is joined again", code == 0 and "task 2 round 1 joined" in out
          and read(os.path.join(repo, "b.py")) == "first = 1\nsecond = 2\nthird = 22\n", out + err)


@part("build")
def builders_copies_run_the_checks(tmp):
    """A copy runs the checks as the code root does (D82): the ignored files .worktreeinclude names (else .env and
    .env.*) are brought in; the config's copy setup runs once in each new copy, its output kept, a failure refusing the
    copy; `- copy gates: together` lets gates in two copies run at once, with no wait."""
    repo, run = parallel_build(tmp, "copy-env", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    write(os.path.join(repo, ".gitignore"), ".council/runs/\n.env*\nsecrets/\n")
    write(os.path.join(repo, ".env"), "KEY=1\n")
    write(os.path.join(repo, ".env.test"), "KEY=2\n")
    write(os.path.join(repo, "secrets", "app.json"), "{}\n")
    code, out, err = council(repo, "copy", "make", "task-1")
    copy1 = copy_of(run, 1)
    check("copy make: with no .worktreeinclude, .env and .env.* are brought into the copy, said; nothing else ignored",
          code == 0 and read(os.path.join(copy1, ".env")) == "KEY=1\n" and read(os.path.join(copy1, ".env.test"))
          == "KEY=2\n" and not os.path.exists(os.path.join(copy1, "secrets")) and "brought in: .env" in out, out + err)
    council(repo, "copy", "drop", "task-1")
    write(os.path.join(repo, ".worktreeinclude"), "# what the checks need\nsecrets/*.json\n")
    config = os.path.join(repo, ".council", "council.config.md")
    write(config, read(config).replace("- agent cap: 30\n", "- agent cap: 30\n- copy setup: echo installed > "
                                       "secrets/setup-ran.txt\n- copy gates: together\n"))
    code, out, err = council(repo, "copy", "make", "task-1")
    copy1 = copy_of(run, 1)
    check("copy make: .worktreeinclude's globs are brought in, and the copy setup runs there once, its output kept",
          code == 0 and read(os.path.join(copy1, "secrets", "app.json")) == "{}\n"
          and not os.path.exists(os.path.join(copy1, ".env"))
          and read(os.path.join(copy1, "secrets", "setup-ran.txt")).strip() == "installed"
          and os.path.isfile(os.path.join(run, "gates", "task-1", "copy-setup.txt"))
          and not os.path.exists(os.path.join(repo, "secrets", "setup-ran.txt")), out + err)
    write(config, read(config).replace("echo installed > secrets/setup-ran.txt", "echo no network; exit 3"))
    code, out, err = council(repo, "copy", "make", "task-2")
    check("copy make: a setup that fails refuses the copy, naming its output, and leaves no copy behind",
          code == 2 and "the config's copy setup (`echo no network; exit 3`) failed (exit 3)" in err
          and "copy-setup.txt" in err and not copy_of(run, 2)
          and "no network" in read(os.path.join(run, "gates", "task-2", "copy-setup.txt"))
          and git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2, out + err)
    write(config, read(config).replace("- copy setup: echo no network; exit 3\n", ""))
    council(repo, "copy", "make", "task-2")
    for n in (1, 2):
        council(repo, "seat", "task-%d" % n, "queued")
        council(repo, "seat", "task-%d" % n, "running", "agent=b%d" % n)
    both = council_together(repo, ("gate", "unit", "--seat", "task-1", "--", "sleep 2"),
                            ("gate", "unit", "--seat", "task-2", "--", "sleep 2"))
    check("gate: under `- copy gates: together`, gates in two copies run at once — neither waits",
          [c for c, _ in both] == [0, 0] and not any("run one at a time" in e for _, e in both), workers_detail(both))


@part("build")
def builders_one_at_a_time(tmp):
    """`- builders at once: 1` is the build as before D82: no copy is made, a second seat is refused with the one-at-a-
    time words alone; a lone seat with no copy starts as before, and a folder entry overlaps a file under it."""
    repo, run = parallel_build(tmp, "one", builders="- builders at once: 1\n")
    code, out, err = council(repo, "copy", "make", "task-1")
    check("copy make: refused under builders at once: 1, naming the plain queue", code == 2
          and "`- builders at once: 1` builds one task at a time in the code root" in err
          and not os.path.isdir(os.path.join(run, "scratch")), out + err)
    council(repo, "seat", "task-1", "queued")
    code, out, err = council(repo, "seat", "task-2", "queued")
    check("seat: one builder at a time, in the words before D82 and nothing more",
          code == 2 and "cannot start task-2 — task-1 is queued, and one builder at a time edits project code (D42). "
          "Wait for its line" in err and "D82" not in err, out + err)
    code, out, err = council(repo, "tree")
    check("tree: one task at a time names the next task alone", "\nmay start together: task-1 (started)" not in out
          and "may start together: none now — wait for the line of task-1" in out, out + err)
    repo, run = parallel_build(tmp, "folder")
    code, out, err = council(repo, "seat", "task-4", "queued")
    check("seat: a lone seat with no copy starts in the code root, as before", code == 0, out + err)
    council(repo, "copy", "make", "task-5")
    code, out, err = council(repo, "seat", "task-5", "queued")
    check("seat: beside a seat in the code root, another is refused in the one-at-a-time words, naming the copies",
          code == 2 and "cannot start task-5 — task-4 is queued, and one builder at a time edits project code (D42)"
          in err and "council copy make task-<n> for every task of the wave before queuing it" in err, out + err)
    council(repo, "seat", "task-4", "failed", "note=dispatch failed")
    council(repo, "copy", "make", "task-4")
    council(repo, "seat", "task-4", "queued")
    code, out, err = council(repo, "seat", "task-5", "queued")
    check("seat: a folder entry overlaps a file under it — game/tests and game/tests/x.py", code == 2
          and "cannot start task-5 beside task-4 — their Touches overlap: game/tests/x.py ~ game/tests" in err,
          out + err)


@part("build")
def builders_time_by_waves(tmp):
    """The progress line counts the waves still to run when builders work at once (D82): three tasks that may build
    together are one wave (25 + 15 minutes); one at a time they are three (3 × 25 + 15)."""
    tasks3 = ((1, "`a.py`", "—"), (2, "`b.py`", "—"), (3, "`game/tests/x.py`", "—"))
    repo, _ = parallel_build(tmp, "waves", plan_tasks=tasks3)
    code, out, err = council(repo, "status", "--line")
    check("status --line: three tasks that build together are one wave — about 40 min left",
          code == 0 and out.rstrip().endswith("· task 0 of 3 done · about 40 min left"), out + err)
    repo, _ = parallel_build(tmp, "waves-one", builders="- builders at once: 1\n", plan_tasks=tasks3)
    code, out, err = council(repo, "status", "--line")
    check("status --line: one at a time, the same three tasks are three — about 90 min left",
          code == 0 and out.rstrip().endswith("· task 0 of 3 done · about 90 min left"), out + err)
    chain = ((1, "`a.py`", "—"), (2, "`b.py`", "1"), (3, "`game/tests/x.py`", "—"))
    repo, _ = parallel_build(tmp, "waves-chain", plan_tasks=chain)
    code, out, err = council(repo, "status", "--line")
    check("status --line: a task that depends on another is in a later wave — two waves, about 65 min left",
          code == 0 and out.rstrip().endswith("· task 0 of 3 done · about 65 min left"), out + err)


@part("build")
def builders_cap_for_the_build(tmp):
    """At a build's approval the Chair records one allowance for the whole build (D82): one builder and one retry per
    task, the reader and the runner — `council cap allow <n>` with the owner's words — and builders start past the
    config's cap up to it."""
    repo, run = parallel_build(tmp, "cap", plan_tasks=((1, "`a.py`", "—"), (2, "`b.py`", "—")))
    plan = os.path.join(run, "run-plan.tsv")
    write(plan, read(plan).replace("budget\trun\tagent-cap\t10\t", "budget\trun\tagent-cap\t3\t"))
    code, out, err = council(repo, "cap", "allow", "6", "--user-said", "Yes, build it")
    check("cap allow: the build's allowance — 2 tasks × (a builder and a retry) + the reader and the runner",
          code == 0 and "up to 6 in all" in out, out + err)

    def dispatch(n):
        return council(repo, "cap", "check", "--session", "scap", "Agent", "type=small-council:council-builder",
                       "seat=task-%d" % n, "file=report-%d" % n, "run=" + os.path.basename(run))
    for n in (1, 2):
        council(repo, "copy", "make", "task-%d" % n)
        council(repo, "seat", "task-%d" % n, "queued")
    said = [dispatch(1), dispatch(2)]
    for n in (1, 2):
        council(repo, "seat", "task-%d" % n, "failed", "note=dispatch failed")
        council(repo, "seat", "task-%d" % n, "queued")
    said += [dispatch(1), dispatch(2)]
    code, out, err = council(repo, "cap")
    check("cap check: a wave's builders and their retries start past a cap of 3, under the owner's go for the build",
          [c for c, _, _ in said] == [0, 0, 0, 0] and "4 of 3 agent runs used" in out
          and "the user's go allows up to 6" in out, out + err + "".join(o + e for _, o, e in said))


@part("build")
def restore_point_and_undo(tmp):
    """The restore point (D57): council restore point commits the files as they are, uncommitted work and untracked
    files included, keeps it by a ref and writes restore.md, moving nothing; a second one is refused; council restore
    show says nothing changed, then, after a build's edits and a commit, prints the commands that put every file back,
    and running them does."""
    repo, run = restore_repo(tmp, "restore")
    status, head = git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD")
    code, out, err = council(repo, "restore", "point")
    held = read(os.path.join(run, "restore.md"))
    commit = re.search(r"^commit: ([0-9a-f]+)$", held, re.MULTILINE)
    ref = git(repo, "rev-parse", "-q", "--verify", "refs/council/restore/" + os.path.basename(run)).strip()
    check("restore point: a commit of the files with the uncommitted work, kept by its ref, in restore.md; the status, "
          "HEAD and branch as they were",
          code == 0 and out.startswith("Restore point: ") and "(with the uncommitted work)" in out
          and commit is not None and ref == commit.group(1) and "head: %s" % head.strip() in held
          and "branch: main" in held and git(repo, "status", "--porcelain") == status
          and git(repo, "rev-parse", "HEAD") == head
          and git(repo, "show", "%s:notes.txt" % ref).strip() == "mine", out + err + held)
    code, out, err = council(repo, "restore", "point")
    check("restore point: a second one for the same run is refused, naming restore show, and restore.md stays",
          code == 2 and "taken already" in err and "council restore show" in err
          and read(os.path.join(run, "restore.md")) == held, out + err)
    code, out, err = council(repo, "restore", "show")
    check("restore show: before anything changed, nothing to undo",
          code == 0 and "Since then: nothing changed" in out and "git reset" not in out, out + err)
    write(os.path.join(repo, "a.txt"), "a, built\n")
    write(os.path.join(repo, "new.txt"), "made by the build\n")
    os.remove(os.path.join(repo, "b.txt"))
    os.remove(os.path.join(repo, "notes.txt"))
    git(repo, "add", "-A", "--", "a.txt", "b.txt", "new.txt")
    git(repo, "commit", "-q", "-m", "task 1")
    write(os.path.join(repo, "later.txt"), "uncommitted, made by the build\n")
    code, out, err = council(repo, "restore", "show")
    lines = out.splitlines()
    steps = [line[2:] for line in lines if line.startswith("  ")]
    check("restore show: what changed since (the branch moved, new and deleted files named), then the commands, "
          "printed and not run",
          code == 0 and "the branch moved from" in out and "2 new, 2 deleted" in out and "new.txt" in out
          and any(line.startswith("Undo: ") and "only on the owner's word" in line for line in lines)
          and steps[:1] == ["git update-ref refs/heads/main %s" % head.strip()] and "rm -f -- later.txt new.txt" in steps
          and os.path.isfile(os.path.join(repo, "new.txt")), out + err)
    for step in steps:
        subprocess.run([BASH, "-c", step], cwd=repo, capture_output=True, env=dict(   # line ends as the eval's git
            GIT_ENV, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf", GIT_CONFIG_VALUE_0="false"))
    files = {name: read(os.path.join(repo, name)) for name in ("a.txt", "b.txt", "notes.txt")
             if os.path.isfile(os.path.join(repo, name))}
    check("restore show: its commands put every file back as it was at the point — the edit and the untracked file "
          "back, the build's files gone, HEAD where it was, the same status",
          files == {"a.txt": "a, edited\n", "b.txt": "b\n", "notes.txt": "mine\n"}
          and not os.path.exists(os.path.join(repo, "new.txt")) and not os.path.exists(os.path.join(repo, "later.txt"))
          and git(repo, "rev-parse", "HEAD") == head and git(repo, "status", "--porcelain") == status,
          repr(files) + git(repo, "status", "--porcelain"))


@part("build")
def restore_refusals(tmp):
    """council restore: another word is refused with its usage; show with no point names restore point; a code root
    outside git is refused, naming git init and the backup copy; nothing is written."""
    repo, run = restore_repo(tmp, "restore-refused")
    code, out, err = council(repo, "restore")
    code2, _, err2 = council(repo, "restore", "back")
    check("restore: no word, or another, is refused with its usage",
          code == 2 and code2 == 2 and "usage: council restore point | restore show" in err
          and "usage: council restore point" in err2, err + err2)
    code, out, err = council(repo, "restore", "show")
    check("restore show: with no point, refused naming council restore point, nothing written",
          code == 2 and "no restore point for this run" in err and "council restore point" in err
          and not os.path.exists(os.path.join(run, "restore.md")), out + err)
    council(repo, "run", "close", "--status", "abandoned")
    plain = os.path.join(tmp, "restore-no-git")
    os.makedirs(plain)
    code, run, err = council(repo, "run", "open", "council-implement", "--code-root", plain)
    code, out, err = council(repo, "restore", "point", "--run", os.path.basename(run.strip()))
    check("restore point: a code root outside git is refused, naming git init and the backup copy, nothing written",
          code == 2 and "not a git repository" in err and "git init" in err and "/backup/<path>" in err
          and "council state restore=backup" in err
          and not os.path.exists(os.path.join(run.strip(), "restore.md")), out + err)


@part("build")
def restore_show_refusals(tmp):
    """council restore show refuses, naming the next step, when git can't read the files as they are now (never
    "nothing to undo") and when the point's commit is gone."""
    repo, run = restore_repo(tmp, "restore-show-refused")
    council(repo, "restore", "point")
    index = os.path.join(repo, ".git", "index")
    with open(index, "rb") as kept:
        whole = kept.read()
    with open(index, "wb") as broken:
        broken.write(b"DIRCgarbage")
    code, out, err = council(repo, "restore", "show")
    with open(index, "wb") as mended:
        mended.write(whole)
    check("restore show: when git can't read the files as they are now, refused naming git status, never "
          "\"nothing to undo\"", code == 2 and "could not read the code root's files" in err
          and "`git status`" in err and "nothing to undo" not in out, out + err)
    held = os.path.join(run, "restore.md")
    write(held, re.sub(r"^commit: .*$", "commit: " + "0" * 40, read(held), flags=re.MULTILINE))
    code, out, err = council(repo, "restore", "show")
    check("restore show: a point whose commit is gone is refused, naming what the owner can still use",
          code == 2 and "is gone from this repository" in err and "git reflog" in err, out + err)


@part("build")
def index_from_the_restore_point(tmp):
    """council index --base <the restore point's commit>, as the build page runs it for the reader and the runner:
    the change is everything since the point itself, so the owner's uncommitted work from before it (an edit, an
    untracked file) is not listed as the build's, and state base= is the point's commit; a branch name still takes
    the merge-base."""
    repo = small_council_repo(tmp, "index-point", "")
    committed(repo, "owner.py", "def owner():\n    return 1\n", "owner")
    committed(repo, "built.py", "def built():\n    return 1\n", "built")
    write(os.path.join(repo, "owner.py"), "def owner():\n    return 2  # the owner's, before the run\n")
    write(os.path.join(repo, "notes.txt"), "the owner's, untracked\n")
    run = council(repo, "run", "open", "council-implement")[1].strip()
    council(repo, "restore", "point")
    commit = re.search(r"^commit: (\S+)$", read(os.path.join(run, "restore.md")), re.MULTILINE).group(1)
    write(os.path.join(repo, "built.py"), "def built():\n    return 3  # the build\n")
    write(os.path.join(repo, "fresh.py"), "def fresh():\n    return 1\n")
    code, out, err = council(repo, "index", "--base", commit)
    text = read(os.path.join(run, "index.md"))
    check("index --base <restore point>: only the build's files, never the owner's work from before the point, and "
          "the point's commit as the run's base",
          code == 0 and "## built.py  (modified, +1/-1)" in text and "## fresh.py  (added" in text
          and "## owner.py" not in text and "## notes.txt" not in text
          and re.search(r"^base: %s$" % commit, read(os.path.join(run, "session-state.md")), re.MULTILINE),
          out + err + text)
    code, out, err = council(repo, "index", "--base", "main")
    text = read(os.path.join(run, "index.md"))
    check("index --base <branch>: a branch name keeps the merge-base, the owner's edit listed with the rest",
          code == 0 and "## owner.py  (modified" in text and "## built.py" in text, out + err + text)


@part("build")
def restore_undo_keeps_the_home(tmp):
    """The printed undo (D57) leaves .council/ as it is on disk when HEAD tracks it: the owner's uncommitted edit
    there and the build's known-problems note are both kept, while HEAD and the code go back; on a tree whose only
    change is in .council/, the point claims no uncommitted work. Under core.autocrlf false and true."""
    for crlf in (False, True):
        tag = " (core.autocrlf %s)" % str(crlf).lower()
        repo = small_council_repo(tmp, "undo-home-%d" % crlf, "")
        head = git(repo, "rev-parse", "HEAD")
        cfg, known = (os.path.join(repo, ".council", name) for name in ("council.config.md", "known-problems.md"))
        append(cfg, "\n- the owner's edit, not committed\n")

        def build(r):
            council(r, "book", "note", "found by the build — a.txt:1")
            committed(r, "a.txt", "a, built\n", "task 1")
        got = undone(repo, crlf, build)
        check("restore point: a tree whose HEAD tracks .council/ and changes only there holds no uncommitted work to "
              "claim" + tag, got["point"].startswith("Restore point: ")
              and "(with the uncommitted work)" not in got["point"], got["point"])
        check("restore undo: .council/ tracked — HEAD and a.txt back, the owner's edit there and the build's note "
              "both kept" + tag, not got["failed"] and got["after"] == got["before"]
              and git(repo, "rev-parse", "HEAD") == head and symbolic(repo) == "refs/heads/main"
              and "the owner's edit, not committed" in read(cfg) and "found by the build" in read(known),
              got["failed"] + got["out"])


@part("build")
def restore_undo_after_a_branch(tmp):
    """The printed undo (D57) after a build that switched to a new branch, committed, and left changes uncommitted:
    every line runs, HEAD is back on the point's branch at its commit, the files as they were; a point taken detached
    goes back detached and moves no branch. Under core.autocrlf false and true."""
    for crlf in (False, True):
        tag = " (core.autocrlf %s)" % str(crlf).lower()
        repo = small_council_repo(tmp, "undo-branch-%d" % crlf, "")
        head = git(repo, "rev-parse", "HEAD")

        def build(r):
            git(r, "switch", "-q", "-c", "council/feature")
            committed(r, "a.txt", "a, task 1\n", "task 1")
            write(os.path.join(r, "a.txt"), "a, task 2, not committed\n")
            write(os.path.join(r, "new.txt"), "made by task 2\n")
        got = undone(repo, crlf, build)
        check("restore undo: after a switch to a new branch with uncommitted changes, every line runs and HEAD is on "
              "main at the point's commit, the files as they were" + tag,
              not got["failed"] and got["after"] == got["before"] and symbolic(repo) == "refs/heads/main"
              and git(repo, "rev-parse", "HEAD") == head, got["failed"] + got["out"])
        repo = small_council_repo(tmp, "undo-detached-%d" % crlf, "")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "--detach")

        def build(r):
            git(r, "switch", "-q", "-c", "feature")
            committed(r, "a.txt", "a, built\n", "task 1")
        got = undone(repo, crlf, build)
        check("restore undo: a point taken detached goes back detached at its commit, and the branch the build made "
              "keeps its commit" + tag,
              not got["failed"] and got["after"] == got["before"] and symbolic(repo) == ""
              and git(repo, "rev-parse", "HEAD") == head and git(repo, "rev-parse", "main") == head
              and git(repo, "rev-parse", "feature") != head, got["failed"] + got["out"])


@part("build")
def restore_undo_keeps_deletions(tmp):
    """The printed undo (D57) keeps a file the owner deleted, uncommitted, before the point deleted, and removes
    what the build added; on a new project with no commit and no file but .council/, it removes the build's commit
    and its file and leaves the branch unborn. Under core.autocrlf false and true."""
    for crlf in (False, True):
        tag = " (core.autocrlf %s)" % str(crlf).lower()
        repo = small_council_repo(tmp, "undo-deleted-%d" % crlf, "")
        committed(repo, "gone.txt", "old\n", "gone")
        head = git(repo, "rev-parse", "HEAD")
        os.remove(os.path.join(repo, "gone.txt"))

        def build(r):
            write(os.path.join(r, "new.txt"), "made by the build\n")
            write(os.path.join(r, "a.txt"), "a, built\n")
        got = undone(repo, crlf, build)
        check("restore undo: a file deleted before the point stays deleted, the build's new file goes" + tag,
              not got["failed"] and got["after"] == got["before"] and "gone.txt" not in got["after"]
              and "new.txt" not in got["after"] and git(repo, "rev-parse", "HEAD") == head,
              got["failed"] + got["out"])
        repo = new_repo(tmp, "undo-empty-%d" % crlf)
        write(os.path.join(repo, ".council", "council.config.md"), "# Council config — x\n\n## Gates\n")
        got = undone(repo, crlf, lambda r: committed(r, "app.py", "print(1)\n", "first"))
        has_head = subprocess.run([GIT, "rev-parse", "-q", "--verify", "HEAD"], cwd=repo, capture_output=True,
                                  env=GIT_ENV).returncode == 0
        check("restore undo: a new project with no commit — every line runs, app.py is gone, no commit is left and "
              "HEAD is still on main" + tag,
              not got["failed"] and got["after"] == {} and not has_head and symbolic(repo) == "refs/heads/main"
              and os.path.isfile(os.path.join(repo, ".council", "council.config.md")), got["failed"] + got["out"])


@part("build")
def restore_undo_file_and_folder(tmp):
    """The printed undo (D57) when a path changes kind: a tracked file a.txt the build replaced by a folder a.txt/
    (a committed file in it and an untracked one), and a folder b/ (a tracked file in it) replaced by a file b, left
    uncommitted — every line runs and the tree is back exactly: a.txt a file, b/ a folder, HEAD where it was and
    the index as HEAD. Under core.autocrlf false and true."""
    for crlf in (False, True):
        tag = " (core.autocrlf %s)" % str(crlf).lower()
        repo = small_council_repo(tmp, "undo-kind-%d" % crlf, "")
        committed(repo, "b/f.txt", "f\n", "b")
        head = git(repo, "rev-parse", "HEAD")

        def build(r):
            os.remove(os.path.join(r, "a.txt"))
            committed(r, "a.txt/x.txt", "x, made by the build\n", "task 1")
            write(os.path.join(r, "a.txt", "loose.txt"), "untracked, made by the build\n")
            shutil.rmtree(os.path.join(r, "b"))
            write(os.path.join(r, "b"), "b, a file now\n")
        got = undone(repo, crlf, build)
        check("restore undo: a file the build made a folder, and a folder it made a file — every line runs, a.txt "
              "is a file and b/ a folder again, HEAD where it was and the index as HEAD" + tag,
              not got["failed"] and got["after"] == got["before"] and os.path.isfile(os.path.join(repo, "a.txt"))
              and os.path.isfile(os.path.join(repo, "b", "f.txt")) and git(repo, "rev-parse", "HEAD") == head
              and git(repo, "diff", "--cached", "--name-only") == "",
              got["failed"] + repr(sorted(got["after"])) + got["out"])


@part("design")
def design_opens_with_the_designer(tmp):
    """The design step (D60, D61): council run open council-plan and council-research write the fixed plan with the
    designer and the brief from design-brief.md, the designer's role text word for word; the plan passes untouched,
    and with the second designer's rows uncommented; the next-step lines name the page's own sections and the
    run enters the paired stages in turn; a setup run's two stack designers pass the plan check too (D63)."""
    def uncomment(text, slug):
        """A fixed plan's commented rows for a seat, made live."""
        return "".join(line[2:] if line.startswith("# ") and ("\t%s\t" % slug) in line else line
                       for line in text.splitlines(True))
    repo = small_council_repo(tmp, "design", "")
    role = re.findall(r"(?m)^> .*(?:\n> .*)*", read(os.path.join(ROOT, "references", "templates", "design-brief.md")))
    for mode in ("council-plan", "council-research"):
        code, run, err = council(repo, "run", "open", mode)
        run = run.strip()
        brief, plan = read(os.path.join(run, "brief.md")), read(os.path.join(run, "run-plan.tsv"))
        pcode, pout, perr = council(repo, "run", "plan", "check")
        check("run open %s: the fixed plan selects the designer, names no model for it, keeps designer-2 commented, "
              "and passes council run plan check untouched" % mode,
              code == 0 and pcode == 0 and "plan: valid · squad" in pout
              and "seat\tdesigner\trole\tworker" in plan and "seat\tdesigner\tmodel" not in plan
              and "# seat\tdesigner-2\tdisposition\tselected" in plan and "\t%s\t" % mode in plan,
              pout + perr + err + plan[:800])
        check("run open %s: the brief is the designer's, its role text word for word, the book listed, no {{…}} left"
              % mode,
              len(role) == 1 and role[0] in brief and "{{" not in brief and "### designer-2" in brief
              and brief.startswith("# Brief — %s\n" % os.path.basename(run)) and "\n- design: " in brief
              and "the main session writes the %s deliverable" % mode in brief, brief[:1500] + err)
        write(os.path.join(run, "run-plan.tsv"), uncomment(plan, "designer-2"))
        pcode, pout, perr = council(repo, "run", "plan", "check")
        check("run plan check %s: the second designer's rows uncommented, it passes with three selected" % mode,
              pcode == 0 and "3 selected" in pout, pout + perr)
        council(repo, "state", "phase=prepare")
        state = read(os.path.join(run, "session-state.md"))
        nxt = state.split("\nnext: ", 1)[-1].split("\n", 1)[0]
        check("state %s: Prepare's next step names the page's own section, never a doctrine file (D60)" % mode,
              "(%s, section 2)" % mode in nxt and "doctrine" not in nxt, state)
        council(repo, "state", "phase=work")
        code, out, err = council(repo, "state", "phase=deliver")
        check("state %s: Deliver straight after Work is refused, naming judge and challenge, the stages a design "
              "run enters in turn" % mode,
              code == 2 and "would skip judge, challenge" in err and "council state phase=judge" in err, out + err)
        council(repo, "run", "close", "--status", "abandoned")
    code, run, err = council(repo, "run", "open", "council-init")
    run = run.strip()
    plan = read(os.path.join(run, "run-plan.tsv"))
    live = uncomment(uncomment(plan, "designer"), "designer-2").replace("size\tsolo\t", "size\tsquad\t") \
        .replace("estimated-tokens\t0\t", "estimated-tokens\t300000\t")
    write(os.path.join(run, "run-plan.tsv"), live)
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run plan check: a new project's setup run with its two stack designers uncommented passes as a squad (D63)",
          code == 0 and "# seat\tdesigner-2\tdisposition\tselected" in plan and pcode == 0
          and "plan: valid · squad" in pout and "3 selected" in pout, pout + perr + err)


@part("design")
def design_run_closes_on_its_path(tmp):
    """A plan run on its page's path closes complete with its stages passed by the audit (D60): the audit reads a
    design run's path from council.records.stages, not the ten stages."""
    repo = small_council_repo(tmp, "design-close", "")
    code, run, err = council(repo, "run", "open", "council-plan")
    run = run.strip()
    write(os.path.join(run, "ask.md"), "# Ask\nsource: said at the time\n## In your words\nadd CSV export to the "
          "report page please\n")
    write(os.path.join(repo, "app.py"), "def total(xs):\n    return sum(xs)\n")
    for step in ("phase=prepare", "phase=work"):
        council(repo, "state", step)
    council(repo, "seat", "designer", "running", "agent=a1")
    write(os.path.join(run, "seats", "designer.md"), "# Designer — fit (council-plan)\nref: none\nquestion: q\n"
          "coverage: app.py\n## Index\n1 · fit · extends the total · app.py:1 · Export reads the same total\n")
    council(repo, "seat", "designer", "done", "tokens=1000", "tools=10")
    council(repo, "state", "phase=judge")
    write(os.path.join(run, "synthesis.md"), "# Synthesis\n## Kept\n1 · fit · extends the total · app.py:1 · "
          "Export reads the same total · state: OBSERVED · from: designer#1\n## Cut\n")
    write(os.path.join(run, "verify-self.md"), "# Self-check\n| # | Item | Verdict | Evidence |\n|---|---|---|---|\n"
          "| 1 | Export reads the same total | CONFIRMED | app.py:1 |\n")
    write(os.path.join(repo, ".council", "plans", "export.md"), "# Council Plan: export\n\n## Task Sequence\n"
          "### 1. Export\n| | |\n|---|---|\n| **Depends on** | — |\n| **Serves** | \"add CSV export to the report "
          "page\" |\n| **Owner** | New way: no export yet |\n| **Rests on** | — |\n| **Touches** | app.py |\n"
          "| **Constraints** | — |\n| **Done when** | When a manager exports the report, a CSV downloads. |\n")
    for step in ("phase=challenge", "phase=deliver", "deliverable=.council/plans/export.md", "phase=learn"):
        council(repo, "state", step)
    pcode, pout, perr = council(repo, "run", "plan", "check")
    code, out, err = council(repo, "run", "close")
    audit = read(os.path.join(run, "audit.md")) if os.path.isfile(os.path.join(run, "audit.md")) else ""
    check("run close: a plan run on its page's path closes complete, its plan's tasks checked, and the audit passes "
          "its stages, never asking for assign, brief or collect (D60)",
          pcode == 0 and "tasks: 1 checked against the request" in pout and code == 0 and "complete" in out
          and "Stages: convene > prepare > work > judge > challenge > deliver > learn" in audit
          and "never entered" not in audit, pout + perr + out + err + audit[:1500])


@part("design")
def review_run_closes_on_its_path(tmp):
    """A review run on its page's path (D50) passes the audit's stages: the audit reads every one-page mode's path
    from council.records.stages. 1.3.0 still asked a review for assign, brief and collect."""
    repo = small_council_repo(tmp, "review-close", "")
    code, run, err = council(repo, "run", "open", "council-review")
    run = run.strip()
    write(os.path.join(run, "ask.md"), "# Ask\nsource: said at the time\n## In your words\nreview my change\n")
    write(os.path.join(repo, "app.py"), "def total(xs):\n    return sum(xs)\n")
    for step in ("phase=prepare", "phase=work"):
        council(repo, "state", step)
    for slug in ("reader", "runner"):
        council(repo, "seat", slug, "running", "agent=a-" + slug)
        write(os.path.join(run, "seats", slug + ".md"), "# %s (council-review)\nref: none\n## Index\n(none)\n" % slug)
        council(repo, "seat", slug, "done", "tokens=1000", "tools=10")
    for step in ("phase=judge", "phase=challenge", "phase=deliver", "phase=learn"):
        council(repo, "state", step)
    code, out, err = council(repo, "run", "close")
    audit = read(os.path.join(run, "audit.md")) if os.path.isfile(os.path.join(run, "audit.md")) else ""
    check("run close: a review run on its page's path passes the audit's stages, never asking for assign, brief or "
          "collect (D50)",
          "Stages: convene > prepare > work > judge > challenge > deliver > learn" in audit
          and "never entered" not in audit, out + err + audit[:1500])


@part("loop")
def loop_has_no_run_of_its_own(tmp):
    """/council (D64) is a plan run then a build run: `council run open council` is refused, naming both runs and the
    page's step, and nothing is opened."""
    repo = small_council_repo(tmp, "loop-open", "")
    code, out, err = council(repo, "run", "open", "council")
    runs = os.path.join(repo, ".council", "runs")
    check("run open council: refused, naming the plan run, the build run on its plan and the page's step; no run "
          "folder is made (D64)",
          code == 2 and "council run open council-plan" in err and "council run open council-implement" in err
          and "skills/council/SKILL.md, step 1" in err and (not os.path.isdir(runs) or not os.listdir(runs)),
          out + err)


@part("loop")
def health_opens_with_the_reader(tmp):
    """A health pass (D65): council run open council-health (or health) writes the fixed plan with the reader and the
    runner's rows commented, and the review's brief with the health block on its line and no build block, the reader's
    role text word for word; the plan passes untouched and with the runner uncommented; the next-step lines name the
    page's own sections and the run enters the review's stages in turn."""
    repo = small_council_repo(tmp, "health-open", "")
    roles = re.findall(r"(?m)^(?:> .*\n)+", read(os.path.join(ROOT, "references", "templates", "review-brief.md")))
    code, run, err = council(repo, "run", "open", "health")
    run = run.strip()
    brief, plan = read(os.path.join(run, "brief.md")), read(os.path.join(run, "run-plan.tsv"))
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run open health: the fixed plan selects the reader, names no model, keeps the runner commented, and passes "
          "council run plan check untouched (D65)",
          code == 0 and pcode == 0 and "plan: valid · squad" in pout and "\tcouncil-health\t" in plan
          and "seat\treader\trole\tworker" in plan and "# seat\trunner\tdisposition\tselected" in plan
          and "\tmodel\t" not in plan, pout + perr + err + plan[:800])
    check("run open health: the brief is the review's with the health block, the reader's role word for word, no "
          "build block and no {{…}} left (D65)",
          "## This is a health pass, not a review of a change\n" in brief and len(roles) == 2 and roles[0] in brief
          and "## This change is a build" not in brief and "{{" not in brief and "\n- design: " in brief
          and brief.startswith("# Brief — %s\n" % os.path.basename(run)), brief[:1500] + err)
    write(os.path.join(run, "run-plan.tsv"), "".join(line[2:] if line.startswith("# ") and "\trunner\t" in line
                                                     else line for line in plan.splitlines(True)))
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run plan check health: the runner's rows uncommented, it passes with three selected (D65)",
          pcode == 0 and "3 selected" in pout, pout + perr)
    council(repo, "state", "phase=prepare")
    state = read(os.path.join(run, "session-state.md"))
    nxt = state.split("\nnext: ", 1)[-1].split("\n", 1)[0]
    check("state health: Prepare's next step names the page's own section, never a doctrine file (D65)",
          "(council-health, section 1)" in nxt and "doctrine" not in nxt, state)
    council(repo, "state", "phase=work")
    code, out, err = council(repo, "state", "phase=deliver")
    check("state health: Deliver straight after Work is refused, naming judge and challenge, the review's stages "
          "(D65)", code == 2 and "would skip judge, challenge" in err and "council state phase=judge" in err, out + err)


@part("loop")
def audit_opens_with_the_pair(tmp):
    """A large test audit (D75): council run open test-architect writes the audit plan — a reader and the runner,
    reader-2 and reader-3 commented — and the review's brief with the audit block and the two extra readers' blocks,
    the role texts word for word; the plan passes untouched and with three readers; a second reader is recorded from
    its brief block; the next steps name test-architect's page, and its method is that page alone."""
    repo = small_council_repo(tmp, "audit-open", "")
    roles = re.findall(r"(?m)^(?:> .*\n)+", read(os.path.join(ROOT, "references", "templates", "review-brief.md")))
    code, run, err = council(repo, "run", "open", "test-architect")
    run = run.strip()
    brief, plan = read(os.path.join(run, "brief.md")), read(os.path.join(run, "run-plan.tsv"))
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run open test-architect: the audit plan selects a reader and the runner, names no model, keeps reader-2 "
          "and reader-3 commented, and passes council run plan check untouched (D75)",
          code == 0 and pcode == 0 and "plan: valid · squad · 3 selected" in pout and "\ttest-architect\t" in plan
          and "seat\treader\trole\tworker" in plan and "seat\trunner\trole\tworker" in plan
          and "# seat\treader-2\tdisposition\tselected" in plan and "# seat\treader-3\trole\tworker" in plan
          and "\tmodel\t" not in plan, pout + perr + err + plan[:800])
    check("run open test-architect: the brief is the review's with the audit block, quality-testing as the reading, "
          "both role texts word for word, reader-2's and reader-3's blocks in ## Seats, no {{…}} left (D75)",
          "## This is a test audit, not a review of a change\n" in brief and len(roles) == 2
          and roles[0] in brief and roles[1] in brief and "references/quality-testing.md" in brief
          and "one clone, `now` in the scratch folder" in brief and "## This change is a build" not in brief
          and "## This is a health pass" not in brief and "{{" not in brief
          and brief.index("### reader-2 — ") > brief.index("## Seats") > brief.index("## This is a test audit")
          and brief.index("### reader-3 — ") < brief.index("## Item format")
          and "context-core" not in brief, brief[:3000] + err)
    write(os.path.join(run, "run-plan.tsv"), "".join(
        line[2:] if line.startswith("# ") and re.search(r"\treader-[23]\t", line) else line
        for line in plan.splitlines(True)).replace("\testimated-tokens\t500000\t", "\testimated-tokens\t1000000\t"))
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run plan check test-architect: reader-2 and reader-3 uncommented, it passes with five selected (D75)",
          pcode == 0 and "5 selected" in pout, pout + perr)
    council(repo, "state", "phase=prepare")
    state = read(os.path.join(run, "session-state.md"))
    nxt = state.split("\nnext: ", 1)[-1].split("\n", 1)[0]
    check("state test-architect: Prepare's next step names the page's own paragraph, never a doctrine file (D75)",
          "(test-architect, Mode 1, Scope)" in nxt and "doctrine" not in nxt, state)
    council(repo, "state", "phase=work")
    code, out, err = council(repo, "seat", "reader-2", "running", "agent=a2")
    check("seat reader-2: a second reader is recorded from its brief block, with no error",
          code == 0 and "ERROR" not in out + err and "\nreader-2\trunning\t" in read(os.path.join(run, "seats.tsv")),
          out + err)
    sys.path.insert(0, os.path.join(ROOT, "src"))
    from council.records import stages as run_stages
    check("test-architect's method is its own page alone, no context-core or doctrine (D75)",
          run_stages.method_files("test-architect") == ["skills/test-architect/SKILL.md"]
          and "invoke `context-core`" not in read(os.path.join(ROOT, "skills", "test-architect", "SKILL.md")),
          str(run_stages.method_files("test-architect")))


@part("loop")
def health_run_closes_on_its_path(tmp):
    """A health pass on its page's path closes complete with the audit passing its stages (D65); its check wants a
    place for every item, as a review's does."""
    repo = small_council_repo(tmp, "health-close", "")
    code, run, err = council(repo, "run", "open", "council-health")
    run = run.strip()
    write(os.path.join(run, "ask.md"), "# Ask\nsource: said at the time\n## In your words\nhow healthy is it\n")
    write(os.path.join(repo, "app.py"), "def save(x):\n    return x\n")
    for step in ("phase=prepare", "phase=work"):
        council(repo, "state", step)
    council(repo, "seat", "reader", "running", "agent=a1")
    write(os.path.join(run, "seats", "reader.md"), "# Reader (council-health)\nref: none\n## Index\n"
          "1 · P2 · second way · app.py:1 · Two ways to save\n")
    council(repo, "seat", "reader", "done", "tokens=1000", "tools=10")
    council(repo, "state", "phase=judge")
    write(os.path.join(run, "synthesis.md"), "# Synthesis\n## Kept\n1 · P2 · second way · app.py:1 · Two ways to "
          "save · state: OBSERVED · from: reader#1\n2 · P3 · stale · Nowhere in particular · state: INFERRED · "
          "from: reader#2\n## Cut\n")
    council(repo, "state", "phase=challenge")
    ccode, cout, cerr = council(repo, "check")
    write(os.path.join(run, "synthesis.md"), "# Synthesis\n## Kept\n1 · P2 · second way · app.py:1 · Two ways to "
          "save · state: OBSERVED · from: reader#1\n## Cut\n")
    write(os.path.join(repo, ".council", "reviews", "2026-11-19-health.md"), "# Health\n")
    for step in ("phase=deliver", "deliverable=.council/reviews/2026-11-19-health.md", "phase=learn"):
        council(repo, "state", step)
    council(repo, "ask", "save")
    code, out, err = council(repo, "run", "close")
    audit = read(os.path.join(run, "audit.md")) if os.path.isfile(os.path.join(run, "audit.md")) else ""
    check("check health: an item with no path:line is no-citation, as a review's is (D65)",
          ccode == 1 and "no-citation" in cout + cerr, cout + cerr)
    check("run close: a health pass on its page's path closes complete and the audit passes its stages, never asking "
          "for assign, brief or collect (D65)",
          code == 0 and "complete" in out and "Stages: convene > prepare > work > judge > challenge > deliver > learn"
          in audit and "never entered" not in audit and "FAIL" not in audit, out + err + audit[:1500])

@part("postgame")
def postgame_opens_with_the_pair(tmp):
    """A post-game (D71): council run open council-postgame (or postgame) writes the fixed plan with the reader and the
    runner, and the review's brief with the post-game block on its line, the parts line left for the Chair and both
    role texts word for word; the plan passes untouched; the next-step lines name the page's own sections, and Work
    can't be left out."""
    repo = small_council_repo(tmp, "postgame-open", "")
    roles = re.findall(r"(?m)^(?:> .*\n)+", read(os.path.join(ROOT, "references", "templates", "review-brief.md")))
    code, run, err = council(repo, "run", "open", "postgame")
    run = run.strip()
    brief, plan = read(os.path.join(run, "brief.md")), read(os.path.join(run, "run-plan.tsv"))
    pcode, pout, perr = council(repo, "run", "plan", "check")
    check("run open postgame: the fixed plan selects the reader and the runner, names no model, and passes council "
          "run plan check untouched (D71)",
          code == 0 and pcode == 0 and "plan: valid · squad" in pout and "\tcouncil-postgame\t" in plan
          and "seat\treader\trole\tworker" in plan and "seat\trunner\trole\tworker" in plan
          and "estimated-tokens\t455000\tthe agents 350k" in plan and "\tmodel\t" not in plan, pout + perr + err + plan[:800])
    check("run open postgame: the brief is the review's with the post-game block, both roles word for word, the parts "
          "line for the Chair, no build or health block and no {{…}} left (D71)",
          "## This is a post-game: the finished work against the owner's request\n" in brief and len(roles) == 2
          and all(role in brief for role in roles) and "\nParts: <" in brief and "## This change is a build" not in brief
          and "## This is a health pass" not in brief and "{{" not in brief
          and brief.startswith("# Brief — %s\n" % os.path.basename(run)), brief[:1500] + err)
    council(repo, "state", "phase=prepare")
    state = read(os.path.join(run, "session-state.md"))
    nxt = state.split("\nnext: ", 1)[-1].split("\n", 1)[0]
    check("state postgame: Prepare's next step names the page's own section, never a doctrine file (D71)",
          "(council-postgame, section 2)" in nxt and "doctrine" not in nxt, state)
    code, out, err = council(repo, "state", "phase=judge")
    check("state postgame: Judge straight after Prepare is refused, naming work (D71)",
          code == 2 and "would skip work" in err and "council state phase=work" in err, out + err)


@part("postgame")
def postgame_run_closes_on_its_path(tmp):
    """A post-game on its page's path closes complete with the audit passing its stages (D71); its parts' quotes are
    checked against the request, and the closing card counts the Chair's verdicts in verify-self.md."""
    repo = small_council_repo(tmp, "postgame-close", "")
    code, run, err = council(repo, "run", "open", "council-postgame")
    run = run.strip()
    write(os.path.join(run, "ask.md"), "# Ask\nsource: said at the time\n## In your words\nSave the file on exit. "
          "Show a toast when it saves.\n")
    write(os.path.join(repo, "app.py"), "def save(x):\n    return x\n")
    council(repo, "state", "phase=prepare")
    write(os.path.join(run, "synthesis.md"), "# Synthesis\n## Kept\n"
          '1 · must · ask · app.py · saves on exit · quote: "Save the file on exit."\n'
          '2 · must · ask · app.py · a toast · quote: "Show a pop-up when it saves."\n## Drift on paper\n- none\n')
    qcode, qout, qerr = council(repo, "check")
    write(os.path.join(run, "synthesis.md"), "# Synthesis\n## Kept\n"
          '1 · must · ask · app.py · saves on exit · quote: "Save the file on exit."\n'
          '2 · must · ask · app.py · a toast · quote: "Show a toast when it saves."\n## Drift on paper\n- none\n')
    council(repo, "state", "phase=work")
    for slug in ("reader", "runner"):
        council(repo, "seat", slug, "running", "agent=a-" + slug)
        write(os.path.join(run, "seats", slug + ".md"), "# %s (council-postgame)\nref: none\n## Index\n"
              "1 · MET · part 1 · app.py:1 · Saves on exit\n2 · NOT MET · part 2 · app.py:1 · No toast\n" % slug)
        council(repo, "seat", slug, "done", "tokens=1000", "tools=10")
    council(repo, "state", "phase=judge")
    write(os.path.join(run, "verify-self.md"), "# Self-check — postgame\n| # | Part | Verdict | Evidence |\n"
          "|---|---|---|---|\n| 1 | Saves on exit | MET | app.py:1 |\n| 2 | A toast | NOT MET | no toast in app.py |\n")
    council(repo, "state", "phase=challenge")
    ccode, cout, cerr = council(repo, "check")
    write(os.path.join(repo, ".council", "postgames", "2026-11-19-save.md"), "# Post-game: save\n## Next move\n"
          "Finish\n### Next tasks\n#### 1. The toast\n| | |\n|---|---|\n"
          '| **Done when** | part 2: "Show a toast when it saves." — save, the toast shows |\n'
          "## Noticed, not tasked\n- none\n")
    for step in ("phase=deliver", "deliverable=.council/postgames/2026-11-19-save.md"):
        council(repo, "state", step)
    dcode, dout, derr = council(repo, "check")
    council(repo, "ask", "save")
    council(repo, "state", "phase=learn")
    code, out, err = council(repo, "run", "close")
    audit = read(os.path.join(run, "audit.md")) if os.path.isfile(os.path.join(run, "audit.md")) else ""
    scode, card, serr = council(repo, "status", "--run", os.path.basename(run))
    check("check postgame: a part that paraphrases the request is refused before the pair starts; the quoted parts "
          "pass, and so does a next task quoting its part (D71)",
          qcode == 1 and "synthesis#2  quote  NOT-IN-THE-REQUEST" in qout and ccode == 0
          and "synthesis#2  quote  ok" in cout and dcode == 0 and "next task 1  done-when  ok" in dout,
          qout + cout + cerr + dout + derr)
    check("run close: a post-game on its page's path closes complete and the audit passes its stages, never asking "
          "for assign, brief or collect (D71)",
          code == 0 and "complete" in out and "Stages: convene > prepare > work > judge > challenge > deliver > learn"
          in audit and "never entered" not in audit and "FAIL" not in audit, out + err + audit[:1500])
    check("status postgame: the closing card counts the Chair's verdicts from verify-self.md (D71)",
          "1 of 2 parts of the request met" in card and "verify-self.md" in card, card + serr)


parser =argparse.ArgumentParser(description="Helper evals: run bin/council against scaffolded git repos.")
parser.add_argument("--list", action="store_true",
                    help="print each group, whether it must run alone, and its blocks; run nothing")
parser.add_argument("--group", metavar="NAME[,NAME...]", help="run only these groups (default: all, in file order)")
parser.add_argument("--block", metavar="NAME[,NAME...]",
                    help="run only these blocks of the chosen groups — for a block that sets up all it needs")
parser.add_argument("--allow-skip", action="store_true",
                    help="exit 0 when bash or git is missing (default: exit 3, so a run that checked nothing never passes)")
opts = parser.parse_args()
GROUPS = list(dict.fromkeys(group for group, _ in PARTS))
blocks = [block for _, block in PARTS]
stray = [name for name, value in list(globals().items())
         if getattr(value, "__module__", None) == "__main__" and hasattr(value, "__code__")
         and value.__code__.co_firstlineno > blocks[0].__code__.co_firstlineno and value not in blocks]
if stray:   # a block without @part would never run, here or in CI
    sys.exit("run_cli.py: %s has no @part(...) group, so it would never run" % ", ".join(stray))
if opts.list:
    for group in GROUPS:
        print("%s\t%s\t%s" % (group, "alone" if group in ALONE else "shared",
                              " ".join(block.__name__ for g, block in PARTS if g == group)))
    sys.exit(0)
chosen = opts.group.split(",") if opts.group else GROUPS
if any(group not in GROUPS for group in chosen):
    parser.error("unknown group in %r (groups: %s)" % (opts.group, ", ".join(GROUPS)))
only = opts.block.split(",") if opts.block else None
if only and any(name not in [block.__name__ for g, block in PARTS if g in chosen] for name in only):
    parser.error("unknown block in %r for the chosen groups" % opts.block)
if not BASH or not GIT:
    print("[SKIP] bash or git not on PATH — helper evals need both; nothing was checked")
    sys.exit(0 if opts.allow_skip else 3)
with tempfile.TemporaryDirectory() as tmp:
    tmp = os.path.realpath(tmp)   # a runner's TEMP may be an 8.3 name (RUNNER~1); git prints the long one
    GIT_ENV["XDG_CACHE_HOME"] = os.path.join(tmp, "cache")   # session marks (see session()) stay here
    GIT_ENV["HOME"] = os.path.join(tmp, "home")              # ~/.cache's marks too (the agent gate leaves one): never the user's own
    os.makedirs(GIT_ENV["HOME"])
    for name in ("TMPDIR", "TEMP", "TMP"):                   # builders' copies (D82) go under the temporary folder: here
        GIT_ENV[name] = os.path.join(tmp, "systemp")
    os.makedirs(GIT_ENV["TMP"])
    for group, block in PARTS:
        if group in chosen and (only is None or block.__name__ in only):
            block(tmp)

passed = sum(1 for ok, *_ in results if ok)
if passed != len(results):                     # the failures again, so none scrolls out of sight
    print("\nFailed:")
    for ok, name, detail in results:
        if not ok:
            print(result_line(ok, name, detail))
if BASH:
    print(f"\nbash: {BASH} ({subprocess.run([BASH, '-c', 'echo $BASH_VERSION'], capture_output=True, text=True).stdout.strip()})")
print(f"\n{passed}/{len(results)} checks passed")
sys.exit(0 if passed == len(results) else 1)
