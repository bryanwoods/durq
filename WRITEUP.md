# What the simulator caught

durq is a durable job queue whose guarantees are checked by running the production code on a simulated disk, for a billion steps, before trusting a real one.

## Why Blood makes this cheap

In Blood a function declares what it touches: `needs { Disk, Clock, Random }`. The server provides the real ones and the simulator provides fakes, and nothing in the queue changes. There is no mocking layer and no test-only branch, apart from the switch that plants known bugs.

## The bug

The simulator found one real bug in the queue. An agent wrote the faulty code.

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

## Testing the tests

Three checks looked fine and were weaker than they seemed.

- **Crashes during compaction were rare.** The planted bug that skips one directory fsync was caught, but in only 6 of 200 seeds. Aiming power cuts at compaction raised that to 87.
- **Two planted bugs were caught for the wrong reason.** The simulator noticed the queue's internal state differed from the model before any guarantee broke. Every planted bug now also runs with that comparison off.
- **Random times never landed exactly on a deadline**, so an off-by-one in lease expiry survived until the times were rounded to whole seconds.

## The lease protocol

With 2 workers, 2 jobs and 2 attempts there are 205 reachable states and 893 transitions. All are safe, and the real state machine agrees on every transition.

The most useful counterexample comes from not logging leases, which looks like a harmless saving: **lease, crash, lease.** After the crash the attempt number starts over, so the second worker gets the same token as the first, and both can act on the job.

## Results

| Check | Result |
|---|---|
| Simulation | 100,000 seeds of 10,000 steps, about 11 million crashes, no violations |
| Determinism | 1,000 seeds run twice gave identical hashes; a seed compared between macOS and Linux matched |
| Planted bugs | 9 of 9 caught within 200 seeds |
| `kill -9` under load | 1,000 kills on macOS and 300 on Linux, no acknowledged job lost |
| ThreadSanitizer | 24 concurrent clients, no races reported |

The kill test was itself checked against a server that answers early and one whose recovery drops the last record. It caught both.

## Benchmarks

One thread stages a batch of 256-byte jobs, fsyncs, and repeats. There is no HTTP involved. Latency runs from submitting an operation to it being durable. A lease+ack is two fsyncs.

Apple M5, macOS, built-in SSD, full flush (`F_FULLFSYNC`):

| Operation | Batch | Per second | p50 | p99 |
|---|---|---|---|---|
| enqueue | 1 | 249 | 4.0 ms | 4.6 ms |
| enqueue | 16 | 4,002 | 4.0 ms | 4.6 ms |
| enqueue | 256 | 60,401 | 3.9 ms | 5.1 ms |
| lease+ack | 1 | 125 | 8.0 ms | 10.0 ms |
| lease+ack | 16 | 2,001 | 8.0 ms | 8.3 ms |
| lease+ack | 256 | 30,178 | 7.9 ms | 10.1 ms |

The flush takes about 4 ms whatever the batch size, so throughput is the batch size divided by 4 ms.

**These are not the Linux NVMe numbers the spec asks for.** No such machine was available. In a Linux container on the same Mac, enqueue reached 2,461, 17,097 and 318,396 per second at batch 1, 16 and 256. Those writes go to a virtual disk that may not flush to the hardware, so don't read them as durable throughput.

To measure a real one: `durq bench --dir D --batch 1`, then 16 and 256.

## What's next

Replicating the log across machines, with the network simulated the same way as the disk.
