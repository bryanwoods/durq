# Running durq

## Start it

`deploy/durq.service` is a systemd unit. Any supervisor works, as long as it restarts the process when it exits with an error.

The server listens on 127.0.0.1 and has no authentication: **anyone who can run a program on the machine can use the queue.** Requests from web pages are refused. To reach it from elsewhere, put a proxy that handles TLS and authentication in front. It must send `Host: 127.0.0.1` and drop any `Origin` header.

## Watch it

| Signal | Meaning |
|---|---|
| `GET /healthz` is not 200 | the disk failed, or the server is overloaded or gone |
| `durq_refused_full_total` rises | new jobs are being refused for lack of room |
| `durq_disk_free_bytes` falls | act before jobs are refused |
| `durq_queue_jobs{state="dead"}` rises | jobs are running out of attempts |
| `durq_note_ok` is 0 | damage at the end of the log would go unnoticed; restart when the disk is healthy |
| `durq_commit_seconds` | how long the disk takes; every answer waits for it |

## When something goes wrong

**The disk fills up.** New jobs get 507. Leasing and finishing still work, and finished jobs free space. Room is kept for a restart and a compaction. If something else fills the disk completely, a write can still fail and stop the server. Free some space and start it again.

**A write fails.** Requests get 503, the reason goes to stderr, and the process exits with 1. Restarting recovers everything that was acknowledged.

**It refuses to start, saying the log is damaged.** Part of the log that had been safely written has changed, so the disk or something else altered it. durq won't guess. Run `durq inspect --dir D` to see where, and restore from a backup.

If it says that records are missing from the end of the log, the log was cut short or overwritten there, or files were deleted or copied while the server ran. To go on without those records, delete the file `durable` in the queue's directory. What was lost stays lost, and may include finished jobs coming back.

**Requests get no answer.** They may have taken effect. Send enqueues with a `key` so they are safe to repeat. Acks are safe to repeat: a 409 means the job is finished or was given to someone else.

## Back it up

Stop the server and copy the directory. Copying it while the server runs can give a set of files that don't belong together.

## Size it

- All unfinished jobs are held in memory: about 1.1 GB for 1.1 million jobs of 256 bytes.
- Give it a disk of at least five times the live data, plus 100 MB. New jobs are refused before the disk is full, so that the jobs already there can always be finished.
- `--max-live-bytes` (1 GiB) caps their size. Memory use can be three times that or more when jobs are small.
- Starting took under a second with 1.1 million jobs.
- A compaction pauses requests for 0.2 to 0.6 seconds per million jobs of up to 256 bytes on a laptop SSD, and longer on a slower disk.
- Dead jobs stay until they are retried or deleted.
- Queue names are remembered forever, so don't put ids in them.

## Upgrade it

Stop it, replace the binary, start it. Logs from older versions open. An older binary may refuse a log written by a newer one, so go back only with a backup.
