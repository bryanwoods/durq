# durq

A durable job queue written in [Blood](https://github.com/anomalyco/blood), whose guarantees are checked by deterministic simulation. Jobs are delivered at least once under a lease, retried with backoff, and set aside after too many attempts.

It is a v1 on a pre-alpha compiler. Don't trust it with jobs you can't lose.

## Try it

Install Blood 0.0.29 and Clang, then:

```sh
blood build durq.main --release -o durq
./durq serve --dir ./data
```

```sh
U=http://127.0.0.1:7070
curl -d '{"payload":"aGVsbG8="}' $U/queues/mail/jobs        # {"id":1}
curl -d '{"lease_ms":30000}' $U/queues/mail/lease           # {"jobs":[{"id":1,"attempt":1,"payload":"aGVsbG8="}]}
curl -d '{"attempt":1}' $U/jobs/1/ack                       # 204
./durq inspect --dir ./data --records
```

## HTTP

The server listens on 127.0.0.1 only, with no TLS and no authentication. Payloads are base64.

| Request | Body (defaults) | Answer |
|---|---|---|
| `POST /queues/{q}/jobs` | `payload`, `run_at_ms` (now), `max_attempts` (5) | 201 `{"id"}` |
| `POST /queues/{q}/lease` | `max` (1, at most 64), `lease_ms` (30000) | 200 `{"jobs":[{"id","attempt","payload"}]}` |
| `POST /jobs/{id}/ack` | `attempt` | 204 |
| `POST /jobs/{id}/nack` | `attempt`, `retry_ms` (backoff) | 204 |
| `POST /jobs/{id}/extend` | `attempt`, `by_ms` | 204 |
| `GET /queues/{q}/stats` | | 200 `{"ready","leased","dead","done"}` |
| `GET /queues/{q}/dead` | | 200, up to 64 jobs |

`attempt` is the one the lease returned. If another delivery has started since, or the job is finished, the answer is 409. After a disk failure every request answers 503 until the server is restarted.

A request that gets no answer may still have taken effect.

## Commands

| Command | Does |
|---|---|
| `durq serve --dir D` | serves a queue directory; SIGTERM stops it cleanly |
| `durq enqueue --dir D --queue Q TEXT` | adds a job directly, when no server is running |
| `durq inspect --dir D` | checks every CRC without changing anything |
| `durq sim --seeds N` | looks for broken guarantees on a simulated disk |
| `durq sim --replay TOKEN` | repeats one failure exactly |
| `durq sim --canaries` | plants nine known bugs; each must be caught |
| `durq bench --dir D --batch N` | measures this machine's disk |

## Checks

```sh
blood test                          # unit, model and property tests
./durq sim --seeds 1000             # about 15 seconds on 10 cores
python3 scripts/api.py ./durq       # every route and error code
scripts/kill9.sh 1000               # kill -9 under load, about 90 seconds
```

## Read more

- [WRITEUP.md](WRITEUP.md): what the simulator caught, and the benchmarks
- [DESIGN.md](DESIGN.md): how it works, what is checked and what isn't
- [BUGS.md](BUGS.md): real bugs, with replay tokens
- [NOTES.md](NOTES.md): the Blood survey, changes from the spec, known limits

MIT licensed.
