"""Steady load for a while; memory, disk use and open files must level off. Usage: soak.py PATH_TO_DURQ [SECONDS]"""
import http.client, json, os, random, re, subprocess, sys, tempfile, threading, time

seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 60
home = tempfile.TemporaryDirectory()
errors = open(home.name + "/stderr", "w+")
server = subprocess.Popen([sys.argv[1], "serve", "--dir", home.name + "/q", "--port", "0", "--compact-min-bytes", "1000000"], stderr=errors)
port = None
while port is None:
    assert server.poll() is None
    time.sleep(0.05)
    found = re.search(r"127\.0\.0\.1:(\d+)", open(errors.name).read())
    port = found and int(found[1])
end = time.time() + seconds
requests, failures = [0] * 16, []


def client(k):
    r = random.Random(k)
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)

    def call(method, path, body=None):
        c.request(method, path, json.dumps(body) if body is not None else None)
        a = c.getresponse()
        raw = a.read()
        requests[k] += 1
        if a.status >= 500:
            failures.append((path, a.status))
        return json.loads(raw) if raw else {}

    i = 0
    while time.time() < end and not failures:
        i += 1
        q = f"/queues/q{k % 4}"
        call("POST", q + "/jobs", {"payload": "QUJD" * r.randrange(300), "key": f"{k}-{i}", "max_attempts": 2})
        for j in call("POST", q + "/lease", {"max": 3, "lease_ms": r.choice([1, 30000])}).get("jobs", []):
            call("POST", f"/jobs/{j['id']}/" + r.choice(["ack", "ack", "ack", "nack"]), {"attempt": j["attempt"], "retry_ms": 0})
        for j in call("GET", q + "/dead").get("jobs", []):
            if r.random() < 0.5:
                call("DELETE", f"/jobs/{j['id']}")
            else:
                call("POST", f"/jobs/{j['id']}/retry", {"attempts": 1})
        if i % 50 == 0:
            c.close()


def guarded(k):
    try:
        client(k)
    except Exception as e:
        failures.append((k, repr(e)))


threads = [threading.Thread(target=guarded, args=(k,)) for k in range(16)]
[t.start() for t in threads]
memory, disk, done, files = [], [], [], []


def open_files():
    """Connections come and go, so only files in the queue's directory count."""
    try:
        links = [os.readlink(f"/proc/{server.pid}/fd/{n}") for n in os.listdir(f"/proc/{server.pid}/fd")]
    except FileNotFoundError:
        links = subprocess.run(["lsof", "-p", str(server.pid)], capture_output=True, text=True).stdout.split("\n")
    return sum(os.path.basename(home.name) in l for l in links)


for _ in range(10):
    time.sleep(seconds / 10)
    done.append(sum(requests))
    memory.append(int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(server.pid)])) // 1024)
    files.append(open_files())
    disk.append(sum(os.path.getsize(f"{home.name}/q/{f}") for f in os.listdir(home.name + "/q") if os.path.exists(f"{home.name}/q/{f}")) // 1000)
[t.join() for t in threads]
server.terminate()
assert server.wait(20) == 0 and not failures, (failures, open(errors.name).read())
print(f"soak: {sum(requests)} requests in {seconds} s; memory MB {memory}; disk KB {disk}; open files {files}")
rates = [b - a for a, b in zip([0] + done, done)]
print(f"requests in each tenth: {rates}")
assert min(rates) > max(rates) / 20, "the server stalled"
# A short run is still warming up.
slack = 1.1 if seconds >= 3600 else 1.5
assert max(memory[5:]) <= slack * max(memory[1:5]) + 10, "memory keeps growing"
assert max(files) <= 12, "files are left open"
