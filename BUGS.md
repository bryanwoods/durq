# Bugs

Real bugs only, all written by an agent. The twelve bugs planted on purpose are listed in DESIGN.md.
A replay token depends on the simulator's action list, so each entry names the commit whose simulator it replays on. To see it fail, undo the fix there first.

# Found by the simulator

## 1. Damage before a half-created segment was taken for a torn write

- **Date:** 2026-12-31
- **Token:** `sim1:779:none:493,496,504-505,512,515` (seed 779; first seen on seeds 44, 47 and 293 of an earlier action list)
- **Invariant:** I7, and through it G1
- **Trace:** 1,000 steps shrunk to 6: [failures/bug-001-seed-779.trace](failures/bug-001-seed-779.trace)
- **Written by:** agent

Recovery forgives a bad record only at the end of the last segment. When a crash left a new segment without its header, recovery deleted it and then treated the segment before it as the last one. That segment had been finished and synced, so a bad record in it is real damage, but recovery trimmed it as a torn write and silently dropped acknowledged jobs.

**Fix:** the segment before a half-created one no longer gets the torn-write allowance (`may_be_torn` in `src/log/recovery.blood`, in the commit that adds this file). Regression test: "damage before a half-created segment refuses to open".

## 2. Retrying a job that a crash had killed stopped the queue from opening

- **Date:** 2026-12-31
- **Token:** `sim1:0:none:22,100,106-107,123,162-163` (seed 0), on the commit that adds this entry's fix
- **Invariant:** I1
- **Trace:** 1,500 steps shrunk to 7: [failures/bug-002-seed-0.trace](failures/bug-002-seed-0.trace)
- **Written by:** agent

When a crash interrupts a job's last attempt, recovery works out that the job is dead and logs nothing. Retrying it then logged a `Revive`. On the next replay the job still looked leased at that point, so the record was refused and the whole queue would not open. It never shipped: the simulator and the property test both caught it the first time the new code ran.

**Fix:** replay accepts a `Revive` for a job whose last attempt never ended (`State.apply` in `src/core/state.blood`).

## 3. A batch marker left alone by a crash could lose the next batches

- **Date:** 2026-12-31
- **Token:** `sim1:194:none:1235,1481,1483,1491,1496,1498-1500,1502,1508,1510,1526-1527,1535` (seed 194), on the commit that adds batch markers
- **Invariant:** I1
- **Trace:** 4,000 steps shrunk to 14: [failures/bug-003-seed-194.trace](failures/bug-003-seed-194.trace)
- **Written by:** agent

Every batch now starts with a marker. A crash could keep the marker and lose the records after it. Recovery kept such a marker, so the segment looked used while holding no records, and the next segment got the same first record number and therefore the same file name. Acknowledged records were lost. It was never committed: the simulator caught it the first time the new code ran.

**Fix:** recovery also trims a marker that has no records after it (`bare` in `src/log/recovery.blood`).

## 4. Working through a full queue could fill the disk

- **Date:** 2027-01-01
- **Token:** seed 49457, replays as is on commit `8a5995c`; the full token is in the trace
- **Invariant:** I1 (the queue could not reopen), and through it I9
- **Trace:** 10,000 steps shrunk to 166: [failures/bug-004-seed-49457.trace](failures/bug-004-seed-49457.trace)
- **Written by:** agent

When space runs low, new jobs are refused but leases, retries and acks are not, and each adds to the log. The log was allowed to grow by twice the size of the live jobs before it was compacted, and the room kept free did not count that growth. It took 49,457 seeds to show, because the simulated disks were given too much slack.

**Fix:** the room kept free now counts everything the disk must hold at the worst moment (`needed` in `src/queue.blood`). The simulator's disks are now sized to within a byte of that; the old code then fails on seed 0. Regression test: "a full queue can be worked on forever without filling the disk".

# Found by model checking

## 5. A snapshot could be trusted before its name was durable

- **Date:** 2027-01-01
- **Token:** `sim1:104:trust-snapshot-name:872,874,903,911-912,942-943`, on the commit that adds this entry. The planted bug `trust-snapshot-name` is the old code
- **Invariant:** I1. In `spec/Storage.tla`, `AckedIsDurable`
- **Trace:** 5,000 steps shrunk to 7: [failures/bug-005-seed-104.trace](failures/bug-005-seed-104.trace). TLC's own counterexample has 33 states, one failed call and one restart
- **Written by:** agent
- **Affected:** 1.0.0

Compaction renames the snapshot into place and syncs the directory. If that fsync fails, the kernel may discard the rename while reads go on showing it. The queue stops, as it should. But if only the process restarts, recovery found the snapshot, trusted it, and deleted the segments it replaces. A power loss after that left neither the snapshot nor the segments: every job before the snapshot was lost, acknowledged or not, and the queue refused to open.

The README's system model says a failed fsync may have discarded data, and the segment files were already handled that way. Directories were not. The simulator missed it for two reasons: its failed directory fsyncs never discarded anything, and an injected fault always hit the next call of its kind, so the second directory fsync of a compaction could not fail.

**Fix:** before recovery deletes anything, it copies the snapshot to a new file and renames that into place, and the room kept free on the disk allows for the copy (`recover` in `src/log/recovery.blood`, `needed` in `src/queue.blood`). A first idea, renaming the snapshot away and back, was wrong: TLC found that a kill between the two renames loses the snapshot. Regression test: "a snapshot whose name may not be durable does not replace the log".

## 7. Refusing a damaged log once made the next start accept it

- **Date:** 2027-01-01
- **Token:** `sim1:91:drop-half-made:8,17,19-20,22-23,25,29-32,58-66,70-72,76,78-80,83,85,87-88,90-93,95,98-99,102-104,113-116`, on the commit that adds this entry. The planted bug `drop-half-made` is the old code
- **Invariant:** I7. In `spec/Storage.tla`, `NothingLost`
- **Trace:** shrunk to 45 steps: [failures/bug-007-seed-91.trace](failures/bug-007-seed-91.trace)
- **Written by:** agent
- **Affected:** 1.0.0

This undid the fix for bug 1. A crash can leave the newest segment without a header. Recovery then knows that the segment before it was finished, so a bad last batch there is damage, and it refuses to open. But it had already deleted the unfinished segment. On the next start, the damaged segment was the newest one, its bad last batch passed for an unfinished write, and acknowledged jobs were dropped without a word. A supervisor that restarts the server would do this by itself.

Two tests missed it, because neither the simulator nor the specification started the queue again after a refusal. The larger models, run for the first time, found it through a second power loss. The simulator now opens every damaged log twice, and places damage behind each half-created segment.

**Fix:** recovery no longer deletes that segment. It finishes it, and the queue continues in it (`recover` in `src/log/recovery.blood`). Regression test: "damage before a half-created segment refuses to open".

## 8. A deleted segment could come back and make a sound log look damaged

- **Date:** 2027-01-01
- **Found by:** the larger models of `spec/Storage.tla`, as `RefusesOnlyDamage`, in 37 states with three crashes and one failed fsync
- **Written by:** agent
- **Affected:** 1.0.0

Recovery deleted a half-created segment as above, and the directory fsync that should have made this durable failed. If only the process restarted, the file looked gone and the queue ran on. A power loss could then bring it back beside a log whose last batch was unfinished, as is normal after a power loss. Recovery took the unfinished batch for damage and refused to open. No data was lost.

**Fix:** the same as for bug 7: nothing is deleted. Regression test: "a half-created segment that comes back does not stop the queue".

# Found by threads

## 6. A compaction beside the leader could leave callers waiting forever

- **Date:** 2027-01-01
- **Found by:** the thread tests, which timed out with nobody left to wake the sleepers. `spec/GroupCommit.tla` did not model commits from outside the leader, so it could not show this. Now it does, and `OutsideWakesNobody` is the old code
- **Property:** `EveryCallerReturns`
- **Written by:** agent
- **Affected:** 1.0.0, for programs that embed the library and call `Queue.compact` or `Queue.commit` while other threads wait. The server calls neither

When a leader finishes, it wakes everyone it settled and one more caller to lead the next batch. If another thread called `Queue.compact` before that caller looked, the compaction settled its record, or failed the queue. It then returned without leading, and nobody woke the callers behind it. They slept until somebody else happened to make a request. No data was lost and no false answer was given.

**Fix:** a commit from outside the leader wakes callers the way a leader does, unless somebody is leading already (`commit_outside` in `src/queue.blood`). On the same 3,000 runs, the old code hung within the first 500 of each half and the new code finished them all. Regression tests: "a compaction beside the leader leaves nobody asleep" on real threads, and "callers that a compaction leaves asleep are noticed", which puts the old code back in virtual time and has to catch it.

# Found other ways

The simulator missed these because of what it did not model: it is single-threaded, had no disk that could fill, never damaged the newest segment, and does not include the HTTP server.

| Bug | Found by | Fix |
|---|---|---|
| Damage to an old, acknowledged record in the newest segment was taken for an unfinished write, and everything after it was silently dropped | rereading recovery | batches are marked, so a later batch proves the damage is not a torn write; the simulator now damages the newest segment too, and a planted bug removes the check |
| A full disk failed the queue, and it could not reopen because recovery needs space | filling a 12 MB disk | refuse new jobs early; the simulated disk can now fill, with invariant I9 and a planted bug |
| With the disk filled by something else, a compaction that could not fit failed the queue | the same test | never start one that may not fit |
| Callers could wait up to 633 ms, or 4 s without the batching window, for a 4 ms write, because newcomers kept taking the commit lock first | a load test | the leader wakes exactly the callers it settled |
| After a disk failure the server kept running, answered 503 to everything and never said why | the full-disk test | it exits with the reason |
| A snapshot with a correct checksum but an impossible number in it, such as a job id near 2^64, was accepted, and could stop the queue later | fuzzing the snapshot decoder | refuse values no history could produce |
| A log with correct checksums and an attempt number of 2^32 - 1 in it stopped recovery with a crash. No server can get there | the first long fuzz run | refuse the record |
| `durq salvage`, before its release, lost 17 jobs to one damaged byte: the length it damaged led exactly to a later record | the simulator, 1 in about 10,000 runs | follow a damaged length only if it skips no intact record |
| A 1 MiB payload was refused over HTTP | `scripts/api.py` | raise the HTTP library's own body limit |
