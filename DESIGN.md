# Design

## The path of a write

1. A caller takes the state lock. `core.Machine` checks the request, changes the in-memory state and emits log records, which join the open batch. No I/O happens here.
2. The caller waits until its records are durable. One waiter leads: it writes and fsyncs everything staged so far. While it does, the next batch fills up.
3. The leader wakes exactly the callers whose records are now durable, and one more to lead the next batch. Only now does anyone get an answer.

Reads and refusals wait too, for everything staged when they looked, because their answers show it. Only `/metrics` does not wait.

If a write or fsync fails, the queue is `Failed`. It refuses every call, and writes nothing more, until it is reopened. An fsync is never retried, because after a failure the kernel may already have dropped the data.

## Room on the disk

Filling the disk would fail the queue and leave recovery no space to work in. So a new job is refused unless every job already here could still be leased, retried and finished, however long that takes. Those steps are never refused, and each one grows the log. The room kept free covers, all at once:

- the log's growth until the next compaction, which comes early when space is short
- that compaction's snapshot, next to the old one
- one oversized batch, as when every lease runs out together
- recovery's copies of the last segment and, if files it replaces are still there, of the snapshot
- the note of how far the log is durable and the record of boots, up to 4 KiB each
- a fixed reserve

It adds up to about 3.5 times the live data just after a compaction. A compaction never starts unless it fits.

If the fsync of the directory fails after old files were removed, a power loss can bring those files back, into space the filesystem had reported free. Recovery then lacks room for its copies, so it removes those files first. That is safe only if the snapshot that replaces them is on disk under its name, and after a failed fsync a name can be visible without being on disk. After a reboot, what is visible is what is on disk. So the file `boot` records the machine's boot id before recovery creates or renames anything, and recovery takes this way only if the id has changed.

- **Only when room is short.** A sandbox or virtual machine may report a new boot while the host's cache lived on. In every other case recovery copies the snapshot first, as before.
- **Linux only.** On macOS, and where there is no boot id, the queue does not start until some space is freed. No job is lost. The same holds if the first record could not be written for lack of room.
- **After running an older version.** That version does not update the record. If it ran in this boot, its directory fsync failed, and room is now short, the record misleads recovery, and a power loss could then lose the snapshot.

## Keys

An enqueue can carry a key. While a job with that key exists in the queue, the same enqueue returns that job. The key is part of the job's record, so it survives crashes, and a repeated enqueue waits for the original to be durable before it is answered.

## Requests made twice

A finished job leaves behind its number, the attempt that finished it, the time, and its key. That is enough to answer a repeated ack or enqueue as the first time. It counts as 40 bytes plus the key and queue name, less than the job took, so finishing a job never needs more room than it gives back.

- **Forgetting is logged.** The record of an ack says how many of the jobs finished longest ago to forget. Replay then forgets the same ones, whatever the clock and the settings are by then. So nothing is forgotten until the next ack, but a key is free once its time is up: a new job takes it over.
- **Nack and retry need no memory.** A job that is waiting or dead at some attempt has been given back at that attempt, by the nack or because the lease ran out. A dead job leaves that state only by a retry or a delete, so a retry that names the attempt it saw can tell whether it was done. If the job is still leased at that attempt, it never died there, and the retry is refused.
- **Repeats wait** until what they report is durable, like every answer.
- **With the memory off** (`--remember-ms 0`), acks are logged as in older versions.

In `spec/Leases.tla` a finished job may be forgotten at any later ack, or never, and the properties hold either way.

## Files

| File | Contents |
|---|---|
| `wal-<first record>.seg` | 16-byte header, then batches: a marker holding its own file offset and first record number, then records. Everything is framed as length, CRC-32C, type, body |
| `snap-<record>.snap` | every live job before that record and the finished ones still remembered, with a CRC over the whole file |
| `durable` | how far the log is known to be durable |
| `boot` | which boot of the machine the queue last ran in |
| `LOCK` | held while the directory is open |

A new segment's header and name are made durable before any record goes in. So a bad record can be an unfinished write only in the last segment.

Batches are written one at a time, each only after the one before is durable. So only the last batch can be unfinished. If any batch marker follows a bad record, that record had been synced and the disk damaged it. Recovery trims an unfinished last batch and refuses to open for anything else.

**Damage that reaches the end.** If the damage runs to the end of the newest segment, no intact batch follows it, and it looks exactly like an unfinished write. It may cover many batches, and a file cut short between two of them shows no bad byte at all. Older segments are not affected, because the next one says where they must end. So a small file beside the log, `durable`, notes the first record number not yet known to be durable. If the intact log ends before that, recovery refuses to open and changes nothing.

- **When it is written.** After a batch's fsync succeeds and before anybody is answered. It is not synced then, but about once a second if anything was committed, when the queue opens or closes, and when a segment is finished. Each of these holds up one commit for one fsync.
- **Why it causes no false refusal.** Each note was true when written and stays true, since a durable record is never dropped. A lost, torn or old note therefore claims less than the truth, never more. Notes are appended as checksummed frames and the last intact one counts, so a torn write does not harm the one before. The file is emptied when it reaches 4 KiB, every 240 commits, and synced at once, because until then a power loss may leave no note.
- **When it fails.** If the note cannot be written, the queue goes on without it until the next start, and `durq_note_ok` shows 0. A missing or unreadable note means recovery works as it did before there was one.
- **After running an older version.** That version ignores the note, which is then behind and notices less until a newer one opens the queue.
- **What can put it ahead of the log.** Copying the directory while the server runs, restoring only some of the files, or deleting segments. The refusal is then right: records are missing. Deleting `durable` accepts the loss.

What stays undetected: damage that reaches the end of the newest segment when everything it took was newer than the note. After a power loss those are the batches of about the last second, or all the batches in that segment if the power went while the note was being emptied.

Logs from before batches were marked get an older, weaker rule: any bad record in the last segment is trimmed, unless the note covers it.

Compaction starts a new segment, writes a snapshot to a temporary file, fsyncs it, renames it, fsyncs the directory, and only then deletes what the snapshot replaces.

## Salvage

`durq salvage` reads a directory that recovery refuses and writes a new one. Two rules decide what it does where records are missing:

- **Doubt never removes a job.** A missing record may have finished any job from before it. Those are kept and reported. A later record about the job settles the doubt, as does another job added with the same key.
- **Doubt never reissues a token.** A missing record may have leased the job, so its attempt number and its limit both go up by the number of records missing.

Batch markers say which records a damaged stretch held. Damaged records are stepped over by their own lengths, if that leads exactly to the next marker with the right number of records, or, where there is no marker to count by, if it skips no intact record. If not, intact records are looked for in between. Since a payload can hold bytes that look like records, what is found that way may add a job and do nothing else.

Jobs are numbered in sequence, so a number that no record shows is a job that is lost. A job lost from a damaged snapshot can only be counted, or, if the snapshot's own count is damaged too, only be said to be possible. A payload made on purpose to hold a snapshot's job record could take the place of its own job in that count.

The new queue remembers no finished jobs. A request repeated from before the salvage may be refused, or add a job again.

## Time

Lease deadlines use monotonic time and are never logged. A restart ends every lease. `run_at` uses wall time, so a clock jump can make a job early or late but cannot break a lease.

## What is checked, and how

| Level | What runs |
|---|---|
| Specifications | Four TLA+ specifications of commits, storage, leases and disk space, checked with TLC: [spec/README.md](spec/README.md) |
| Traces | What the real code does in the simulator, compared with those specifications |
| Model check | The lease protocol with 2 workers, 2 jobs and 2 attempts: all 205 reachable states and 893 transitions, each also run through the real state machine |
| Property and fuzz tests | Random operations against a naive model; random records, snapshots and directories, mostly with correct checksums; random HTTP requests, framed in different ways |
| Simulator | The real queue, log and recovery code on a simulated disk and clock |
| Threads | Real threads sharing commits on the simulated disk, with failures: their histories are checked for linearizability, and their disk calls against the specification. The same runs on fibers in virtual time, where the test's seed picks who goes next, so a failure repeats |
| Damage test | Every byte of every file in a small log, damaged one at a time; the newest segment cut short or overwritten to its end, with every version of its note |
| Linearizability | Concurrent HTTP clients of the real server, which is killed under them |
| Kill test | The real server on a real disk, killed under load |
| Drive-cache test | The real server on Linux with every write and flush recorded. The disk is rebuilt as of each flush, with any of the later writes missing, as a drive with a volatile cache may leave it |
| Power-cut test | The real server in virtual Linux machines on ext4, XFS and btrfs, with the whole machine killed under load |
| Hostile clients | Malformed, mutated, reset and stalled requests against the real server |
| Upgrades | Directories written by earlier versions |
| Mutation testing | Small changes to the core, log and queue code, each of which some check above must notice |

### The simulator

`Disk`, `Clock` and `Random` are Blood services. Production provides the real ones and the simulator provides fakes. The queue code is the same, down to the commit step. Everything runs on one thread, and one seed decides everything, so a seed always gives the same run.

The simulated disk is harsher than most real ones. On power loss each file keeps a random part of its unsynced writes, possibly ending in garbage, and each unsynced create, rename or delete survives or not on its own. A failed fsync can silently drop data, or changes to the directory, while reads keep showing them.

After every step the queue's answer is compared with the model's. After every crash the recovered state must equal the model's state after exactly the records that survived, and those must include everything acknowledged. Recovery then runs again and must change nothing.

| Id | Checked |
|---|---|
| I1 | No acknowledged job goes missing |
| I2 | No job completes twice, and a stale token never works |
| I3 | A job has at most one live lease |
| I4 | Attempts never exceed the limit or go backwards |
| I5 | Due jobs get leased when workers are idle |
| I6 | Recovering twice gives the same bytes as once |
| I7 | Damage is always reported, unless it reaches the end of the log and the note does not cover what it took |
| I8 | A failed queue answers nothing and writes nothing |
| I9 | The queue never fails by filling the disk itself |
| model | Any other difference from the model |

### Planted bugs

A simulator that finds nothing proves nothing, so `durq sim --canaries` plants 24 known bugs and requires each to be caught. Each runs twice: once normally, and once comparing only answers and files, so that peeking at internal state cannot do the catching.

Results over seeds 0 to 199 at 10,000 steps each. The seed counts were the same both ways. The note now also catches some of what the bugs in recovery let through, so fewer seeds catch those than before there was one.

| Planted bug | Seeds that caught it | Broke, judging by answers only |
|---|---|---|
| Answer before the fsync | 199 | I1, I7 |
| Don't fsync the directory after creating a segment | 186 | I1, I7 |
| Don't fsync the directory after renaming a snapshot | 66 | I1, I7 |
| Retry a failed fsync and carry on | 110 | I1, I7 |
| Accept a stale ack | 200 | I2 |
| Don't log leases | 200 | I1, I4, I7 |
| Skip damage in the middle of the log | 97 | I7 |
| Time leases by the wall clock | 200 | I1, I2, I3, I4, I5, I7 |
| Truncate the tail in place after a failed fsync | 117 | I1, I7 |
| Keep no room free on the disk | 25 | I1, I9 |
| Trust a bad tail even when later batches follow it | 59 | I7 |
| Trust a snapshot's name after a failed directory fsync | 17 | I1 |
| Delete a half-created segment before reading the one behind it | 46 | I1, I7 |
| Note a batch as durable before its fsync | 75 | I1 |
| Ignore the note | 95 | I7 |
| Keep files that came back until all is copied, with no room | 42 | I1 |
| Remove them first in any boot | 11 | I1 |
| Never record the boot | 12 | I1, I7 |
| Salvage without skipping attempts | 79 | I7 |
| Salvage without listing lost jobs | 87 | I7 |

Four more came with the memory of finished jobs. Over seeds 0 to 199 at 3,000 steps each:

| Planted bug | Seeds that caught it | Broke, judging by answers only |
|---|---|---|
| Accept an ack of a finished job from any attempt | 161 | I2 |
| Give more attempts again when a retry is repeated | 199 | I1, I4, I7 |
| Ignore the key of a finished job | 144 | I1 |
| Leave finished jobs out of snapshots | 103 | I1 |

## Not checked

- Every order of threads. On fibers the seed picks an order, switching only between the queue's critical sections, at disk calls and at `Clock.turn`. Real threads and ThreadSanitizer cover the rest, in the orders that happen to occur. Only the specification explores every order, for three or four callers.
- That nothing is lost when a torn write also ruins durable bytes beside it. We assume that it harms only what it was writing. The simulator does try the other case: noise in the last sector, of 512 or 4,096 bytes, of the newest segment, of the note, or of both. durq then refuses to open if the log ends before the note or an intact batch follows the damage, and salvage keeps the rest. Otherwise it opens with the records before the damage. Nothing shows that there were others.
- Power loss on physical hardware. The power-cut test loses the guest's page cache, and the drive-cache test rebuilds what a drive that honors flushes may hold. Neither is a real drive. Neither would notice a missing fsync of a directory on ext4, XFS or btrfs, which write a new file's name along with the file; the simulator and `Storage.tla` do.
- A disk that lies about fsync. Nothing in software can survive that.
