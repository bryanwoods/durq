# Bugs the simulator found

Real bugs only. The nine bugs planted on purpose are listed in DESIGN.md.
A replay token depends on the simulator's action list, so each entry names the commit whose simulator it replays on. To see it fail, undo the fix there first.

## 1. Damage before a half-created segment was taken for a torn write

- **Date:** 2026-12-31
- **Token:** `sim1:779:none:493,496,504-505,512,515` (seed 779; first seen on seeds 44, 47 and 293 of an earlier action list)
- **Invariant:** I7, and through it G1
- **Trace:** 1,000 steps shrunk to 6: [failures/bug-001-seed-779.trace](failures/bug-001-seed-779.trace)
- **Written by:** agent

Recovery forgives a bad record only at the end of the last segment. When a crash left a new segment without its header, recovery deleted it and then treated the segment before it as the last one. That segment had been finished and synced, so a bad record in it is real damage, but recovery trimmed it as a torn write and silently dropped acknowledged jobs.

**Fix:** the segment before a half-created one no longer gets the torn-write allowance (`may_be_torn` in `src/log/recovery.blood`, in the commit that adds this file). Regression test: "damage before a half-created segment refuses to open".
