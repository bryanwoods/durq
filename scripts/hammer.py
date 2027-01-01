"""Many clients at once against a server with tiny log files. Usage: hammer.py PATH_TO_DURQ

Build with `blood build durq.main --tsan -o durq-tsan` first to have ThreadSanitizer watch."""
import http.client, json, re, subprocess, sys, tempfile, threading, time

CLIENTS, ROUNDS = 32, 150
home = tempfile.TemporaryDirectory()
errors = open(home.name + "/stderr", "w+")
server = subprocess.Popen([sys.argv[1], "serve", "--dir", home.name + "/q", "--port", "0",
                           "--segment-bytes", "20000", "--compact-min-bytes", "40000"], stderr=errors)
port = None
while port is None:
    assert server.poll() is None, open(errors.name).read()
    time.sleep(0.05)
    found = re.search(r"127\.0\.0\.1:(\d+)", open(errors.name).read())
    port = found and int(found[1])

wrong, acked, slowest, lock = [], [], [0.0], threading.Lock()


def client(k):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)

    def call(method, path, body=None):
        began = time.time()
        c.request(method, path, json.dumps(body) if body is not None else None)
        r = c.getresponse()
        raw = r.read()
        slowest[0] = max(slowest[0], time.time() - began)
        return r.status, raw

    for i in range(ROUNDS):
        status, _ = call("POST", "/queues/q/jobs", {"payload": "QUJD" * 50, "key": f"{k}-{i}"})
        if status != 201:
            wrong.append(("enqueue", status))
        for j in json.loads(call("POST", "/queues/q/lease", {"max": 2})[1])["jobs"]:
            status, _ = call("POST", f"/jobs/{j['id']}/ack", {"attempt": j["attempt"]})
            if status != 204:
                wrong.append(("ack", status))
            with lock:
                acked.append(j["id"])
        if i % 20 == k % 20:
            call("GET", "/metrics")


threads = [threading.Thread(target=client, args=(k,)) for k in range(CLIENTS)]
[t.start() for t in threads], [t.join() for t in threads]
server.terminate()
code = server.wait()
races = open(errors.name).read().count("WARNING: ThreadSanitizer")
assert not wrong, wrong[:5]
assert len(acked) == len(set(acked)), "a job was acked twice"
assert code == 0 and races == 0, open(errors.name).read()[:4000]
print(f"hammer: ok, {len(acked)} jobs done, slowest request {slowest[0] * 1000:.0f} ms")
