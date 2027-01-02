# M0 survey

Surveyed 2026-12-31 against `blood 0.0.29 (#c8e66b85, store vintage #0a10e4f8)`, macOS 27 arm64, Apple clang 21.
The toolchain is pinned in `package.blood`.

## Answers

**Custom services.** `service Disk { fn sync(..) fails { IoError } }`, implemented by `layer RealDisk: Disk needs { .. } { .. }`.
Callers declare `needs { Disk }`; `main` and tests choose with `provide { RealDisk } { .. }`. Calls resolve at compile time.
Layers may hold state (`view`/`move`, not a captured `mut`). Closures inherit the caller's `needs`; stored `fn` values cannot.

**`std.sim`.** `SimFs` already models what we need: unsynced bytes lost, kept or torn at a seeded offset, unsynced directory
entries lost independently, `EIO` on the nth write/sync, short writes, and dirty pages dropped when a sync fails
(`drop_dirty_on_sync_eio`, the fsyncgate case). `sim_fs_cut_sweep` cuts power at every mutating edge.
We still write our own `SimDisk`, as the spec requires. `std.sim` is a useful second opinion on it.

**Clocks and fsync.** `std.sys.Clock.now()` is monotonic ns (`u64`), `wall()` is a UTC `Timestamp`, plus `sleep`.
`std.sys.Fs.sync(fd, .Stable)` is `fsync` on Linux and `F_FULLFSYNC` on macOS, falling back to `fsync` only on
`EINVAL`/`ENOTSUP`. `.Ordered` is only `fdatasync`/`F_BARRIERFSYNC`, so durq must always use `.Stable`.
`Fs.sync_dir_os(dir)` syncs a directory. `Fs.lock(fd, .ExclusiveNonBlocking)` gives the `LOCK` file.
Trap: `Fs.write` is an atomic replace with its own fsync, so it must not be used for log appends.
CRC-32C is `std.hash.crc32c`.

**Model checker and shrinking.** `verify.spec<M, S, A>(model).explore(..)` walks every state of a `Model` (`init`, `actions`,
`step`, `check`). `Spec.conform` replays every edge against real code through `Sut`. `verify.breaks` asserts a planted bug is caught.
A test taking `(seed: u64, mut t: std.Tape)` shrinks on failure and prints a `bt1_` token for `blood test --replay`.
`--timeout` cannot be combined with `--seeds`.

**HTTP.** `@derive(http.Api)` on a `service` whose ops carry `@http.get(path: "/users/{id}")` generates routes, a client and a
`layer X.Http.App: http.App`. `http` needs `caps` plus three transitive `Grant`s; `blood pkg add http --dry-run` prints them.
`tls.Disabled` rejects TLS.

**Structured concurrency.** `scope { fork { .. } }` joins on exit and needs `std.tasks.Tasks`: `PoolTasks` for real,
`Tasks.Deterministic` in tests. The simulator will not use either; it steps the commit batch itself.

## Open questions from the spec

- *Does `std.sim` model lost unsynced writes?* Yes (above).
- *Can `verify` check effectful code directly?* `Model` methods are pure, so no. But `conform` runs the real, pure
  `core.Machine` on every edge of the model, so the check covers production code rather than a copy.

## Changes to the spec's design

1. **Records apply to memory when batched, not after the fsync.** Judging a batch against pre-batch state would let two acks
   of one token both pass. Answers are still withheld until the sync succeeds; if it fails, the queue is `Failed` and the
   memory state is never used again.
2. **A lease on the last attempt that is cut off by a crash becomes `Dead`, not `Ready`.** The spec's table says ready, but
   leasing it again would exceed `max_attempts` (G5). It is derived from the log, so recovery stays idempotent.
3. **A `Lease` record may follow a `Lease` record**, since a crash ends leases without logging anything.
4. **Expired leases are swept at the start of every operation**, so a late token is always stale. Expiry is logged as `Nack`/`Dead`.
5. **The canary "don't log Lease records" breaks I3 before I4.** Attempts reset on a crash, so the next lease reissues a token
   a stalled worker still holds. The shortest counterexample is lease, crash, lease.

## Lease protocol model check

2 workers, 2 jobs, `max_attempts = 2`: **205 reachable states, 893 edges**, all safe for I2, I3 and I4, and the real
`core.Machine` conforms on every edge. Three planted bugs are each caught.

6. **Recovery rewrites the tail segment instead of truncating it.** If an fsync fails and only the process restarts, the page
   cache can still show bytes the disk never got, and a later fsync of that file can succeed without writing them. Copying the
   valid part to a new file and renaming it avoids that. The simulated disk models it, and a ninth canary (`trust-page-cache`,
   plain truncation) shows it matters.
7. **`Disk` has two more operations than the sketch**, `make_dir` and `close`.
8. **HTTP uses `http.Exchange` with a worker pool, not `@derive(http.Api)`.** Derived handlers run on the one connection thread,
   so each request would wait for its own fsync and nothing would ever share one.
9. **The simulator shrinks by action index, not with `std.Tape`.** Each action depends only on the seed and its index, so
   dropping some leaves the rest unchanged and a replay token is a seed plus a list of indices.

## Found on the way

- An explicit `linear` on a struct stops it being `Shareable`, even when every field is. The mutexes inside `Queue` already
  make it linear, so the keyword was dropped.
- `http.Config.max_body` defaults to 1 MiB and wins over a larger `BodyPlan.Worker { max_bytes }`. Until it was raised, a 1 MiB
  payload, which is legal, was refused because base64 makes it larger. `scripts/api.py` found this.
- `--target aarch64-linux-gnu` does not link from macOS with Apple's `ld`. Build on Linux.
- The same seed gives the same trace hash on macOS and Linux arm64.

- `std.sync` has no condition variable. Each waiting caller parks on its own `WaitFlag`.
- The standard library cannot report free disk space, so durq calls `statvfs` itself.

## Changes after the first version

- The 2 ms batching window is off by default. Once the leader wakes callers directly, batches fill during the previous fsync
  anyway, and a lone client no longer waits for nothing.
- `dedupe_key`, reserved in the spec, is implemented.
- Blood 0.0.30. Every check was run again after the upgrade.

## Known limits

See OPERATING.md for sizing. Also:

- `done` counts are kept per queue name forever.
- A worker with nothing to do must poll. There is no long-polling lease.
- Each HTTP request handles one enqueue or ack. Batches happen only across requests.
