# durq

**A job queue that doesn't lose your jobs, and a simulator that tries very hard to prove otherwise.**

durq is one small server that keeps background jobs safe on disk. Hand it a job, and once it answers, that job survives crashes, `kill -9` and power cuts. Workers take jobs over plain HTTP, from any language. There is no database to run and no cluster to look after.

Plenty of queues say that. Here is what happened when we tried to break this one:

| We tried | How much | Acknowledged jobs lost |
|---|---|---|
| Simulated crashes, torn writes, failed fsyncs and full disks | **10.9 million crashes** in 1 billion steps | **0** |
| Killing the server with `kill -9` under load | 1,000 times | **0** |
| Cutting the power to a virtual Linux machine under load | 150 times | **0** |

Then we planted 11 bugs in durq on purpose, to check that the simulator could find them. It found all 11.

## What you get

- **An answer means it's on disk.** durq replies only after the fsync. No "usually", no flush interval to tune.
- **Crashed workers don't strand jobs.** Each job is leased for a limited time. If the worker disappears, the job goes to another one.
- **Retries that take care of themselves.** Failed jobs back off and try again. Ones that keep failing are set aside for you to inspect, retry or delete.
- **Safe to send twice.** Give a job a key, and repeating a request that timed out won't create a duplicate.
- **Calm when the disk fills up.** New jobs are refused early, so there is always room to finish the ones you have.
- **Honest about damage.** If the disk corrupts saved jobs, durq refuses to start and tells you where, instead of quietly skipping them. [One narrow case](DESIGN.md#files) can't be detected, and we say which.
- **Fast because it shares.** One fsync covers everyone waiting: **20,798 durable jobs per second** from 180 clients on a laptop (Apple M5), half of them answered within 8.3 ms.

## Try it in two minutes

You need Clang and [Blood](https://github.com/anomalyco/blood) 0.0.29, the language durq is written in:

```sh
curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.29/tools/install/install.sh -o install-blood.sh
sh install-blood.sh --version 0.0.29
export PATH="$HOME/.blood/bin:$PATH"
```

Get durq, build it and start it:

```sh
git clone https://github.com/bryanwoods/durq && cd durq
blood build durq.main --release -o durq
./durq serve --dir ./data
```

In another terminal, add a job, take it, and finish it:

```sh
U=http://127.0.0.1:7070
curl -d '{"payload":"aGVsbG8="}' $U/queues/mail/jobs   # {"id":1}
curl -d '{}' $U/queues/mail/lease                      # {"jobs":[{"id":1,"attempt":1,"payload":"aGVsbG8="}]}
curl -d '{"attempt":1}' $U/jobs/1/ack                  # finished, and gone
```

Now the fun part. Add a few more jobs, `kill -9` the server, and start it again. They're all still there.

## A complete worker

Nothing to install. This is plain Python:

```python
import base64, json, time, urllib.request

def call(path, body):
    request = urllib.request.Request("http://127.0.0.1:7070" + path, json.dumps(body).encode())
    with urllib.request.urlopen(request) as answer:
        return json.loads(answer.read() or "null")

while True:
    jobs = call("/queues/mail/lease", {"lease_ms": 30000})["jobs"]
    if not jobs:
        time.sleep(1)
    for job in jobs:
        try:
            print("working on", base64.b64decode(job["payload"]))
        except Exception:
            call(f"/jobs/{job['id']}/nack", {"attempt": job["attempt"]})  # try again later
        else:
            call(f"/jobs/{job['id']}/ack", {"attempt": job["attempt"]})   # done
```

Jobs are delivered **at least once**. If a worker dies after doing the work but before saying so, the job runs again, so make the work safe to repeat.

## Why you can believe it

Crash bugs hide in moments that almost never happen: power lost between two particular writes, or a disk that fails once and then works. Ordinary tests rarely get there.

durq's real queue, log and recovery code also runs inside a simulator that controls the disk and the clock. It pulls the plug at the worst times, tears writes in half, fills the disk and corrupts old data, then checks that every promise still holds. One number decides everything that happens, so **any failure can be replayed exactly**, and is automatically cut down to the few steps that matter.

It earns its keep. On the day 1.0 was due, simulation number 49,457 failed: working through a full queue could fill the disk. We fixed it, made the simulated disks harsher, and ran all 100,000 again. [Read the story](WRITEUP.md), or [every bug we found](BUGS.md).

Run it yourself:

```sh
./durq sim --seeds 1000    # a thousand simulated lives, in seconds
./durq sim --canaries      # plant 11 bugs and watch them get caught
```

## Is it for you?

**A good fit:** one machine, jobs you can't afford to drop, and no wish to run a database or broker just for a queue.

**Not a fit:** you need several machines to share the queue, jobs delivered in strict order of priority, or a server reachable from the network without a proxy in front.

**Know before you rely on it:**

- durq is new and has not run in production anywhere. Start with jobs you could recreate.
- Blood, its language, is pre-alpha.
- There is no replication. If the disk dies, the jobs on it die too.
- There is no login or encryption. durq listens only on the local machine, and any program there can use it.
- Unfinished jobs are held in memory, about 1 GB per million small ones.
- We have not yet cut the power to a physical machine, or measured speed on a Linux NVMe server.

## HTTP reference

Payloads are base64. Defaults are in brackets.

| Request | Body | Answer |
|---|---|---|
| `POST /queues/{q}/jobs` | `payload`, `run_at_ms` (now), `max_attempts` (5), `key` (none) | 201 `{"id"}`, or 200 if the key's job exists |
| `POST /queues/{q}/lease` | `max` (1, at most 64), `lease_ms` (30000) | 200 `{"jobs":[{"id","attempt","payload"}]}` |
| `POST /jobs/{id}/ack` | `attempt` | 204: finished |
| `POST /jobs/{id}/nack` | `attempt`, `retry_ms` (backoff) | 204: will be retried |
| `POST /jobs/{id}/extend` | `attempt`, `by_ms` | 204: more time |
| `POST /jobs/{id}/retry` | `attempts` (5) | 204: a dead job gets more attempts |
| `DELETE /jobs/{id}` | | 204: the job must not be leased |
| `GET /queues` | | 200, every queue with its counts |
| `GET /queues/{q}/stats` | | 200 `{"ready","leased","dead","done"}` |
| `GET /queues/{q}/dead?after=ID` | | 200, up to 64 dead jobs with larger ids |
| `GET /healthz`, `GET /metrics` | | 200; metrics are in Prometheus format |

- **`attempt`** is the number the lease gave you. It proves the job is still yours. **409** means it isn't: the job is finished, or someone else has it.
- **507** means there is no room for new jobs. Everything else keeps working.
- **503** means the disk failed. The server exits with the reason, and a restart recovers every acknowledged job.
- **No answer** means the request may or may not have happened. Repeat it, with a `key` if it adds a job. A key is forgotten once its job is finished or deleted.

## Commands

| Command | Does |
|---|---|
| `durq serve --dir D` | runs the server; SIGTERM stops it cleanly |
| `durq enqueue --dir D --queue Q TEXT` | adds a job directly, when no server is running |
| `durq inspect --dir D` | checks the files for damage without changing anything |
| `durq sim --seeds N` | looks for broken promises on a simulated disk |
| `durq sim --replay TOKEN` | repeats one failure exactly |
| `durq bench --dir D --batch N` | measures this machine's disk; use a new directory |

<details>
<summary><b>Run the whole test suite</b></summary>

```sh
blood test                          # unit, model and property tests
python3 scripts/api.py ./durq       # every route, and a real write failure
python3 scripts/hammer.py ./durq    # many clients at once
python3 scripts/hostile.py ./durq   # malformed, stalled and dropped requests
python3 scripts/soak.py ./durq 90   # memory and disk use must level off
scripts/kill9.sh 1000               # kill -9 under load, a few minutes
scripts/powercut.sh 100             # cut a virtual machine's power; needs Docker
```

</details>

## Read more

- [WRITEUP.md](WRITEUP.md): the bugs, the results and the benchmarks
- [OPERATING.md](OPERATING.md): running, monitoring, sizing, backups and recovery
- [DESIGN.md](DESIGN.md): how it works, what is checked and what isn't
- [BUGS.md](BUGS.md): every real bug, with a trace
- [NOTES.md](NOTES.md): what building on Blood was like

MIT licensed.
