# What follows a build's report

council-implement's Chair reads this file at Deliver, before the report is written
(`skills/council-implement/SKILL.md`, section 6, step 1): the report's rules, its pictures, how
open items close, and the one next step it ends with, then commit, push and PR. Every other mode's
page points at The one next step below: it is the ending of every run's report, not only a build's.
Nothing here applies before Deliver. Since 2026-11-19 the report of the redesign's section 8 (Works
now, Does not work, Your decisions, Not proved, Noted for later, Cost, Undo) replaces the
eight-line receipt this file used to hold (D58); its rules stand where the report keeps them:

- Works now and Does not work speak in the parts of the owner's request (D80; the log's
  `## Your request`): *You asked "<quote>" → built*, and how it was shown, under Works now; *→
  partly* and *→ not* under Does not work, each with what the owner would notice. A part the owner
  left out before the build (the log's Not in this plan) is *→ left out, your decision* under Does
  not work, and not asked again. A part lost in planning (no task covered it, and the owner was not
  asked) is also one of Your decisions: building it is a follow-up on the owner's word. Fix mode
  has no parts: each behaviour line and how it was shown.
- A task that is partly met or blocked is never counted as working: it goes under Does not work,
  with what the owner would notice. A task stopped by the repair limit is blocked.
- A red mandatory gate or a known regression is never hidden behind a clean Works now.
- `council check`'s three lines (Checked by machine, Your decisions, Not proved) are copied word for
  word: add to them, never cut. A standing red start adds exactly one clause.
- Cost labels helper-only usage as such; never imply it includes the Chair or the whole session
  when those figures are unavailable.
- A shortcut is one of these, not a vibe: a hardcoded value, a skipped case, a swallowed error, a
  loosened or disabled check, a test that asserts less than the behaviour, a TODO left behind, or a
  fix whose only proof was a throwaway command. Each is one of Your decisions, and goes in the log's
  `## Shortcuts and concessions`. A guardrails task's both-ways proof
  (`${CLAUDE_PLUGIN_ROOT}/references/guardrails.md`) is evidence, not a shortcut.
- The Undo line's commands are never run without the owner's word.

### Pictures

A behaviour line the owner can see on screen: start the old and the new end (the runner's clones)
where the project can be started, take a picture of each with the session's browser or screenshot
tool, save them as `<run>/pictures/before-<n>.png` and `after-<n>.png`, and link them under Works
now. No way to start it or no picture tool: Not proved says so.

## What follows the report

### Open items

**No commit, push or PR question while anything is left open.** The open items are what is still
wrong after the build's one fix round (the build page, section 5, step 6). That round takes every
confirmed item the change introduced, with no question; an item left after it is open until the
user ruled on it.
- **No second pass** (D11): each open item goes in the report under Does not work, and as a
  consequence under Your decisions (D62): what happens if nothing is done, the recommendation
  first, whether it can be undone. Fixing it is a follow-up, on the user's word, never another
  round here; "later" is the user's ruling, never yours.
- **Noted for later is never offered as fix now or later:** each line goes to known problems with
  `council book note` (D55); the report shows five at most.
- A data-loss hazard still gets its own line to the user the moment you find it.
- The config's `- open items:` line is still read and changes nothing in a build: the fix round
  never asks, and nothing is fixed after it without the user's word.

### The one next step

Every council run's report ends with one line, *Next: <the step>*, a yes/no the owner can answer in
a word: the step you recommend, never a menu, never two. The first that holds:
1. **Something is left open** (Does not work, Your decisions): its fix, on the owner's word; for a
   review or a health pass, building the fix with council-implement. Never commit, push or PR yet.
2. **A build left work uncommitted or unpushed** (check `git status` and the branch against its
   remote): *"Next: commit and push <branch>?"*, the first answer offered; with the PR text too
   when the owner asked for a PR. A yes runs the steps below, in their order.
3. **The next step of the work it came from:** the plan's or the post-game's next task not yet
   built, a plan's build, research's suggested next mode, a post-game's next move.
4. **Nothing:** *"Next: nothing — it is done."*

### Commit, push and PR

Commit, push and PR stay questions under either setting: they are the one next step's answer
(above), asked last, on their own, once the reader and the runner are back, never beside a fix
question; on a yes, in this order:
1. **The freeze:** `council pushes` reads the config's `- pushes:` line (missing means `on`). Under
   `off`, or `off until <date>` before that date, the freeze holds push and PR only: commit as
   authorized, record the commit in the log, and stop; the report's Works now ends with the
   words it prints after the dash, the date included. The bash gate refuses the push meanwhile.
   From the date on, or for a word it can't read, it is `on`, and it says which.
2. **Fetch first:** `git fetch`, then `gh pr list --state all`. Say whether the base moved since
   the restore point and whether a related PR merged; no remote or no `gh`, say that instead.
3. **The PR text:** write it from the report (Works now, Does not work, Not proved, the Undo
   line), in the owner's terms; print `<run>/pr-body.md` for the user's edit or OK. The PR question comes only
   after that OK.

### No post-game, no review offer

A build offers no post-game (D80): it has checked the owner's own words already, part by part, and
the report says how each part stands. Nor does it offer a review: its reader and runner have read
and run the change. Both stay for work built outside the council, or when the owner asks.
