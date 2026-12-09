"""The permission rules council-init offers a project, kept here once: `council doctor permissions` prints them as the
block to paste into `.claude/settings.local.json`, and `council doctor` names the ones a project that has the
council's rules at all is missing (an older setup, before a command joined the list), so each of those stops on a
prompt no more. Two rules and two working folders name this machine's paths: the council home by its real path
(`council home rule`: the relative rule misses it from a linked worktree) and the builders' copies folder,
<tmp>/council-copies (D82), where a builder writes the code of its task; without them each of its edits asks first.

Left off on purpose: `council gate`, `changed`, `cap` and `correct` (their prompts are the user's checkpoints).
`council patch` is on it whole: a builder saves, holds and takes up rounds in its own window, where a prompt would
stop the round, and the command moves only the diffs the run itself saved.
"""
from __future__ import annotations

import json
import os
import re

from council import git
from council.commands import cli
from council.commands.doctor import Doctor

FILES = (".claude/settings.local.json", ".claude/settings.json")
COMMANDS = ("run", "state", "seat", "index", "check", "ask", "prior", "memory", "gates", "map",
            "doctor", "home", "fingerprint", "status", "evidence", "repair", "version", "context", "tree",
            "patch", "init", "book", "restore")
RULES = ("Edit(.council/**)",) + tuple("Bash(council %s:*)" % command for command in COMMANDS)
EVERY = re.compile(r"Bash\((bash \*bin/)?council(:\*| \*|\*)\)")      # one rule for every council command


def fallback(rule: str) -> str:
    """A rule in the form for a machine where `council` isn't on PATH: Bash(bash *bin/council run:*)."""
    return rule.replace("Bash(council ", "Bash(bash *bin/council ", 1)


def folders() -> list[str]:
    """This machine's folders the council writes in outside the project: its home's real path and the copies folder."""
    from council.records import copies
    from council.records import home as where
    return [where.council_home(), copies.root().as_posix()]


def local() -> list[str]:
    """The Edit rules for folders(), in the form Claude Code matches (council home rule)."""
    from council.commands import home
    return [home.rule(folder) for folder in folders()]


def block() -> str:
    """The rules as the JSON block council-init offers: the allow list, and folders() as working folders."""
    return json.dumps({"permissions": {"allow": list(RULES) + local(), "additionalDirectories": folders()}}, indent=2)


def allowed(root: str, key: str = "allow") -> list[str] | None:
    """The project's allow rules (or another permissions list, by key) from its Claude Code settings files; None when
    no file holds any council rule."""
    found: list[str] = []
    rules: list[str] = []
    for name in FILES:
        try:
            with open(os.path.join(root, name), "rb") as handle:
                data = json.loads(handle.read().decode("utf-8-sig"))
        except (OSError, ValueError):
            continue
        held = data.get("permissions", {}) if isinstance(data, dict) else {}
        for into, field in ((found, key), (rules, "allow")):
            listed = held.get(field, []) if isinstance(held, dict) else []
            into += [one for one in listed if isinstance(one, str)] if isinstance(listed, list) else []
    return found if any("council" in rule for rule in rules if rule.startswith("Bash(")) else None


def unlisted(given: list[str]) -> list[str]:
    """The folders() a project's additionalDirectories lacks, compared as real paths (slashes and case as the system
    reads them, a short 8.3 name or a link as the folder it names)."""
    def same(path: str) -> str:
        return os.path.normcase(os.path.realpath(os.path.expanduser(path)))
    have = {same(path) for path in given}
    return [folder for folder in folders() if same(folder) not in have]


def missing(rules: list[str]) -> list[str]:
    """Today's rules a project's allow list lacks, in the form the project uses (the fallback form when it has only
    that one)."""
    if any(EVERY.fullmatch(rule) for rule in rules):
        rules = rules + [rule for rule in RULES if rule.startswith("Bash(")]
    plain = any(rule.startswith("Bash(council ") for rule in rules)
    lacking = [rule for rule in list(RULES) + local() if rule not in rules and fallback(rule) not in rules]
    return lacking if plain else [fallback(rule) for rule in lacking]


def report(doc: Doctor) -> None:
    """A warning naming, as lines to paste, the council rules a project with some of them lacks."""
    root = git.text(".", "rev-parse", "--show-toplevel") or doc.root
    rules = allowed(root)
    lacking = missing(rules) if rules is not None else []
    if lacking:
        doc.warn("the project's Claude Code permission rules lack %d council rule(s) council-init offers today, so "
                 "each of those calls asks first: %s" % (len(lacking), ", ".join(lacking)),
                 "add to permissions.allow in .claude/settings.local.json: %s (council doctor permissions prints "
                 "the whole list)" % ", ".join('"%s"' % rule for rule in lacking))
    folders_lacking = unlisted(allowed(root, "additionalDirectories") or []) if rules is not None else []
    if folders_lacking:
        doc.warn("the project's Claude Code settings don't list %s as working folder(s), so a builder writing its "
                 "report or its copy's code there asks first" % ", ".join(folders_lacking),
                 "add to permissions.additionalDirectories in .claude/settings.local.json: %s (council doctor "
                 "permissions prints the whole block)" % ", ".join('"%s"' % one for one in folders_lacking))


def main(args: cli.Args, words: list[str]) -> int:
    """council doctor permissions: the whole list, as the block to paste."""
    cli.no_words("doctor permissions", words)
    cli.say(block())
    return 0
