# What a build's brief adds to the review's (D56)

`council run open council-implement` writes the review's brief, `review-brief.md`, and puts each
block below on its `{{NAME}}` line; a review's brief has those lines taken out. The role texts stay
in the review's brief, word for word, never copied here.

[BUILD]
## This change is a build

The council has just built this change from a plan. Its record is the plan, not the builders: the
behaviour lines under Intent are what it must do, and the book is what it must keep to. Neither
seat reads the builders' reports, the build log or `patches/`: judge the change itself. A
behaviour line the change does not meet, or meets only by a workaround (a retry, a skipped case, a
loosened check, a special case for the test), is a P1.

The plan is not the whole record: the owner's own words are (their request, the file under
`.council/asks/` that the run's `ask=` names, and any new words in the run's ask.md), split into
the numbered parts below, each quoting them word for word. A part the change does not do is
missing however well the plan's lines are met.

Parts: <the request's numbered parts, one line each: `<#> · "<its quote, word for word>"`, or `none — fix mode: the findings are the record`>

- reader: for each part, trace the code that should do it from where a user reaches it. A part done
  only on paper (written but never called, behind a switch that is off, a stub) is not met.
- runner: for each part a run can show, show it at the new end in your clone (the test that covers
  it, or a small probe), and at the old end too when the part asks for a change of behaviour. Say
  which parts no run can show.
- In your `## Index`, after your items and numbered on, one line for every part, in its number, in
  the post-game's form:
  `<n> · <MET | PARTLY MET | NOT MET | CAN'T TELL> · part <#> · <path:line> · <title>`
  Under each, `### <n>. <title>` with `- Shown by:` and `- What happens:` (what the owner would
  see). A CAN'T TELL says what would settle it. With `Parts: none`, no such lines.
[BUILD_RUNNER]
- each test can fail: for each behaviour line, in the new clone break that behaviour on purpose
  (the smallest edit that undoes it), run the test or check meant to prove it and show it go red,
  then put the clone back (`git -C <clone> checkout -- .`). A test that stays green proves
  nothing: report it as a finding, with the line and the test; so is a line no test covers. Under
  your `checks:` line, one line each: `proved: <behaviour line> — <test> — red when broken |
  STAYED GREEN | no test`.
