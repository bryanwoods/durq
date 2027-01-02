# What the simulator caught

durq is a durable job queue whose guarantees are checked by running the production code on a simulated disk, for a billion steps, before trusting a real one.

## Why Blood makes this cheap

In Blood a function declares what it touches: `needs { Disk, Clock, Random }`. The server provides the real ones and the simulator provides fakes, and nothing in the queue changes. There is no mocking layer and no test-only branch, apart from the switch that plants known bugs.

## The bugs

The simulator found four real bugs, all in code an agent wrote. [BUGS.md](BUGS.md) has each one with its trace. Two were caught before they were ever committed. The other two are worth telling.

### Damage mistaken for a torn write

Recovery forgives a bad record only at the very end of the log, where it is probably a write the crash cut short. If the crash came while a new log file was being created, recovery deleted that empty file and then treated the one before it as the end. That file had been finished and synced, so a bad record in it meant real damage, and recovery quietly threw away acknowledged jobs instead of refusing to open.

It needs a crash within a few disk operations of a file being created, and then damage in exactly the file before it. The first 12 short runs missed it. Longer runs hit it in at least 3 of 300 seeds, and it shrinks from 1,000 steps to 6:

```
493: enqueue on q1, 1153 bytes
496: commit
504: the disk will fail: Fault.Append
505: worker 3 leases up to 2 from q1 for 1 s
512: commit
     the queue failed: append file 2: injected: no space
515: a byte rots in a finished segment
     VIOLATION I7: opened a log with a rotten record in a finished segment
```

### The one that took 49,457 seeds

The release was ready, and the last check was 100,000 seeds. Seed 49,457 failed: a queue on a full disk could not reopen.

durq refuses new jobs when space runs low, but leases, retries and acks are always allowed, and each adds to the log. Nobody had counted that growth. Draining a full queue, which is exactly what you do when the disk is full, could fill the rest of the disk.

It was rare only because the simulated disks were roomy. Sized to within a byte of what the queue says it needs, the old code fails on seed 0. **A rare failure often means the simulator is being gentle.**

### What the simulator missed

Rereading recovery turned up a worse version of the first bug: damage to an old record in the *newest* file was also taken for a torn write. The simulator never damaged that file, so it never complained. Load tests and a real full disk found more. A simulator only covers what it models.

## Testing the tests

Four checks looked fine and were weaker than they seemed.

- **Crashes during compaction were rare.** The planted bug that skips one directory fsync was caught, but in only 6 of 200 seeds. Aiming power cuts at compaction raised that to between 67 and 87, depending on the version.
- **Two planted bugs were caught for the wrong reason.** The simulator noticed the queue's internal state differed from the model before any guarantee broke. Every planted bug now also runs with that comparison off.
- **Random times never landed exactly on a deadline**, so an off-by-one in lease expiry survived until the times were rounded to whole seconds.
- **The soak test ignored clients that timed out.** The laptop hibernated in the middle of a run and the test still passed. It now fails if a client errors or throughput stalls.

## The lease protocol

With 2 workers, 2 jobs and 2 attempts there are 205 reachable states and 893 transitions. All are safe, and the real state machine agrees on every transition.

The most useful counterexample comes from not logging leases, which looks like a harmless saving: **lease, crash, lease.** After the crash the attempt number starts over, so the second worker gets the same token as the first, and both can act on the job.

## Results

All on the 1.0.0 code.

| Check | Result |
|---|---|
| Simulation | 100,000 seeds of 10,000 steps, 10.9 million crashes, no violations |
| Determinism | 1,000 seeds run twice gave identical hashes; their totals also match between macOS and Linux |
| Planted bugs | 11 of 11 caught within 200 seeds |
| Damage | every byte of a small log damaged in turn; none unnoticed, except where the damage reaches the end of the log, which cannot be told from a torn write |
| Commit hand-off | a model of 3 callers, all 3,781 states safe |
| Power cuts | 150 cuts to a virtual Linux machine on ext4, no acknowledged job lost |
| `kill -9` under load | 1,000 kills on macOS, no acknowledged job lost |
| Repeated enqueues | 4,942 sent again after no answer, no duplicates |
| ThreadSanitizer | 32 concurrent clients, no races reported |
| AddressSanitizer | hostile clients, no errors |
| Soak | 307,233 requests in 90 seconds, memory level |

The kill test was checked against a server that answers early and one whose recovery drops the last record. The power-cut test was checked against one that never syncs its records. Each was caught.

## Benchmarks

Apple M5, macOS, built-in SSD, full flush (`F_FULLFSYNC`).

**Over HTTP**, each client adding one small job at a time:

| Clients | Requests per second | p50 | p99 | Slowest |
|---|---|---|---|---|
| 1 | 234 | 4.1 ms | 5.8 ms | 8 ms |
| 16 | 2,016 | 7.9 ms | 10.0 ms | 15 ms |
| 64 | 8,108 | 7.9 ms | 9.9 ms | 15 ms |
| 180 | 20,798 | 8.3 ms | 16.9 ms | 47 ms |

**The log alone.** One thread stages a batch of 256-byte jobs, fsyncs, and repeats. A lease+ack is two fsyncs.

| Operation | Batch | Per second | p50 | p99 |
|---|---|---|---|---|
| enqueue | 1 | 250 | 4.0 ms | 4.9 ms |
| enqueue | 16 | 3,783 | 4.0 ms | 7.6 ms |
| enqueue | 256 | 58,307 | 4.0 ms | 5.1 ms |
| lease+ack | 1 | 124 | 8.0 ms | 10.1 ms |
| lease+ack | 16 | 1,989 | 8.0 ms | 10.0 ms |
| lease+ack | 256 | 30,208 | 7.9 ms | 10.0 ms |

The flush takes about 4 ms whatever the batch size, so throughput is the batch size divided by 4 ms.

**These are not the Linux NVMe numbers the spec asks for.** No such machine was available. To measure one: `durq bench --dir D --batch 1`, then 16 and 256.

## What's next

Replicating the log across machines, with the network simulated the same way as the disk.
