# Builders together

How council-implement runs a wave: two or three tasks built at once, each builder in its own copy of
the project (D82). The build page sends you here when `council tree`'s `may start together:` line
names more than one task. With one task in it, or `- builders at once: 1` in the config, build as
the build page's section 3 says: one builder at a time in the code root.

## Which tasks go together

The helper decides, by one rule: a task is ready when every task its `Depends on` names is done and,
when it was built in a copy, joined onto the code root; two ready tasks may run together only when
neither depends on the other, directly or through a chain, and their `Touches` cells share no file.
A folder overlaps every file under it; an entry that is no path (`one scenario`, `the tests`), an
empty cell, or a task with no Touches row, overlaps everything; a lockfile (`package-lock.json`,
`poetry.lock`, `go.sum` …) or anything under a `migrations` or `migrate` folder overlaps every other
task. At most the config's `- builders at once:` (1, 2 or 3; 3 without the line) go out together.
`council tree` prints the next wave; `council seat task-<n> queued` refuses one that may not join
the builders already out and says why (over the limit, a dependency, a shared file, no copy), and
refuses a task whose dependency is done but not joined, naming `council patch apply <n>`.

## The wave, step by step

1. **A copy for each task of the wave:** `council copy make task-<n>`, one per task, before any is
   queued. Each is a git worktree outside the project, under the system's temporary folder
   (`<tmp>/council-copies/<run id>/task-<n>`, recorded in `copies.tsv`), made from the files as
   they are now, uncommitted work included. It holds the project's tracked and unignored files; the
   ignored files the checks need are brought in: those the project's `.worktreeinclude` names (one
   glob per line), else `.env` and `.env.*` at its top. With `- copy setup: <command>` in the config
   (`npm ci`, `uv sync`), that command runs once in each new copy, its output kept in
   `<run>/gates/task-<n>/copy-setup.txt`; a failure refuses the copy and names the output. With no
   setup line, a project whose checks need installed packages or a build pays a full install or
   build in each copy before its first check: say so in the estimate.
2. **Queue each:** `council seat task-<n> queued`, in task order.
3. **Dispatch every builder of the wave in ONE message**, one Agent call each, with the build
   page's orders (section 3, step 2), nothing added: `council context build task-<n>` tells each
   builder its copy is its code root, to run each gate there with `--seat task-<n>`, and what the
   tasks beside it touch: it changes none of their files, and stops with `NEEDS: <what>` when an
   interface they use must change.
4. **Record each:** `council seat task-<n> running agent=<id>`. Wait for the notifications; never
   poll. On each return, its line as the build page's section 3, step 3 says, then
   `council patch show <n>` and the report's `Noticed:` lines, never the diff.
5. **Join each round onto the code root, in task order:** `council patch apply <n>`. It merges the
   round three ways onto the files as they are now, records the join and drops the copy. It judges
   the files the round wrote, not only its Touches: a file outside them that another task of the
   wave wrote or names is a clash, and each such file is recorded in the run (`copy.leaked`, which
   the report names). A clash changes nothing and names the files: `council copy drop task-<n>`,
   then build that task again after the wave, alone in the code root
   (`council seat task-<n> queued`). An `UNWRITTEN <path>` reply (the harness refused the report's
   write): save the rest there verbatim, then `council patch save <n>`, which saves the round from
   the task's copy. A builder that stopped (`NEEDS:`, `BLOCKED:`) is handled as
   section 4 of the build page says, and never resumes in the copy it stopped in: recording its
   `NEEDS:` stop holds its edits in no round (`patches/T<n>-held.patch`) and drops the copy. Once the
   decision is on record, or the fix task is built and joined, the task resumes on the joined files:
   `council copy make task-<n>` for a fresh copy (or queue it alone in the code root), and its
   next builder puts the held edits back there first (`council patch apply <n> --held`, which the
   pack names).
6. **The checks after the wave:** `council gate --all` once, in the code root, with every round of
   the wave joined. A gate green before the wave and red now is diagnosed, not guessed:
   - Run that gate once more (`council gate <name>`): green now is a flake; say so in the log and go
     on.
   - Still red: take the wave's joined rounds back last-first with `council patch revert <n>`,
     running only that gate after each, until it is green: the last round taken back is the
     culprit (still red with only the first round on: the first is). Put the others back with `council patch apply <n>` (each joins again), then the
     culprit's own, so the code root holds the whole wave again.
   - The culprit's task goes to a fresh builder, in the code root, its `Start:` naming the gate and
     its output; the repair limit counts per task as always.
   - With three tasks this costs at most two extra gate runs beyond the flake check.
7. **Log each task** of the wave (the template's three lines), then `council state next=…` and the
   status line, as section 3, step 6 says. Commits on: one commit per task, in task order, each
   holding only the files its `council patch show <n>` lists, and only once the wave's mandatory
   gates pass.

Then `council tree` again for the next wave.

## The cost and the time

- **Time:** a wave costs about one task's time, so the estimate counts waves, not tasks:
  `- tasks take:` per wave, the checks after each wave; `council status --line` does the same.
- **Checks:** builders edit together, but their gates run one at a time across the copies: a gate
  in a copy waits for the one running (up to 20 minutes, said once), so two test suites never share
  a port, a database or a cache. `- copy gates: together` in the config lets them run at once.
- **Agents:** one builder per task, as before, but several at once. On the owner's go, record
  `council cap allow <2 × the tasks + 2> --user-said "<their words>"` (a fix round and the pair
  included), so the agent cap does not stop a wave halfway.
- **Close:** `council run close` removes every copy left and its ref; a run closed `paused` keeps
  them for its resume. A complete close is refused while a copy holds edits no round has or a round
  not joined, naming `council patch save <n>` and `council patch apply <n>`; an abandoned close keeps
  that work as patches in the run before it removes the copies.

## What the helper records

- `<run>/copies.tsv`: `seat path commit tree made`, one row per copy; the ref
  `refs/council/copy/<run>/task-<n>` keeps each copy's first commit. Copies made from the same files
  share their tree: that is the wave the pack and the join read.
- A gate run in a copy writes under `<run>/gates/<seat>/` (the task's own `before-<n>` and
  `after-<n>` stay in `gates/`), takes `gates-<seat>.lock` and then waits for `gates.lock` (only
  `gates-<seat>.lock` under `- copy gates: together`), and its event carries `copy=<seat>`; the
  audit judges "checks one at a time" per root. Its repair record is read from those outputs and
  that event, and its repair trail is the copy's own: one task's pass never closes another's.
- A round built in a copy is joined, never applied as-is: `patches/T<n>-<r>-joined.json` records
  it, with the code root's tree it stands for (the round merged onto the last saved or joined
  round), so an edit made in the code root outside any round is still named as one, and
  `council patch` counts the join, so no "changed outside a saved round" notice follows for its own
  files. `council patch revert <n>` takes a joined round off; a copy's round never joined is refused.
