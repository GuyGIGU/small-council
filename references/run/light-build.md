# A Light build

The smallest depth (D83): you, the Chair, do the work yourself, about the cost of a plain session.
No designer, no builder agent, no reader, no runner, and no plan run. It is a Solo build (D42) with
the reader's and the runner's rows skipped. It keeps what makes the council worth having: the
owner's words in `ask.md`, split into numbered parts (D80); a restore point; the project's checks
after each task; your own check of every part, with evidence from the code and a run; and the
report with its undo line.

## When

Picked from the work, never by the owner, when all of these hold: **two tasks at most**, a
**handful of files**, **one existing way** (the map's row for the job, extended), **nothing hard to
undo** (no stack, data format or schema, public interface or migration), and **no new design or
fork**. `/council` picks it at its depth step; council-implement offers it at its quote for review
findings or post-game gaps of that size. Anything bigger is Small or the full path.

## 1. Open

1. `council run status`, as council-implement's section 1, step 1 says.
2. `council run open council-implement`. At once, `<run>/ask.md`: `# Ask — <title>`, the source
   line (from /council `source: said at the time (/council)`; from council-implement, as its
   section 1, step 4 says, with `council state input=<the review or post-game>`), and under
   `## In your words` the owner's message, exactly as typed.
3. **The plan** (`run-plan.tsv`): size `solo`; `estimated-tokens` your own figure (below); the
   reader's and the runner's disposition `skipped`, why `Light: the main session checks each part
   itself (D83)`, their context and budget rows deleted; no `task-<n>` rows. `council run plan
   check`.
4. **The tasks**, one or two, to `<run>/tasks.md` under `## Task Sequence` in the plan's task
   format (`${CLAUDE_PLUGIN_ROOT}/references/run/run-plan.md`, Plan tasks): each with Serves
   quoting the part it builds, Owner, Touches, Depends on and Done when, a behaviour line the owner
   can check. From a review: its selected findings, as council-implement's input says.
5. **The log**, from `${CLAUDE_PLUGIN_ROOT}/references/templates/build-log.md`, with the parts in
   its `## Your request` table by the rule it names (fix mode: `none — fix mode`, and the findings'
   behaviour lines stand in for the parts below).
6. **The quote and the one question**, before any change: the behaviour lines, one per line; each
   part no task covers, as the log's template words it (*Not in this plan*); the branch; the cost,
   by you alone on the session's model (by name). Tokens: about 100k a task, could reach 200k,
   said as a default. Time: about 10 minutes a task, plus `- checks take:` (else
   5 minutes, said as a default) before the first change and after each task. Offer the bigger
   check once, in the cost line: *"Build these, on <branch>? About <n>k tokens and <m> minutes,
   all by me; say 'full council' for a reader and a runner on it too (about 500k and 15 minutes
   more)."* Never the default branch without a yes. Their yes is the approval (D9): `council state
   decision="<their words>"`. 'Full council': the reader's and the runner's rows back, size `squad`,
   their 500k added, `council run plan check`; you still build, and section 3 below becomes
   council-implement's section 5.

## 2. Build

1. council-implement's section 2, steps 1 to 3: `council state phase=prepare`, `council restore
   point`, the checks before the first change and the baseline, a red start never waved through.
   Then `council state phase=build`.
2. Each task: `${CLAUDE_PLUGIN_ROOT}/references/run/builder-rules.md` yourself, to its return. Its
   step 1's orders are yours already: you wrote the task and read the book; read the code it rests
   on. **Every task records its before-and-after pair** (`council gate before-<n>` / `after-<n>`):
   no runner breaks the behaviour later, so the pair is what shows the check can fail. Then the
   report and `council patch save <n>`.
3. council-implement's section 3, steps 5 and 6: `council gate --all`, the task in the log, the
   commit when commits are on.
4. A choice that is the owner's (builder-rules.md, When you stop instead): ask them in one line,
   with your recommendation, and record their words with `task=<n>`.

## 3. Prove — your own check of each part

1. `council state phase=challenge`. For each part (fix mode: each behaviour line), open the code
   that does it and run what shows it (the task's `after-<n>`, the project's checks, or the command
   a person would run). Write `<run>/verify-self.md` (`# Self-check — <run>`, then
   `| # | Item | Verdict | Evidence |`): the part, MET, PARTLY MET, NOT MET or CAN'T TELL, and the
   evidence as `path:line` and the command with its output line. Never a verdict without both.
2. A part below MET that a task covers: one fix round, by you (council-implement's section 5,
   step 6), then `council gate --all --at verify`. One no task covers goes under Your decisions.
3. `council seat chair done agents=0`.

## 4. Report and close

council-implement's sections 6 and 7 as written: `council check`, the log, the report in its shape
(Works now speaks in the parts and how each was shown), the Undo line, the book, the close. Not
proved also says, once: *no second agent read or ran this change (Light)*. The Cost line: the spend
`council status` prints against the quote.

## Found on the way: Light ends

A bug the request rests on (shown by a run), a real fork, anything hard to undo, or a third task:
stop editing, and bring the owner one question with what you found and the new quote.

- **A bug or a third task:** council-implement's bug-first rule (section 4) for a bug; on their go,
  the reader's and the runner's rows back (size `squad`), a `task-<n>` row per task not yet built,
  `council run plan check`, and the build goes on by council-implement from section 3.
- **A fork or anything hard to undo:** it needs a design first. `council ask save`, then
  `council run close --status abandoned` (what was built stays; `council restore show` takes it
  back on the owner's word), and `/council` from its step 1 at the depth the work now has, the plan
  run continuing the request (`council state ask=<the filed request>`).

## Resume

An open council-implement run whose plan is `solo` with the reader and the runner skipped is a
Light build: carry on here, from the step its phase names.
