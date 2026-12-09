"""What council patch save finds in a round's diff before the verifier sees it (references/run/builder-report.md):
the tests, assertions and rules it removed (a rule: a line of the project's rule files, its agent instructions and
its book, that says never, must, only …), the files it changed outside the task's slice, and the added lines that
look like a workaround. The removals are held against the head's Removed line; the rest are questions for the
verifier, never verdicts. They are patterns: they miss what they don't name."""
from __future__ import annotations

import fnmatch
import re
from typing import NamedTuple

from council import diff

DOCS = (".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc")
# The project's rule files, by name at any depth: the agent-instruction files Claude Code and other agents read.
# Any other document (a roadmap, a README) is prose, and a line of it taken out is no removed rule.
AGENT_FILES = ("claude.md", "claude.local.md", "agents.md", "agent.md", "gemini.md",
               "copilot-instructions.md", ".cursorrules", ".windsurfrules", ".clinerules")
AGENT_DIRS = re.compile(r"(^|/)(\.claude|\.cursor/rules|\.github/instructions|\.windsurf/rules)/")
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|specs?|evals?)/|(^|/)test_[^/]*$|_test\.[^/]+$|\.(test|spec)\.[^/]+$"
                       r"|(Tests?|Spec)\.[A-Za-z]+$")
TEST_DEF = re.compile(r"(?:async\s+)?def\s+(test\w*)|func\s+(Test\w+)|(?:it|test|describe)\s*\(\s*['\"`]([^'\"`]+)"
                      r"|(?:public\s+)?void\s+(test\w*)|#\[test\]|@Test\b")
ASSERTION = re.compile(r"^\s*assert\b|\bassert\w*!?\s*\(|\bexpect\s*\(|\.should\b|\brequire\.\w+\s*\(|"
                       r"\bt\.(?:Error|Fatal)f?\s*\(|\bself\.fail\w*\s*\(")
RULE = re.compile(r"\b(never|always|must|only|refuse[sd]?|required?|do not|don't|cannot|can't|may not|at most|"
                  r"at least|no more than)\b", re.IGNORECASE)
SIGNS = (
    ("retry", re.compile(r"\bretr(?:y|ies|ied|ying)\b|\bbackoff\b|\bmax_?attempts\b", re.IGNORECASE)),
    ("sleep", re.compile(r"\b(?:time\.)?sleep\s*\(|\bsleep\s+[0-9.]+|\busleep\b|\bThread\.sleep\b|\bsetTimeout\s*\(|"
                         r"\bwait_for_timeout\b|\btime\.Sleep\b")),
    ("catch-all", re.compile(r"\bexcept\s*:|\bexcept\s+\(?\s*(?:Base)?Exception\b|"
                             r"\bcatch\s*\(\s*(?:\.\.\.|(?:Exception|Throwable|Error)(?:\s+\w+)?|\w{1,5})?\s*\)|"
                             r"\bcatch\s*\{|\brescue\s*(?:=>|$)|\|\|\s*true\b|On Error Resume Next")),
    ("skipped test", re.compile(r"\b(?:pytest\.mark\.skip\w*|pytest\.skip|unittest\.skip\w*|skipTest|xfail)\b|"
                                r"\b(?:it|test|describe)\.skip\b|\bx(?:it|describe|test)\s*\(|\bt\.Skip\w*\(|"
                                r"#\[ignore\]|@(?:Disabled|Ignore)\b")),
    ("time limit", re.compile(r"(?=.*[0-9])(?:\btime_?outs?\b|\btime[ _-]?limit\b|\bdeadline\b|--timeout\b)",
                              re.IGNORECASE)),
    ("looser expectation", re.compile(r"\b(?:approx|assertAlmostEqual|toBeCloseTo|isclose|allclose)\b|"
                                      r"\b(?:rtol|atol|tolerance|epsilon|places|delta)\s*=")),
    ("workaround words", re.compile(r"(?<![a-z])work[-_ ]?arounds?(?![a-z])|(?<![a-z])hack(?:s|y)?(?![a-z])|"
                                    r"\btemporar(?:y|ily)\b(?!\s+(?:files?|dir(?:ectory|ectories|s)?|folders?|copy))|"
                                    r"\bfor\s+now\b|\buntil\b.*?\b(?:is|are|gets?|been)\s+fixed\b", re.IGNORECASE)),
    ("todo", re.compile(r"\b(?:TODO|FIXME)\b|(?<![\w-])XXX(?![\w-])")),
    ("commented-out check", re.compile(r"^\s*(?:#|//|/\*|\*|--)\s*(?:assert\w*\b|expect\s*\(|self\.assert\w*|"
                                       r"(?:async\s+)?def\s+test|func\s+Test|(?:it|test|describe)\s*\(|"
                                       r"t\.(?:Error|Fatal)f?\s*\()")),
)
# A comment line in code: #, //, /* and a block comment's *, --. Not an attribute (#[test]), a shebang (#!) or a
# C preprocessor line.
COMMENT = re.compile(r"\s*(?:#(?![\[!])(?!\s*(?:include|define|if|ifdef|ifndef|elif|else|endif|pragma|undef)\b)|"
                     r"//|/\*|\*(?!/)|--\s)")


class Removal(NamedTuple):
    """A test, an assertion or a document rule the round took out: its kind, file, old line, a name (a test's)
    and the line's text."""

    kind: str
    path: str
    line: int
    name: str
    text: str


class Sign(NamedTuple):
    """An added line that looks like a workaround: what it looks like, where, and its text."""

    kind: str
    path: str
    line: int
    text: str


def _flat(text: str) -> str:
    """A line as a move is matched: list and quote markers, backticks and spacing dropped, lower case."""
    text = re.sub(r"^[\s>#*|+-]*(?:[0-9]+[.)]\s*)?", "", text).replace("`", "").replace("*", "")
    return " ".join(text.lower().split())


def _doc(path: str) -> bool:
    return path.lower().endswith(DOCS)


def rule_file(path: str, book: frozenset = frozenset()) -> bool:
    """Whether a changed file is one of the project's rule files: an agent-instruction file (AGENT_FILES by name,
    or a document under AGENT_DIRS), or a page of the project's book (book: their paths from the code root, as
    book_paths gives them)."""
    low = path.lower()
    named = low.rsplit("/", 1)[-1] in AGENT_FILES
    return named or (_doc(path) and AGENT_DIRS.search(low) is not None) or low in book


def book_paths(home: str, root: str) -> frozenset:
    """The book's pages (records.book) that lie inside the code root, as paths from it, lower case; a page outside
    it, or in the council home (which no round diffs), is left out."""
    import os
    from council.records import book
    top, council = (os.path.normcase(os.path.realpath(where)) for where in (root, home))
    out = set()
    for page in book.pages(home):
        whole = os.path.normcase(os.path.realpath(page.path))
        if whole.startswith(top + os.sep) and not whole.startswith(council + os.sep):
            out.add(whole[len(top) + 1:].replace(os.sep, "/").lower())
    return frozenset(out)


def removals(found: list[diff.File], book: frozenset = frozenset()) -> list[Removal]:
    """The tests, assertions and rules taken out: a deleted test file as one; else each removed line that defines a
    test, asserts, or (in one of the project's rule files, rule_file) states a rule, unless the same words were added
    anywhere in the round (a move, not a removal). In code, an added comment is no move: `# assert f() == 2` turned
    the check off."""
    kept = {_flat(line.text) for file in found for line in file.added
            if _doc(file.path) or not COMMENT.match(line.text)}
    out = []
    for file in found:
        if file.deleted and TEST_PATH.search(file.path):
            out.append(Removal("test file", file.path, 1, file.path.rsplit("/", 1)[-1], ""))
            continue
        for line in file.removed:
            flat = _flat(line.text)
            if not flat or flat in kept:
                continue
            kind, named = _kind(file.path, line.text, book)
            if kind:
                out.append(Removal(kind, file.path, line.number, named, line.text.strip()))
    return out


def _kind(path: str, text: str, book: frozenset = frozenset()) -> tuple[str, str]:
    """What a removed line was: ('test', its name), ('assertion', ''), ('rule', '') or ('', '')."""
    if rule_file(path, book):
        return ("rule", "") if RULE.search(text) else ("", "")
    if _doc(path):
        return "", ""
    defined = TEST_DEF.search(text.strip())
    if defined and (defined.start() == 0 or TEST_PATH.search(path)):
        return "test", next((group for group in defined.groups() if group), "")
    return ("assertion", "") if ASSERTION.search(text) else ("", "")


def unlisted(found: list[Removal], removed: str, none: bool) -> list[Removal]:
    """The removals the head's Removed line doesn't name: all of them under 'none'; else each whose file (its path
    or its name) and, for a test, whose test name the line doesn't hold."""
    if none:
        return found
    words = removed.lower()
    out = []
    for item in found:
        named = _names(words, item.path) or _names(words, item.path.rsplit("/", 1)[-1])
        if item.kind == "test" and item.name:
            named = named or _names(words, item.name)
        if not named:
            out.append(item)
    return out


def _names(words: str, name: str) -> bool:
    """The words hold the name as a word of its own: pay.py is not named by test_pay.py, nor a.py by src/a.py."""
    return re.search(r"(?<![\w./-])" + re.escape(name.lower()) + r"(?![\w/-])", words) is not None


def signs(found: list[diff.File]) -> list[Sign]:
    """Each added line of code (not a document) that retries, sleeps, catches everything, skips a test, sets a
    time limit, loosens an expected value, says it is a workaround or for now, or leaves a TODO; and an assertion
    changed in place, which may have been loosened."""
    out = []
    for file in found:
        if _doc(file.path):
            continue
        asserted = any(ASSERTION.search(line.text) for line in file.removed)
        gone = {_flat(line.text) for line in file.removed}
        for line in file.added:
            kinds = [kind for kind, pattern in SIGNS if pattern.search(line.text)]
            if asserted and ASSERTION.search(line.text) and _flat(line.text) not in gone:
                kinds.append("changed expectation")
            out += [Sign(kind, file.path, line.number, line.text.strip()) for kind in kinds]
    return out


def outside(files: list[str], paths: list[str]) -> list[str]:
    """The changed files in none of the slice's paths: not the path itself, under it as a folder, matching it as
    a pattern, or (a bare file name) named by it."""
    def inside(path: str) -> bool:
        for given in paths:
            folder = given.rstrip("/")
            if path == folder or path.startswith(folder + "/") or fnmatch.fnmatchcase(path, given) \
                    or ("/" not in given and path.rsplit("/", 1)[-1] == given):
                return True
        return False
    return [path for path in files if not inside(path)]
