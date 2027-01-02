"""Checks every HTTP route and error code against a running binary. Usage: api.py PATH_TO_DURQ"""
import base64, json, resource, signal, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error

binary = sys.argv[1]
home = tempfile.TemporaryDirectory()


def start(name="d", flags=(), **options):
    p = subprocess.Popen([binary, "serve", "--dir", f"{home.name}/{name}", "--port", "0", *flags], stderr=subprocess.PIPE, text=True, **options)
    p.stderr.readline()
    return p, p.stderr.readline().split()[2]


def call(method, path, body=None, headers={}):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url + path, data, headers, method=method), timeout=10) as r:
            raw = r.read()
            kind = r.headers.get("Content-Type", "")
            return r.status, (json.loads(raw) if "json" in kind else raw.decode()) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def expect(got, status, body=None):
    assert got[0] == status and (body is None or got[1] == body), f"expected {status} {body}, got {got}"


b64 = lambda b: base64.b64encode(b).decode()
server, url = start()
expect(call("POST", "/queues/a/jobs", {"payload": b64(b"one")}), 201, {"id": 1})
expect(call("POST", "/queues/a/jobs", {"payload": b64(b"two"), "max_attempts": 1}), 201, {"id": 2})
later = int(time.time() * 1000) + 3_600_000
expect(call("POST", "/queues/a/jobs", {"payload": "", "run_at_ms": later}), 201, {"id": 3})
expect(call("POST", "/queues/a/jobs", {"payload": "!"}), 400)
expect(call("POST", "/queues/a/jobs", {"payload": "", "max_attempts": 0}), 400)
expect(call("POST", "/queues/a/jobs", b"{"), 400)
expect(call("POST", "/queues/" + "q" * 129 + "/jobs", {"payload": ""}), 413)
expect(call("POST", "/queues/a/jobs", {"payload": b64(b"x" * (1 << 20) + b"x")}), 413)
expect(call("POST", "/queues/big/jobs", {"payload": b64(b"x" * (1 << 20))}), 201, {"id": 4})
expect(call("POST", "/queues/b/lease", {}), 200, {"jobs": []})
expect(call("POST", "/queues/a/lease", b""), 200, {"jobs": [{"id": 1, "attempt": 1, "payload": b64(b"one")}]})
expect(call("POST", "/queues/a/lease", {"max": 9}), 200, {"jobs": [{"id": 2, "attempt": 1, "payload": b64(b"two")}]})
expect(call("GET", "/queues/a/stats"), 200, {"ready": 1, "leased": 2, "dead": 0, "done": 0})
expect(call("POST", "/jobs/1/ack", {"attempt": 2}), 409)
expect(call("POST", "/jobs/1/extend", {"attempt": 1, "by_ms": 2**63}), 204)
expect(call("POST", "/jobs/1/ack", {"attempt": 1}), 204)
# Asked again, the answer is the same, but not for another attempt.
expect(call("POST", "/jobs/1/ack", {"attempt": 1}), 204)
expect(call("POST", "/jobs/1/ack", {"attempt": 2}), 409)
expect(call("DELETE", "/jobs/1"), 404)
expect(call("POST", "/jobs/2/nack", {"attempt": 1, "retry_ms": 0}), 204)
expect(call("POST", "/jobs/2/nack", {"attempt": 1, "retry_ms": 0}), 204)
expect(call("POST", "/jobs/2/nack", {"attempt": 2, "retry_ms": 0}), 409)
expect(call("GET", "/queues/a/dead"), 200, {"jobs": [{"id": 2, "attempt": 1, "payload": b64(b"two")}]})
expect(call("POST", "/jobs/x/ack", {"attempt": 1}), 400)
expect(call("GET", "/jobs/1/ack"), 405)
expect(call("GET", "/nothing"), 404)

# A short lease expires and its token goes stale.
expect(call("POST", "/queues/c/jobs", {"payload": ""}), 201, {"id": 5})
expect(call("POST", "/queues/c/lease", {"lease_ms": 20}), 200, {"jobs": [{"id": 5, "attempt": 1, "payload": ""}]})
time.sleep(0.05)
expect(call("POST", "/jobs/5/ack", {"attempt": 1}), 409)

# Many callers at once share fsyncs and get distinct jobs.
ids = []
threads = [threading.Thread(target=lambda: ids.append(call("POST", "/queues/d/jobs", {"payload": ""})[1]["id"])) for _ in range(64)]
[t.start() for t in threads], [t.join() for t in threads]
assert len(set(ids)) == 64

# A repeated key gives back the same job, also once that job is finished, until it is deleted.
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "x"}), 201, {"id": 70})
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "x"}), 200, {"id": 70})
expect(call("POST", "/queues/k2/jobs", {"payload": "", "key": "x"}), 201, {"id": 71})
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "x" * 257}), 413)
expect(call("POST", "/queues/k/lease", {}), 200)
expect(call("DELETE", "/jobs/70"), 409)
expect(call("POST", "/jobs/70/ack", {"attempt": 1}), 204)
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "x"}), 200, {"id": 70})
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "y"}), 201, {"id": 72})
expect(call("DELETE", "/jobs/72"), 204)
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "y"}), 201, {"id": 73})

# Dead jobs can be retried, with attempt numbers carrying on, or deleted.
expect(call("POST", "/jobs/71/retry", {}), 409)
expect(call("POST", "/jobs/2/retry", {"attempts": 1, "attempt": 2}), 409)
expect(call("POST", "/jobs/2/retry", {"attempts": 1, "attempt": 1}), 204)
expect(call("POST", "/jobs/2/retry", {"attempts": 1, "attempt": 1}), 204)
expect(call("POST", "/jobs/2/retry", {"attempts": 1}), 409)
expect(call("POST", "/queues/a/lease", {}), 200, {"jobs": [{"id": 2, "attempt": 2, "payload": b64(b"two")}]})
expect(call("POST", "/jobs/2/ack", {"attempt": 1}), 409)
expect(call("POST", "/jobs/2/nack", {"attempt": 2}), 204)
expect(call("GET", "/queues/a/dead?after=1"), 200, {"jobs": [{"id": 2, "attempt": 2, "payload": b64(b"two")}]})
expect(call("GET", "/queues/a/dead?after=2"), 200, {"jobs": []})
expect(call("DELETE", "/jobs/2"), 204)
expect(call("DELETE", "/jobs/2"), 404)
expect(call("POST", "/jobs/2/retry", {}), 404)

# A lease that runs out on an idle queue is noticed without anyone asking.
expect(call("POST", "/queues/idle/jobs", {"payload": "", "max_attempts": 1}), 201)
expect(call("POST", "/queues/idle/lease", {"lease_ms": 1}), 200)
time.sleep(1.5)
expect(call("GET", "/queues/idle/stats"), 200, {"ready": 0, "leased": 0, "dead": 1, "done": 0})

# Web pages are refused, whether they say so or hide behind a name that points here.
expect(call("POST", "/queues/a/jobs", {"payload": ""}, {"Origin": "https://example.com"}), 403)
expect(call("GET", "/queues", None, {"Host": "evil.example:80"}), 403)
expect(call("GET", "/queues", None, {"Host": "localhost.evil.example"}), 403)
expect(call("GET", "/queues", None, {"Host": "localhost:1"}), 200)

expect(call("GET", "/healthz"), 200, {"status": "ok"})
names = [q["name"] for q in call("GET", "/queues")[1]["queues"]]
assert names == sorted(names) and "idle" in names, names
text = call("GET", "/metrics")[1]
assert "durq_up 1\n" in text and 'durq_queue_jobs{queue="idle",state="dead"} 1\n' in text, text

before = call("GET", "/queues/a/stats")
server.terminate()
assert server.wait() == 0
server, url = start()
expect(call("GET", "/queues/a/stats"), *before)
server.terminate()
server.wait()

# Finished jobs are remembered over a restart, and for only as long and as many as asked.
server, url = start()
expect(call("POST", "/jobs/1/ack", {"attempt": 1}), 204)
expect(call("POST", "/queues/k/jobs", {"payload": "", "key": "x"}), 200, {"id": 70})
server.terminate()
server.wait()
for flags, same in [(("--remember-ms", "300"), True), (("--remember-ms", "0"), False), (("--remember-jobs", "0"), False), (("--remember-jobs", "1"), True)]:
    server, url = start("-".join(flags), flags)
    for n in (1, 2):
        expect(call("POST", "/queues/a/jobs", {"payload": "", "key": f"k{n}"}), 201, {"id": n})
    for n in (1, 2):
        expect(call("POST", "/queues/a/lease", {}), 200)
        expect(call("POST", f"/jobs/{n}/ack", {"attempt": 1}), 204)
    expect(call("POST", "/jobs/2/ack", {"attempt": 1}), 204 if same else 409)
    expect(call("POST", "/queues/a/jobs", {"payload": "", "key": "k2"}), *((200, {"id": 2}) if same else (201, {"id": 3})))
    if "--remember-jobs" in flags:
        expect(call("POST", "/jobs/1/ack", {"attempt": 1}), 409)
    elif same:
        time.sleep(0.4)
        expect(call("POST", "/queues/a/jobs", {"payload": "", "key": "k2"}), 201, {"id": 3})
    server.terminate()
    server.wait()

# A write that really fails stops the server, with the reason, and what was confirmed survives.
def small_files():
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, 100_000))


server, url = start("limited", preexec_fn=small_files)
confirmed = 0
while True:
    status, _ = call("POST", "/queues/a/jobs", {"payload": b64(b"x" * 3000)})
    if status != 201:
        assert status == 503, status
        break
    confirmed += 1
assert server.wait(10) == 1
reason = server.stderr.read()
assert "stopped because the disk failed: append" in reason, reason
server, url = start("limited")
ready = call("GET", "/queues/a/stats")[1]["ready"]
assert confirmed <= ready <= confirmed + 1, (confirmed, ready)
server.terminate()
server.wait()
print("api: ok")
