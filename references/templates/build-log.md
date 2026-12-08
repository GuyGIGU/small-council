# The build log — `<home>/logs/<YYYY-MM-DD>-<slug>.md`

council-implement's Chair writes the header from this file at Convene (step 5) and appends a task's
three lines after every task (Build, step 6). The log is tracked by git: it is the build's record
months later.

```
---
(kind: log, with the run's title, areas and date)
---
# Council Implementation Log — <feature or review title>
**Your request:** `.council/asks/<file>` — "<its first ~12 words>…"
Input: `<the plan, review or post-game, repo-relative>` · Run: <run folder> · Restore point: <council restore point's commit> · Baseline: <gate results before any change>

## Your request
| Part | You asked | Verdict | How it was shown |
|---|---|---|---|
| 1 | "<its quote, word for word>" | <filled at Deliver> | <filled at Deliver> |

## Notes for later tasks
- <area>: <a fact a later task needs> (task <n>)        ← at most ~12; read first after a reset

## Task <n>: <title>
Files: `path` — <what changed and why, one line each>
Proof: change | preserve | gates only — <the check, and its saved outputs> · Gates: ✅ tests ✅ lint (or ❌ + what happened)
Ruling: <what you decided instead of stopping> — <why> — <cost if wrong>   (omit if none)
```

**`## Your request`** holds the parts (D80), written at Convene with the header: the owner's request
(the file `council state ask=` names, and ask.md's own words) split into numbered parts, one
requirement each, each quoting it word for word, by council-postgame's rule
(`skills/council-postgame/SKILL.md`, section 2, step 3), here in this table, not in synthesis.md.
Fix mode has no parts (the findings are the record): write `none — fix mode`. The brief's `Parts:`
line is this table's first two columns. At Deliver each row gets its verdict from your own check
of the pair's lines (`verify-self.md`, after the fix round): `built`, `partly`, `not` or `can't
tell`, and `not — lost in planning` for a part no task's Serves line quotes (never built without
the owner: it is one of Your decisions). How it was shown names the run, the test or the code.

It closes with these sections:
- **Pre-existing issues** (fixed, or left on the user's ruling — never yours), and what went to
  known problems
- **`## Shortcuts and concessions`** — required, never omitted. One line per shortcut:
  `- <date> — <what I did instead> — <path> — <why> — <what undoing it would take>`, or the single
  word `none`. Logs are tracked by git, so this is the one place the pile stays visible months later;
  `council run close` warns when a build log has no such section.
- **`## Converge`:** `| Task | Done when | Result | Evidence | Proof |`, one row per task, written
  from the check at the end (the reader's and the runner's files, and your own check of their
  items): Result `met`, `partly met` or `not met` (after the fix round, `partly met → met`);
  Evidence how it was shown; Proof council check's verdict for the task. The closing card and
  `council tree` read this table.
- **Ready for review:** every file created or modified, which is the next review's target.

Plain English: what changed and why, never pasted code.
