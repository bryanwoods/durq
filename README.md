<p align="center">
  <img src="assets/logo.svg" alt="durq" width="420">
</p>

# durq

durq is a single-node, durable job queue with an HTTP/JSON interface. It offers at-least-once delivery with leases, retries with backoff, dead-lettering, delayed jobs and idempotent enqueue. State lives in a write-ahead log on local disk. There are no external dependencies at runtime.

Every state change is fsynced before it is acknowledged. This document describes what that does and doesn't guarantee, how those claims were tested, and how the system performs.

- [Using it](#using-it)
- [When to use it](#when-to-use-it)
- [Guarantees](#guarantees)
- [Testing](#testing)
- [Performance](#performance)
- [Limitations](#limitations)
- [HTTP API](#http-api)
- [Building and running](#building-and-running)

## Using it

Any language with an HTTP client can use durq. There is no client library and no custom protocol. A producer makes one call, and a worker makes two:

```sh
U=http://127.0.0.1:7070

# Producer: add a job. Payloads are opaque bytes, base64-encoded.
curl -d '{"payload":"aGVsbG8=","key":"order-1234"}' $U/queues/mail/jobs
# 201 {"id":1}

# Worker: lease a job for 30 seconds.
curl -d '{"lease_ms":30000}' $U/queues/mail/lease
# 200 {"jobs":[{"id":1,"attempt":1,"payload":"aGVsbG8="}]}

# Worker: acknowledge it, quoting the attempt number from the lease.
curl -d '{"attempt":1}' $U/jobs/1/ack
# 204
```

A worker that fails calls `nack` to schedule a retry. A worker that needs longer calls `extend`. A worker that crashes does nothing: its lease expires and the job becomes available again.

A complete worker in Python, using only the standard library:

```python
import base64, json, time, urllib.request

def call(path, body):
    request = urllib.request.Request("http://127.0.0.1:7070" + path, json.dumps(body).encode())
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read() or "null")

def handle(payload):
    print("processing", payload)

while True:
    jobs = call("/queues/mail/lease", {"lease_ms": 30000})["jobs"]
    if not jobs:
        time.sleep(1)
    for job in jobs:
        try:
            handle(base64.b64decode(job["payload"]))
            outcome = "ack"
        except Exception:
            outcome = "nack"
        call(f"/jobs/{job['id']}/{outcome}", {"attempt": job["attempt"]})
```

<details>
<summary>The same worker in Node.js</summary>

```js
const call = async (path, body) => {
  const response = await fetch("http://127.0.0.1:7070" + path, { method: "POST", body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  return response.status === 204 ? null : response.json();
};

const handle = async (payload) => console.log("processing", payload.toString());

while (true) {
  const { jobs } = await call("/queues/mail/lease", { lease_ms: 30000 });
  if (jobs.length === 0) await new Promise((resolve) => setTimeout(resolve, 1000));
  for (const job of jobs) {
    let outcome = "ack";
    try {
      await handle(Buffer.from(job.payload, "base64"));
    } catch {
      outcome = "nack";
    }
    await call(`/jobs/${job.id}/${outcome}`, { attempt: job.attempt });
  }
}
```

Save it as `worker.mjs`. It needs Node 18 or later.

</details>

<details>
<summary>The same worker in Go</summary>

```go
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"time"
)

type Job struct {
	ID      uint64 `json:"id"`
	Attempt uint32 `json:"attempt"`
	Payload []byte `json:"payload"` // encoding/json decodes the base64
}

func call(path string, body, out any) error {
	b, err := json.Marshal(body)
	if err != nil {
		return err
	}
	r, err := http.Post("http://127.0.0.1:7070"+path, "application/json", bytes.NewReader(b))
	if err != nil {
		return err
	}
	defer r.Body.Close()
	if r.StatusCode >= 300 {
		return fmt.Errorf("%s: %s", path, r.Status)
	}
	if out == nil {
		return nil
	}
	return json.NewDecoder(r.Body).Decode(out)
}

func handle(payload []byte) error {
	fmt.Printf("processing %s\n", payload)
	return nil
}

func main() {
	for {
		var leased struct{ Jobs []Job }
		if err := call("/queues/mail/lease", map[string]any{"lease_ms": 30000}, &leased); err != nil {
			log.Fatal(err)
		}
		if len(leased.Jobs) == 0 {
			time.Sleep(time.Second)
		}
		for _, job := range leased.Jobs {
			outcome := "ack"
			if handle(job.Payload) != nil {
				outcome = "nack"
			}
			path := fmt.Sprintf("/jobs/%d/%s", job.ID, outcome)
			if err := call(path, map[string]any{"attempt": job.Attempt}, nil); err != nil {
				log.Print(err)
			}
		}
	}
}
```

</details>

These examples exit, or log and move on, when a request fails. A production worker should also retry lost responses and treat 409 as described [below](#responses-and-retries).

## When to use it

The descriptions of other systems reflect their documentation as of January 2027.

**durq.** One process and one directory on local disk, used over HTTP from any language. Every accepted job is fsynced before the response, and there is no weaker mode to configure by mistake. A crashed worker's job is recovered when its lease expires. Enqueues can be made idempotent, and each delivery carries an attempt number that can serve as a fencing token. Jobs can be scheduled for any future time, and leases extended indefinitely. Use it for work on a single machine where losing an accepted job is unacceptable and running a database, a broker or a cloud dependency for the queue is not worthwhile: appliances and on-premises installs, edge nodes, single-server applications, or services in several languages that share a host. Don't use it when the queue must survive the loss of that machine, or when you need a system with a production track record. durq has none yet.

**Sidekiq and other Redis-backed queues.** Durability is a property of the Redis configuration. With the append-only file at its default policy, Redis fsyncs once per second and [may lose a second of writes](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/); `appendfsync always` closes that window. Separately, open-source Sidekiq removes a job from Redis when it fetches it, so a job in progress when the process crashes [is lost](https://github.com/sidekiq/sidekiq/wiki/Reliability). Sidekiq Pro's `super_fetch` addresses this, recovering such jobs when a process restarts or by a periodic check. Use Sidekiq for a Ruby application that wants its job framework, recurring jobs, web UI and ecosystem. durq provides none of those.

**Amazon SQS.** SQS [stores each message in multiple availability zones](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/standard-queues.html) before acknowledging it. That is stronger than anything a single machine can offer, and there is nothing to operate. If you run in AWS and can accept the dependency, prefer it. durq is for when you can't: offline or on-premises systems, or data that must stay on the host. SQS delays a message by [at most 15 minutes and retains it for at most 14 days](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/quotas-messages.html), and caps processing at [12 hours from receipt](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-visibility-timeout.html). durq has none of these limits.

**A table in PostgreSQL**, directly with `SKIP LOCKED` or through a library such as [River](https://riverqueue.com/docs). If you already run PostgreSQL, this is usually the right answer. A job can be enqueued in the same transaction as the data it concerns, which durq cannot do: a crash between your commit and your enqueue can leave one without the other. durq is for systems that have no such database, or that want queue traffic kept off it.

**RabbitMQ.** [Quorum queues](https://www.rabbitmq.com/docs/quorum-queues) replicate across nodes and keep confirmed messages as long as a majority survives. Use them when the queue must outlive a machine, or when you need routing and fan-out. durq has neither.

**beanstalkd** is the closest in shape: one small server with leases, delays and priorities. Its persistence is optional. With the binlog enabled it [fsyncs every 50 ms by default](https://github.com/beanstalkd/beanstalkd/blob/master/doc/beanstalkd.ronn), or on every write with `-f 0`. Use it when you want a mature server of this kind, or need priorities. durq differs in having idempotent enqueue, attempt numbers, and the failure testing described below.

If one of these established systems already meets your requirements, that is a strong argument for it.

## Guarantees

### System model

durq is one process on one machine, writing to one local filesystem. The process may crash at any instruction, and the machine may lose power at any time. After a power failure, writes that were not fsynced may be lost, partially applied, or replaced with garbage, and unsynced directory operations may or may not survive. An fsync may fail, and a failed fsync may have discarded data.

We assume that a successful fsync (`F_FULLFSYNC` on macOS) makes data durable. A device that acknowledges flushes it has not performed can violate every durability guarantee below.

### What holds

**Durability.** Once an enqueue, lease, ack, nack, extend, retry or delete is acknowledged with a 2xx, its effect survives process crashes and power loss. The same goes for whatever a read or a refusal showed, such as the counts in `stats` or a 409: no answer is given before the state behind it is durable. The one exception is deliberate: a restart ends all leases, including extended ones.

**At-least-once delivery.** An acknowledged job is delivered until it is acked, exhausts its attempts, or is deleted. It may be delivered more than once. In particular, a worker that completes its work but crashes before acking will cause a redelivery, so handlers must be idempotent.

**Lease exclusivity.** At most one lease on a job is valid at a time. Each delivery carries an attempt number which increases strictly over the life of the job, across restarts. Any ack, nack or extend with a superseded or expired attempt is rejected with 409. Lease deadlines use a monotonic clock, so wall-clock jumps do not affect them.

Exclusivity applies to the queue's own state. A worker that is paused past its deadline can still act on external systems while a second worker holds the job. Where that matters, pass the job id and attempt number downstream as a fencing token.

**Bounded attempts.** A job is delivered at most `max_attempts` times, plus any attempts granted by `retry`, then becomes dead. A crash during a delivery counts as an attempt. Dead jobs are kept until they are retried or deleted.

**Idempotent enqueue.** While a job with a given key exists in a queue, and for a time after it is acked, enqueueing that key again returns that job. Deleting the job releases the key at once. This protects retries of an enqueue, not deduplication over all time.

**Recognized repeats.** Finished jobs are remembered for 10 minutes, the latest 100,000 of them, and both limits can be set (`--remember-ms`, `--remember-jobs`). Above about 170 finished jobs a second, the second limit makes the time shorter. So a request whose answer was lost can be sent again:

| Request | Sent again |
|---|---|
| enqueue with a `key` | Returns the same job |
| ack | 204, if this attempt is the one that finished the job. Any other attempt gets 409 |
| nack | 204, if the job is waiting or dead and nobody has leased it since. It changes nothing |
| retry with `attempt` | 204, and the job gets no further attempts |
| delete | 404, which means it is gone |

Three requests have no such protection. An extend that is repeated extends twice. An unanswered lease holds its jobs until it runs out. An enqueue without a key adds another job. The time is measured on the wall clock, so setting that forward forgets sooner. Memory survives restarts, but not `durq salvage`.

**Ordering.** A lease returns due jobs by `run_at`, then by id. Because of retries and concurrent workers, this is not FIFO processing. `run_at` uses the wall clock.

**Fail-stop.** After any failed write or fsync, durq stops acknowledging requests and exits. It never retries an fsync. On restart it recovers from the log.

**Corruption is detected, with one exception.** Records carry CRC-32C checksums. If a record that was acknowledged has been damaged, durq refuses to open the log rather than continue without it. Damage in the middle of the log is recognized by the intact batch after it. Damage or truncation that runs to the end of the newest segment looks like a write torn by a crash, so durq also keeps a note, in the file `durable`, of how far the log was known to be durable. A log that ends before its note is refused.

The exception is what the note does not cover. It is written after every commit but fsynced only about once a second, and when the queue opens or closes or a segment is finished, which keeps it out of the way of commits. After the process is killed, the note covers every acknowledged operation. After a power loss it may be about a second old. It is missing if the power went while it was being emptied, which happens every 240 commits and lasts for one fsync. Damage that then reaches the end of the newest segment is undetected if the log still reaches the note, and every batch after the note, back to the start of that segment at most, can be discarded silently. The same holds if the note could not be written (`durq_note_ok` is 0), if someone deleted it, or if an older version of durq wrote the newest batches. [DESIGN.md](DESIGN.md#files) has the details.

**Damage is not repaired.** durq keeps one copy of the log. `durq salvage` writes what is left of a damaged queue to a new directory and lists what is lost; it is never run automatically.

### What does not hold

**An unanswered request is indeterminate.** A timeout or dropped connection means the operation may or may not have taken effect. Repeat it to find out, as [above](#what-holds).

## Testing

These are tests, not proofs. They show the absence of violations in the executions we ran. Model checking is exhaustive, but only over a model and only within its bounds.

Every push runs all of the kinds of test below for a few minutes, except power loss. Longer runs, with new seeds and larger models, are scheduled nightly and weekly.

### Simulation

The queue, log and recovery code access the disk, clock and randomness through interfaces, so the same code runs in production and in a deterministic, single-threaded simulator. The simulated disk implements the system model above: it tears and drops unsynced writes, loses unsynced renames, fails writes and fsyncs, runs out of space, and corrupts data at rest. After each operation, responses are compared with a reference model. After each crash, the recovered state must equal the model's state at some prefix of the log that includes every acknowledged operation.

For 1.0.0 we ran 100,000 seeds of 10,000 steps each:

| | |
|---|---|
| Steps | 1,000,000,000 |
| Crashes, including crashes during recovery and compaction | 10,930,611 |
| Injected I/O failures | 4,803,451 |
| Corruptions of acknowledged data | 738,032 |
| Invariant violations | 0 |

A run is a pure function of its seed, so a failure can be replayed exactly and reduced to a minimal trace. Simulation found four defects during development, including one in the release candidate that first appeared at seed 49,457. All are fixed, and [BUGS.md](BUGS.md) documents each with its trace.

### Model checking

Four TLA+ specifications, checked with TLC, describe group commit, the log with its snapshots and compaction, leases and keys, and the disk space kept free. A process crash or a power loss may come between any two disk calls, any call may fail, and a failed fsync may discard what it was asked to write. The properties include liveness: every caller is answered, recovery finishes, and every job ends. [spec/README.md](spec/README.md) describes them.

Each specification is also checked with known bugs put back, 44 in all, and must report every one. Model checking found three real defects. The most serious: after a crash while a segment was being created, a damaged log was refused once and then accepted on the next start, without the damaged jobs. Another: after a failed directory fsync and a restart, recovery could delete log segments that were still needed ([BUGS.md](BUGS.md), numbers 5, 7 and 8).

The specifications are tied to the code by traces. The simulator records every disk call, answer and recovered state, and TLC checks that the specifications allow each one. This shows agreement on the runs that were traced, not in general.

### Linearizability

Five concurrent HTTP clients use two queues while the server is killed with `SIGKILL` or stopped with `SIGTERM`, again and again. Every request and answer is recorded, and a checker searches for an order of effects that explains all of them: each request takes effect between being sent and being answered, or not at all if the server died first, and a kill undoes nothing that was acknowledged.

| Histories | Restarts | Answers | Requests cut off | Not linearizable |
|---:|---:|---:|---:|---:|
| 110 | 1,000 | 71,812 | 5,000 | 0 |

The checker rejected all 250 histories in which one answer had been altered, and every one of 14 servers built with a bug.

The same property is checked inside the process: real threads call the queue on the simulated disk, with compactions and failing fsyncs beside them, and then the power is cut. The same runs are made in virtual time, where a seed picks which caller goes next, so that a failure can be repeated. These tests found a second defect. A compaction requested by a program that embeds the library could leave its waiting threads asleep; the server was not affected ([BUGS.md](BUGS.md), number 6).

### Fault injection on the real server

| Test | Iterations | Lost acknowledged jobs | Duplicated keyed enqueues |
|---|---|---|---|
| `SIGKILL` under concurrent load, macOS | 1,000 | 0 | 0 |
| Power loss under concurrent load: a Linux VM on ext4, terminated by its host | 200 | 0 | 0 |
| The same on XFS | 50 | 0 | 0 |
| The same on btrfs | 50 | 0 | 0 |

After each restart the test reconciles every job against what clients were told, and resends unanswered enqueues with their original keys and unanswered acks with their attempts. A resent ack that is refused means that the job must still be there. Terminating the VM discards the guest's page cache. It does not exercise the volatile cache of a physical drive. A server built without fsync fails this test on all three filesystems.

### Other checks

- **Lease protocol:** exhaustive exploration of 2 workers, 2 jobs and 2 attempts. All 205 reachable states are safe, and the implementation agrees with the model on all 893 transitions.
- **Corruption:** every byte of a small log is damaged in turn. Each case is refused or harmless. The newest segment is also cut short, or overwritten from some byte to its end, and must be refused exactly when its note covers what was lost.
- **Arbitrary bytes:** records, snapshots and whole directories are altered at random, usually with their checksums made right again. Recovery must refuse them or produce a queue that works and is the same when opened twice.
- **Salvage:** in the simulator, every queue that is damaged is also salvaged, and the result is compared with the model job by job: nothing intact may be left out, nothing may go missing or come back without being reported, and no attempt number may be given out twice. Two planted bugs are caught.
- **HTTP:** random requests go to two servers, plainly to one and chunked, split or pipelined to the other. Answers and state must match, and a refused request must change nothing.
- **Upgrades:** directories written by three earlier versions, and by this one, open with the same jobs, attempts, keys and counts, also with a note left behind by a newer version.
- **Mutation testing:** the core, log and queue code is changed in one small way at a time, and some test must notice. Mutants that change nothing observable are listed, with reasons, in `scripts/mutants.txt`.
- **Concurrency and memory safety:** no reports from ThreadSanitizer under 32 concurrent clients, or from AddressSanitizer under malformed and truncated requests.

### What was not tested

- Power loss on physical hardware.
- Filesystems other than APFS, ext4, XFS and btrfs. On APFS, processes were killed but the power was not cut.
- Long-running production load. The longest continuous run is 90 seconds.

[DESIGN.md](DESIGN.md) lists the invariants and the methodology, including how we checked that the simulator detects known faults.

## Performance

Throughput is governed by fsync latency and concurrency. Requests that arrive during one fsync are committed together by the next, so throughput rises with the number of clients while latency stays near one or two fsyncs.

Enqueue over HTTP, one 3-byte job per request, each client waiting for its response. Apple M5 laptop, internal SSD, macOS, with `F_FULLFSYNC` taking about 4 ms:

| Clients | Jobs/s | p50 | p99 | Max |
|---:|---:|---:|---:|---:|
| 1 | 234 | 4.1 ms | 5.8 ms | 8 ms |
| 16 | 2,016 | 7.9 ms | 10.0 ms | 15 ms |
| 64 | 8,108 | 7.9 ms | 9.9 ms | 15 ms |
| 180 | 20,798 | 8.3 ms | 16.9 ms | 47 ms |

Reads and refusals take about 0.3 ms when nothing is being written. Otherwise they wait for the commit that covers what they show: with 16 clients mixing writes, reads and refusals, p50 is 4 ms for `stats` and 7 ms for a 409.

The storage engine alone, one thread, 256-byte payloads:

| Operation | Per fsync | Ops/s | p50 | p99 |
|---|---:|---:|---:|---:|
| enqueue | 1 | 250 | 4.0 ms | 4.9 ms |
| enqueue | 16 | 3,783 | 4.0 ms | 7.6 ms |
| enqueue | 256 | 58,307 | 4.0 ms | 5.1 ms |
| lease, then ack | 1 | 124 | 8.0 ms | 10.1 ms |
| lease, then ack | 16 | 1,989 | 8.0 ms | 10.0 ms |
| lease, then ack | 256 | 30,208 | 7.9 ms | 10.0 ms |

Each HTTP figure comes from a 4-second run with the clients on the same machine. We have no figures for server hardware. `durq bench --dir NEW_DIR --batch N` measures the storage engine on yours.

## Limitations

- **No replication.** Losing the disk loses the queue.
- **No authentication or TLS.** durq binds to 127.0.0.1, and any local process can use it. Remote access needs a proxy that provides both.
- **Unfinished jobs are held in memory:** roughly 1.1 GB for 1.1 million jobs of 256 bytes. Past a configurable limit, or when disk space runs low, new jobs are refused with 507 while existing jobs can still be completed.
- **Compaction pauses requests** while it writes and fsyncs a snapshot of every unfinished job. On the laptop above this took 0.2 to 0.4 seconds per million 8-byte jobs, and 0.5 to 0.6 seconds per million 256-byte jobs.
- **Workers poll.** There is no blocking lease.
- **Maturity.** durq has not been used in production. It is written in [Blood](https://github.com/anomalyco/blood), whose compiler is pre-alpha, and a compiler defect could invalidate any of the above.

## HTTP API

Request and response bodies are JSON. Payloads are base64, up to 1 MiB decoded. Defaults are in parentheses. Queue names are percent-encoded and may hold anything but a slash.

| Request | Body | Success |
|---|---|---|
| `POST /queues/{q}/jobs` | `payload`, `run_at_ms` (now), `max_attempts` (5), `key` (none) | 201 `{"id"}`; 200 if the key names a job already |
| `POST /queues/{q}/lease` | `max` (1, at most 64), `lease_ms` (30000) | 200 `{"jobs":[{"id","attempt","payload"}]}` |
| `POST /jobs/{id}/ack` | `attempt` | 204 |
| `POST /jobs/{id}/nack` | `attempt`, `retry_ms` (1 s, doubling to 10 min, with jitter) | 204 |
| `POST /jobs/{id}/extend` | `attempt`, `by_ms` | 204 |
| `POST /jobs/{id}/retry` | `attempts` (5), `attempt` (none) | 204; gives a dead job more attempts. Name the `attempt` it died at, as `dead` lists it, to make this safe to repeat |
| `DELETE /jobs/{id}` | | 204; the job must not be leased |
| `GET /queues` | | 200, every queue with its counts |
| `GET /queues/{q}/stats` | | 200 `{"ready","leased","dead","done"}` |
| `GET /queues/{q}/dead?after=ID` | | 200, up to 64 dead jobs with larger ids |
| `GET /healthz` | | 200 |
| `GET /metrics` | | 200, Prometheus text format |

### Responses and retries

| Response | Meaning | Client action |
|---|---|---|
| 409 to ack, nack or extend | The lease is no longer valid: another attempt finished the job, or it was or will be given to another worker | Abandon the job |
| 507 | No room for new jobs | Back off; existing jobs can still be completed |
| 503 | The server is overloaded or stopping, possibly after a disk failure | Retry with backoff |
| None | Indeterminate | Repeat the request. For an enqueue, use the same `key`; for a retry, name the `attempt` |

## Building and running

durq needs Clang and Blood 0.0.30. It has been tested on macOS and Linux, on arm64.

```sh
curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.30/tools/install/install.sh -o install-blood.sh
sh install-blood.sh --version 0.0.30
export PATH="$HOME/.blood/bin:$PATH"

git clone https://github.com/bryanwoods/durq && cd durq
blood build durq.main --release -o durq
./durq serve --dir ./data --port 7070
```

`durq inspect --dir ./data` verifies a log's checksums without modifying it. [OPERATING.md](OPERATING.md) covers supervision, monitoring, sizing, backup and recovery.

To repeat the tests:

```sh
blood test                          # unit, property and model checks
./durq sim --seeds 100000           # the simulation above
scripts/kill9.sh 1000               # SIGKILL under load
scripts/powercut.sh 150             # VM power loss; needs Docker
scripts/drivecache.sh 10 60         # what a drive's own cache may lose; needs Docker
python3 scripts/hammer.py ./durq    # concurrent clients
python3 scripts/hostile.py ./durq   # malformed and stalled requests
python3 scripts/soak.py ./durq 90   # memory and disk growth
```

## Further reading

- [DESIGN.md](DESIGN.md): log format, commit protocol, recovery, invariants
- [BUGS.md](BUGS.md): defects found, with traces
- [WRITEUP.md](WRITEUP.md): notes on the simulation work
- [NOTES.md](NOTES.md): implementation notes and departures from the original specification

MIT licensed.
