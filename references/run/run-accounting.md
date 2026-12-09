# Run accounting — what a run's numbers mean

A run records who worked, how many agents ran and what they reported using. Every reader (the
status widget, the close line, the ledger) says a number only as far as the record supports it.
Blank is unknown, never zero.

## Words

| Word | Meaning |
|---|---|
| **Seat** | A named slot of a run: one row of `seats.tsv` (`security`, `verify-3`, `task-4`). |
| **Agent run** | One agent the Chair started for a seat: an Agent tool call, or each agent a Workflow started — errored ones too, because they ran. A SendMessage resume of the same agent id is **not** a new agent run. A later pass of an agent already counted under another seat adds none. The Chair is never an agent run. |
| **Check** | One gate command (`council gate`), saved under `gates/` with a `gate.finished` event. A check is not an agent run and is never counted as one. |
| **Tokens** | The figure Claude Code reports for a finished agent run (`subagent_tokens` in its completion notification; a Workflow's notification gives one figure for all its agents), stored as whole tokens. |

**What the token figure measures.** Checked against real transcripts (a build run of September 2026), it
tracks the size of the agent's final context — not the sum of every call it made, and not a
bill. One verifier reported 160,360 while its 54 calls added up to 5.3 million. Compare runs with it;
don't price them with it.

**Nesting.** Workers, verifiers and builders cannot start agents (their contracts forbid it), so the
only nesting is a Workflow the Chair runs: its `agent_count` is its agent runs.

**Display is not storage.** "160k" is how a figure is shown. The stored value is the whole number
(160360). A figure is never rounded when stored, and a rounded figure is never accepted.

Every display uses one rule: round half up to a whole thousand below 995,000 tokens, and to one
decimal million at or above 995,000; omit a trailing `.0`. The progress and close lines and the status
card/text agree: 26,430,386 appears as `26.4M` everywhere (the close line prefixes estimated
totals with `~`), and 2,500 appears as `3k`. Only the display is
rounded; the stored totals and accounting bases stay exact.

The close line, the status card, text and JSON and the estimate event compare known exact
agent-token figures with the **agents' share**: `budget/run/estimated-tokens` less the plan's
`budget/run/chair-tokens` (the Chair's own reading and judging, which no seat records) — "about 18%
over the agents' 80k share". A plan that names no Chair share is compared with the whole estimate. A partial record says "at least";
unknown usage never becomes zero. An optional `budget/run/token-ceiling` is the owner's limit.
Passing either number emits one event, and passing the ceiling on an open run asks the Chair to stop
starting work until the owner says go. These token figures are context size, not a bill.

**The Chair's own work.** No seat records it. At `council run close` (and a pause) the helper reads the
transcripts of the sessions that drove the run (`council.commands.chair_usage`: the session the state names, and
each one a resume came from) and adds up how much the Chair's context grew in its own model calls while
the run was open, each call once. That is the measure an agent's figure uses (its final context size), so
the two compare; a cache rebuilt after an idle gap adds nothing, and agents' calls are left out (their
seats hold them). The figure is said with the close, recorded as a `run.chair_usage` event and shown on
the card, with the run's method load beside it: the bytes of the mode's one page (`method_bytes=`; D47 holds a
review's under 16,000). It is never added to the agents' total or compared with their share of the estimate. A session
with no transcript to read makes it "at least"; no Python or no transcript at all: nothing is said, and
nothing is guessed. Two runs open at once in one session each count the calls they share.

**The quote** (D84, extending D81). A complete close of a review, a plan, a research run, a health pass, a
post-game or a build that is not fix mode adds one row of its kind to the council home's `build-pace.tsv`:
the agents' tokens (only when every seat's figure is whole), the run's minutes (pauses left out) and the
Chair's own tokens above (only a whole figure), on the session's model (the one its transcript names, else
`inherit`). `council run open` quotes the next run of that kind on that model from the last 20 such rows and
writes the quote into the plan: `estimated-tokens` is the agents' middle figure plus the Chair's share, its
reason naming what the agents could reach (the 80th percentile) and how many runs it came from, and
`chair-tokens` holds the Chair's share on its own row: the middle of its measured share of the agents' tokens,
else 30% of them. It says the quote in one line, the minutes too once measured; the Chair tells the owner the
agents' figure and the Chair's own as two lines of one total. With no rows of that kind on that model the
default, said as one: a review 500k, a plan 250k, a research run 400k, a health pass 250k, a post-game 350k,
each the agents', plus the Chair's 30%. Rows on another model are never used. A build is quoted per task
(D81); its plan gets the Chair's share as a commented `chair-tokens` row, a percentage the Chair works out on
the builders' and the pair's figure, uncomments and adds to `estimated-tokens`. A paused or abandoned close
adds nothing.

## Where it is written

| File | What it holds |
|---|---|
| `usage.tsv` (0.14+) | Append-only: every dispatch (`kind` dispatched) and every usage report (`kind` finished), with `at`, `seat`, `agent`, `runs` and `tokens`. The audit trail. |
| `seats.tsv` columns `tokens`, `agents`, `reported` | Derived from `usage.tsv` on every `council seat` call: the seat's tokens, its agent runs, and how many of those reported usage. |
| `corrections.jsonl` | Evidence-backed corrections (`council correct`), laid over `seats.tsv` by every reader. `seats.tsv` itself is never edited. |

How `usage.tsv` becomes a seat's figures:
- **Per agent id, the latest report counts.** A resumed agent reports a running total (one verifier
  reported 413,657, was resumed, then reported 463,078 for the same agent). A later figure at least
  as large replaces the earlier one, so a repeated report never adds twice. A smaller later figure is
  taken as a count of its own and added.
- **A report with no agent id stands alone.** It cannot be matched: the same figures again for that
  seat are taken as a repeat and recorded once, and a different figure adds. Record the id at dispatch.
- **A dispatched id that never reported** counts as one agent run with no usage.
- **A seat with no agent on record** (no id, no report) has an unknown agent count — its `agents` cell
  stays blank, never 0. `agents=0` on a finished report is the one way to say that no agent ran (the
  Chair did the work).

`seats.tsv` holds the summary and `usage.tsv` its parts. A reader uses one or the other, never both.
The `seat.updated` event carries a seat's totals so far, so summing events counts twice.

## Recording (`council seat`)

- `agent=` takes the id the Agent or Workflow tool returned. A role name (`workflow`,
  `council-verifier`) is refused.
- `tokens=` takes one exact number: `159812`, `159,812`, `159 812`. It is refused when it holds two
  numbers ("12 tool uses, 45000 tokens"), a sign, an exponent, a decimal comma, a rounded figure
  (`160k`, `1.2M`), or anything under 1,000. No agent run costs less than that, so 160 is a slip, and
  the helper never guesses what it meant.
- `tokens=` and `agents=` come with a finished run (`done`, `failed` or `blocked`), once per agent
  run, with the notification's figure as given. A Workflow gives `agents=<agent_count>
  tokens=<subagent_tokens>`.
- A seat the Chair did itself, with no agent: `council seat <slug> done agents=0`.

## What may be said

| Basis | When | Said as |
|---|---|---|
| complete | every agent run's usage is known (reported or corrected) | a total, "~4.7M tokens across 39 agent run(s) on the close line; 4.7M on the card" |
| running | some seats are still working | "so far" |
| partial | a finished agent run has no usage report, or a seat has no agent on record | "at least …, N without a usage report" / "no agent on record for …" |
| older | a row written before 0.14 (no `reported` value) and not corrected | "not reliably recorded"; agent runs "at least N" |
| suspect | a figure under 1,000 tokens for an agent run | not shown; the seat is named |
| none | no agent run on record | nothing to cost |

- **The close line** (`actual:` in `session-state.md`) uses the same bases.
- **The close's audit names each seat that was an agent run with no token figure** (the `Token
  figures` item, a FAIL, from `records/usage_gaps.py` over the per-seat rule above: a basis of
  partial, missing, unrecorded or suspect; the Chair's own seat, a seat declared `agents=0` and a seat
  still working are not). It says why when the record shows it: no agent id recorded, a finished agent
  with no usage report, one of several without, a figure under 1,000. `council correct` with the
  source puts it right; the saved `<run>/audit.md` is the close's own reading, and `council run audit`
  reads the run as it stands.

## Correcting a record (`council correct`)

`council correct <seat> tokens=<exact> agents=<exact> evidence="<source>"` appends a line per field to
`corrections.jsonl`: the value as recorded, the exact value, and where the evidence is (a transcript
file and line, a message id). It refuses a rounded figure, a figure under 1,000 other than 0, an
unknown seat, and a missing source.
- A seat no agent ran for (the Chair did the work) is `tokens=0 agents=0`.
- A later pass of an agent counted under another seat gets `agents=0` and the difference between that
  agent's consecutive reports.
- An agent run that never got a seat row is added with `unrecorded=yes` (both figures, a new slug).
  Every reader counts it as a done seat; `seats.tsv` is not touched.
- Only an exact figure the source shows is a correction. 160 is never read as 160,000 because it
  looks small.

Tool calls: `tools=<tool_uses>` on a report goes to `tools.tsv` (per agent id the latest figure, as for
tokens); the seat's line shows it against the plan's `budget/<slug>/tool-calls`.

A closed run (complete or abandoned) takes no more agent reports: a late agent's figure goes through
`council correct`, which also refreshes the run's ledger rows. It still takes the Chair's own record
(`council seat <chair> done agents=0`, for the plan's Chair) and a seat left working marked failed — or
skipped, if it never started. A run closed
complete before Deliver may be closed again as abandoned, which takes its rows out of the ledger.

## The stop at the limit

A hook (`hooks/agent-gate.sh`) runs `council cap check` before every Agent, Task or Workflow call.
Each call it lets through is one agent start of the run this session drives (`agent-starts.tsv`), so
an agent counts from its start, before the Chair records it. Every agent started while the run is open counts,
an ordinary one (Explore, general-purpose) as well as the council's own: the cap is the run's spending stop,
and every agent spends. A Workflow is one start, however many
agents it runs: once its `agents=N` report is recorded, its other N - 1 are added to the starts. The
stop counts the larger of the agent runs recorded and those starts, so an agent recorded later is not
counted twice, and agents started after a Workflow are not hidden by its count. Agents recorded
before the run's first counted start (a run resumed from an older version) are carried into the
starts as one `before:<n>` row. While an in-progress run has used
its agent cap, or its known tokens passed its ceiling, the call is refused, and Claude is told to ask
the user. Their go, in their words, is recorded with
`council cap allow <n> --user-said "…"` (`cap-allowances.tsv`, and a `run.cap_allowed` event): n more
agent runs may start before the stop holds again. `council cap` shows where a run stands. The status
card, text, `--line` and JSON (`usage.limit`) read it the same way: "Stopped at the limit — waiting for
your go" while stopped, "Your go allows up to 13 agent runs" once a go covers the next agent. A torn
or garbage last row of `cap-allowances.tsv` is passed over: the last readable row counts. Limits:
- A Workflow that is already running isn't stopped: the agents it starts are not checked, so one
  started below the cap can pass it.
- Starts are counted only for the one run this session drives by its recorded session id. With no
  session id, or two runs open alongside, a start is checked but not counted, and the count waits for
  the Chair's records.
- A run opened before plans and agent limits (no `plan-schema` in its state) is never stopped;
  `council cap` and the seat notes say when it passes the cap.
- A run driven by another session doesn't stop this one. A run that recorded no session stops every
  session on its working tree.
- While a run is over its limit, the hook also refuses agents that have nothing to do with the council.
- The card shows its own run's stop. The hook checks every in-progress run the session may be
  driving, so another open run's stop can refuse an agent while this card reads not stopped.

The same hook holds the council's own agents to the record. A call whose `subagent_type` is
`small-council:council-worker`, `small-council:council-verifier` or `small-council:council-builder`
is refused when no run is open for it (in progress on this tree, or driven by this session), when the
run folder its message names is closed or paused, when the seat it names — a `Seat: <slug>` line, else
the `seats/<slug>.md`, `verify-<n>.md` or `report-<n>.md` (seat `task-<n>`) it writes — has no
selected row in that run's plan, or when it would be a build task's third check (see
council-implement). A builder is also refused while another build seat is running, and for a task that is
or depends on a `NEEDS: fix` stop until the user's decision is on record. A verifier that names
no run folder (test-architect's own check) is not held to a run. Ordinary agents, Workflows and input
the hook can't read are never refused for this.

## Known limits

- A dispatched agent the Chair never recorded is not counted in the run's cost until it is added from
  evidence (the stop counts its start). One
  real build run had 8 such agent runs (a first check of a task, two surveys, and a 5-agent survey
  workflow); all were added from its transcripts.
- The resumed-agent rule assumes running totals, as observed. A smaller later figure is added, which
  is right for a fresh count and wrong if the harness ever reported less than before for the same
  agent.
- The token figure measures context size, not spend (see above).

## Status JSON contract

`council status --json [--run <name>]` returns
`schema: "council.run-status/1"`. Reading writes nothing. Its main fields are:

- `snapshot_at`: UTC time of this reading.
- `run`: identity, path, project, mode, status, phase, stage and open/close times.
- `state`: machine key, visible label, role, icon and summary.
- `attention`: issues with kind, severity and text; `progress`: seats, checks, working, next and counts.
- `latest_check`, `checks`: saved check results; `recent` and `recent_source`: recent recorded activity.
- `freshness`: last activity time, quiet minutes and whether the run is stale.
- `usage`: token and agent-run figures with their basis and display wording; unknown values stay null.
- `usage.limit`: the stop at the limit, as `council cap` reads it: `agent_runs`, `agent_cap`,
  `tokens` (known), `ceiling`, `allowed_until` (the user's latest go: agents may start below this
  count; null when none is on record), `over` (at the cap or past the ceiling), `stopped` (over, no go
  covers the next agent, and the run is in progress) and `text` (the phrase above, or empty).
- `closing`: null for an open run; after close, the filed request, deliverable, verdict counts (null
  when missing or stale), checks, spend, agent runs against the cap, and owner follow-ups.
- `seats`: names, states, tokens, token bases, agent-run counts and notes.
- `evidence`: labels and paths to supporting records. An absent or older claim index is labelled
  "Claims index out of date", with the command that updates it, instead of showing obsolete verdicts.

This is a snapshot, not a subscription.
`council status --line` is a separate, under-200-character plain sentence for an owner notification.
It prints nothing when `.council/council.config.md` has `- notifications: off`.
