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
line is this table's first two columns. The parts are split once, here, and never split again:
from then on only their verdicts change.

**Before the build, the parts against the plan.** With the table written, find the task that
covers each part: a part is covered when a task's Serves line quotes it, or its Done when's
`part <#>: "<quote>"` names it (a post-game's next tasks carry their part there, with no Serves
row). A part no task covers, or one an owner's decision recorded later (in the plan, or under
ask.md's `## Later, in your words`) dropped or changed, goes in the build's quote and approval
question (council-implement, section 1, steps 6 and 7), one line each:
*Not in this plan: <#> "<quote>" — add a task, or leave it out?* The owner decides before
anything is built. Their answer is a `council state decision=`; a part they add becomes a task in
the plan's `## Task Sequence`, in its format, its Serves line quoting the part, before task 1; a
part they leave out keeps its row, its Verdict `left out — your decision <date>` from then on.

At Deliver each other row gets its verdict from your own check of the pair's lines
(`verify-self.md`, after the fix round): `built`, `partly`, `not` or `can't tell`, and `not — lost
in planning` for a part no task covers that the owner was not asked about (never built without
the owner: it is one of Your decisions). A part a task covers that the build missed is lost in
building: a confirmed item for the one fix round. How it was shown names the run, the test or the
code.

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
