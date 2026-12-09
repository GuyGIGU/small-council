"""The names of the run-folder files that council check, index and run export read or write (architecture
§4), held with the records, as paths.STATE holds session-state.md's, so a command names a council file through one
place."""
from __future__ import annotations

BRIEF = "brief.md"            # the seats a run dispatched
SYNTHESIS = "synthesis.md"    # the chair's merged answer (check)
CHECK = "check.md"            # check's table and verdict (check writes it)
INDEX = "index.md"            # the change index (index writes it)
CLAIMS = "claims.jsonl"       # the claim index (evidence build writes it; run export copies it)
WAIT_MARK = "wait-reminded"  # the waiting stretch the turn-end hook last sent the Chair back for (nudges.stretch)
