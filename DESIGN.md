# Design

## The path of a write

1. A caller takes the state lock. `core.Machine` checks the request, changes the in-memory state and emits log records, which join the open batch. No I/O happens here.
2. The caller waits until its records are durable. One waiter leads: it writes and fsyncs everything staged so far. While it does, the next batch fills up.
3. The leader wakes exactly the callers whose records are now durable, and one more to lead the next batch. Only now does anyone get an answer.

If a write or fsync fails, the queue is `Failed`. It refuses every call, and writes nothing more, until it is reopened. An fsync is never retried, because after a failure the kernel may already have dropped the data.

## Room on the disk

Filling the disk would fail the queue and leave recovery no space to work in. So a new job is refused unless the disk would still hold a copy of the newest segment, a snapshot of every live job, and a reserve. Leasing and finishing are never refused, so a full queue can drain. A compaction never starts unless it fits.

## Keys

An enqueue can carry a key. While a job with that key exists in the queue, the same enqueue returns that job. The key is part of the job's record, so it survives crashes, and a repeated enqueue waits for the original to be durable before it is answered.

## Files

| File | Contents |
|---|---|
| `wal-<first record>.seg` | 16-byte header, then records framed as length, CRC-32C, type, body |
| `snap-<record>.snap` | every live job before that record, with a CRC over the whole file |
| `LOCK` | held while the directory is open |

A new segment's header and name are made durable before any record goes in. So a bad record can be an unfinished write only at the end of the last segment. Anywhere else it is damage, and recovery refuses to open.

Compaction starts a new segment, writes a snapshot to a temporary file, fsyncs it, renames it, fsyncs the directory, and only then deletes what the snapshot replaces.

## Time

Lease deadlines use monotonic time and are never logged. A restart ends every lease. `run_at` uses wall time, so a clock jump can make a job early or late but cannot break a lease.

## What is checked, and how

| Level | What runs |
|---|---|
| Model check | The lease protocol with 2 workers, 2 jobs and 2 attempts: all 205 reachable states and 893 transitions, each also run through the real state machine |
| Property test | Random operations against the state machine and a naive model, with restarts that rebuild state from records |
| Simulator | The real queue, log and recovery code on a simulated disk and clock |
| Kill test | The real server on a real disk, killed under load |

### The simulator

`Disk`, `Clock` and `Random` are Blood services. Production provides the real ones and the simulator provides fakes. The queue code is the same, down to the commit step. Everything runs on one thread, and one seed decides everything, so a seed always gives the same run.

The simulated disk is harsher than most real ones. On power loss each file keeps a random part of its unsynced writes, possibly ending in garbage, and each unsynced create, rename or delete survives or not on its own. A failed fsync can silently drop data while the page cache keeps showing it.

After every step the queue's answer is compared with the model's. After every crash the recovered state must equal the model's state after exactly the records that survived, and those must include everything acknowledged. Recovery then runs again and must change nothing.

| Id | Checked |
|---|---|
| I1 | No acknowledged job goes missing |
| I2 | No job completes twice, and a stale token never works |
| I3 | A job has at most one live lease |
| I4 | Attempts never exceed the limit or go backwards |
| I5 | Due jobs get leased when workers are idle |
| I6 | Recovering twice gives the same bytes as once |
| I7 | Damage outside an unfinished last write is always reported |
| I8 | A failed queue answers nothing and writes nothing |
| I9 | The queue never fails by filling the disk itself |
| model | Any other difference from the model |

### Planted bugs

A simulator that finds nothing proves nothing, so `durq sim --canaries` plants ten known bugs and requires each to be caught. Each runs twice: once normally, and once comparing only answers and files, so that peeking at internal state cannot do the catching.

Results over seeds 0 to 199 at 10,000 steps each. The seed counts were the same both ways.

| Planted bug | Seeds that caught it | Broke, judging by answers only |
|---|---|---|
| Answer before the fsync | 200 | I1 |
| Don't fsync the directory after creating a segment | 198 | I1 |
| Don't fsync the directory after renaming a snapshot | 87 | I1 |
| Retry a failed fsync and carry on | 125 | I1 |
| Accept a stale ack | 200 | I2 |
| Don't log leases | 200 | I1, I4, I5 |
| Skip damage in the middle of the log | 96 | I7 |
| Time leases by the wall clock | 200 | I1, I2, I3, I4, I5 |
| Truncate the tail in place after a failed fsync | 127 | I1 |

## Not checked

- Threads. The simulator is single-threaded, so races are left to `scripts/hammer.py` under ThreadSanitizer, and to the kill test.
- Real power loss. `kill -9` leaves the operating system and its page cache running.
- A disk that lies about fsync. Nothing in software can survive that.
