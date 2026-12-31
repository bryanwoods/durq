"""Checks every HTTP route and error code against a running binary. Usage: api.py PATH_TO_DURQ"""
import base64, json, subprocess, sys, tempfile, threading, time, urllib.request, urllib.error

binary = sys.argv[1]
home = tempfile.TemporaryDirectory()


def start():
    p = subprocess.Popen([binary, "serve", "--dir", home.name + "/d", "--port", "0"], stderr=subprocess.PIPE, text=True)
    return p, p.stderr.readline().split()[2]


def call(method, path, body=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url + path, data, method=method), timeout=10) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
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
expect(call("POST", "/jobs/1/ack", {"attempt": 1}), 409)
expect(call("POST", "/jobs/2/nack", {"attempt": 1, "retry_ms": 0}), 204)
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

before = call("GET", "/queues/a/stats")
server.terminate()
assert server.wait() == 0
server, url = start()
expect(call("GET", "/queues/a/stats"), *before)
server.terminate()
server.wait()
print("api: ok")
