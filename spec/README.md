# Specifications

Four TLA+ specifications of durq, checked with TLC. They are models: TLC shows that no behaviour of the model, within the bounds below, breaks a property. Whether the code behaves like the model is a separate question, and `trace.py` tests it.

| Specification | What it models | Safety | Liveness |
|---|---|---|---|
| `Storage.tla` | Segments, snapshots, compaction and recovery, one disk call at a time. A process crash or power loss may come between any two calls, any call may fail, and a failed fsync may discard data or directory changes | No acknowledged record is lost; recovery refuses only damaged logs; damage is not passed over | Writes, compactions and recovery finish |
| `GroupCommit.tla` | Callers sharing fsyncs: who leads, who sleeps, who is woken, with disk failures, crashes and recovery | Nobody is answered before the disk is; at most one leader | Every caller is answered or refused; a failed server restarts |
| `Leases.tla` | Leases, attempts, keys, both clocks, and answers that wait for the disk | One believer in a lease at a time; tokens are never reissued; attempts stay within the limit; finished jobs stay finished, and only the attempt that finished one is told so; a repeated retry gives no more attempts; one job per key | Every job is finished, deleted or dead, if leases are not extended for ever |
| `Space.tla` | The room kept free on the disk | Finishing existing jobs never fills the disk; a compaction that starts fits | |

## Running them

```sh
spec/check.py            # about a minute on 10 cores
spec/check.py --full     # larger bounds
spec/trace.py ./durq     # compare the code with the specifications
```

TLC 1.7.4 is downloaded once and verified by hash. Java 11 or later is needed.

## Each specification can fail

`check.py` also puts bugs back, one at a time, and requires TLC to report the property each one breaks. They include every bug in [BUGS.md](../BUGS.md) that the specifications can express; the rest are mistakes somebody changing this code could make. The list, with bounds and expected violations, is at the top of `check.py`.

One bug was first found here. A failed directory fsync could discard the name of a new snapshot while the running system still showed it; recovery trusted the name and deleted the log it replaced (BUGS.md #5). TLC also refuted the first fix we had in mind.

## Ties to the code

`durq sim --seed N --events` prints every disk call the real code makes, every crash with what it left on the disk, every answer, and every recovered state. `trace.py` decodes the bytes with its own reading of the file format and asks TLC whether the specification allows that sequence: `TraceStorage.tla` for the disk calls, `TraceLeases.tla` for the answers and records. `durq sim --threads N` runs real threads, and `TraceCommit.tla` checks their calls, returns and disk calls.

To check that this comparison can fail, `trace.py --canaries` runs the code with planted bugs and requires a rejection for each.

## What this does not show

- Anything beyond the bounds: a few records, crashes, failures and callers at once.
- That the code follows the specification outside the runs that were traced. Traces do not include damage at rest or a full disk; the simulator's own checks cover those.
- Damage that reaches the end of the newest segment and took only records newer than the note beside the log. `Storage.tla` allows it to go unnoticed, as the code does. In the model the note may be lost or fall behind at any power loss.
- A disk that reports a flush it did not do.
