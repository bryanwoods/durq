"""One shard of kill9.sh: load the server, kill it, restart it, check, repeat."""
import base64, http.client, json, os, random, signal, subprocess, sys, threading, time

binary, home, port, rounds, seed = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
longest = float(sys.argv[6]) if len(sys.argv) > 6 else 0.2
rng = random.Random(seed)
os.makedirs(home)
data = os.path.join(home, "data")
client_log = open(os.path.join(home, "client.log"), "w")

lock = threading.Lock()
payloads = {}      # id -> payload, for every enqueue the server confirmed
done = set()       # ids whose ack the server confirmed
unsure = set()     # ids whose ack was sent but never answered
unsure_new = 0     # enqueues sent but never answered
leases = set()     # every (id, attempt) handed out
seen = set()       # unconfirmed enqueues that later turned up
acks = {}          # job -> attempt, for acks sent but never answered
last = None        # the last ack that was confirmed
keys = {}          # key -> payload, for enqueues sent but never answered
owner = {}         # payload -> the one job id that may carry it
problems = []
counts = {"enqueue": 0, "lease": 0, "ack": 0, "stale": 0, "kills": 0, "retried": 0, "drains": 0}


def log(*event):
    client_log.write(json.dumps(event) + "\n")


def problem(text):
    problems.append(text)
    print(f"shard {seed}: LOST OR WRONG: {text}", flush=True)


class Client:
    def __init__(self):
        self.c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)

    def call(self, path, body=None):
        self.c.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None)
        r = self.c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw else None


def took(jobs):
    """Checks what a lease call returned. Call with the lock held."""
    for j in jobs:
        key = (j["id"], j["attempt"])
        if key in leases:
            problem(f"lease {key} was handed out twice")
        leases.add(key)
        if j["id"] in done:
            problem(f"job {j['id']} came back after its ack was confirmed")
        if owner.setdefault(j["payload"], j["id"]) != j["id"]:
            problem(f"jobs {owner[j['payload']]} and {j['id']} came from one enqueue")
        if j["id"] in payloads:
            if payloads[j["id"]] != j["payload"]:
                problem(f"job {j['id']} came back with a different payload")
        else:
            seen.add(j["id"])


def load(stop, r):
    global unsure_new, last
    c = Client()
    held = []
    sent = None
    try:
        while not stop.is_set():
            roll = r.random()
            if roll < 0.5 or (roll < 0.8 and not held and r.random() < 0.3):
                payload = base64.b64encode(r.randbytes(16 + r.randrange(600))).decode()
                sent = ("enqueue", payload)
                status, out = c.call("/queues/q/jobs", {"payload": payload, "max_attempts": 1000000, "key": payload[:20]})
                sent = None
                with lock:
                    if status != 201:
                        problem(f"enqueue answered {status}")
                        return
                    if out["id"] in payloads:
                        problem(f"id {out['id']} was given out twice")
                    payloads[out["id"]] = payload
                    if owner.setdefault(payload, out["id"]) != out["id"]:
                        problem(f"job {out['id']} came from an enqueue that already made {owner[payload]}")
                    counts["enqueue"] += 1
                    log("enqueued", out["id"])
            elif not held:
                status, out = c.call("/queues/q/lease", {"max": r.randrange(1, 5), "lease_ms": 60000})
                with lock:
                    if status != 200:
                        problem(f"lease answered {status}")
                        return
                    took(out["jobs"])
                    counts["lease"] += len(out["jobs"])
                held = out["jobs"]
            else:
                j = held.pop()
                sent = ("ack", j["id"], j["attempt"])
                status, _ = c.call(f"/jobs/{j['id']}/ack", {"attempt": j["attempt"]})
                sent = None
                with lock:
                    if status != 204:
                        problem(f"ack of a held lease answered {status}")
                        return
                    done.add(j["id"])
                    last = (j["id"], j["attempt"])
                    counts["ack"] += 1
                    log("acked", j["id"])
    except (OSError, http.client.HTTPException, ValueError):
        with lock:
            if sent and sent[0] == "enqueue":
                unsure_new += 1
                keys[sent[1][:20]] = sent[1]
            if sent and sent[0] == "ack":
                unsure.add(sent[1])
                acks[sent[1]] = sent[2]


def start():
    p = subprocess.Popen(
        [binary, "serve", "--dir", data, "--port", str(port), "--workers", "16", "--segment-bytes", "20000",
         "--compact-min-bytes", "60000"], stderr=subprocess.PIPE, text=True)
    line = p.stderr.readline() + p.stderr.readline()
    if "serving" not in line:
        problem(f"the server did not start: {line.strip()} {p.stderr.read().strip()}")
        sys.exit(1)
    return p


def check_counts(c):
    _, s = c.call("/queues/q/stats")
    live = s["ready"] + s["leased"] + s["dead"]
    known_open = len(payloads.keys() - done)
    low = known_open - len(unsure - done)
    high = known_open + unsure_new
    if not low <= live <= high:
        problem(f"{live} jobs are live, expected {low} to {high}")


def retry(c):
    """Sends every unanswered request again. Each enqueue must end up as exactly one job, also if that job is
    finished by now, and each ack tells whether the first one got through."""
    global unsure_new
    for key, payload in list(keys.items()):
        status, out = c.call("/queues/q/jobs", {"payload": payload, "max_attempts": 1000000, "key": key})
        if status not in (200, 201):
            problem(f"a repeated enqueue answered {status}")
        if owner.setdefault(payload, out["id"]) != out["id"]:
            problem(f"repeating an enqueue made job {out['id']} beside {owner[payload]}")
        payloads[out["id"]] = payload
        counts["retried"] += 1
        unsure_new -= 1
    for ident, attempt in acks.items():
        status, _ = c.call(f"/jobs/{ident}/ack", {"attempt": attempt})
        if status == 204:
            done.add(ident)
        elif status != 409:
            problem(f"a repeated ack answered {status}")
        # If it did not get through, the job is still there, and the checks that follow count on it.
        unsure.discard(ident)
        counts["retried"] += 1
    acks.clear()
    keys.clear()


def drain(c):
    """Finishes every job, which shows exactly which ones the server still has."""
    found = set()
    while True:
        _, out = c.call("/queues/q/lease", {"max": 64, "lease_ms": 60000})
        if not out["jobs"]:
            break
        took(out["jobs"])
        for j in out["jobs"]:
            found.add(j["id"])
            status, _ = c.call(f"/jobs/{j['id']}/ack", {"attempt": j["attempt"]})
            if status != 204:
                problem(f"ack in a drain answered {status}")
            done.add(j["id"])
    missing = payloads.keys() - done - unsure
    if missing:
        problem(f"confirmed jobs are gone: {sorted(missing)[:10]}")
    done.update(unsure)
    counts["drains"] += 1


began = time.time()
for i in range(rounds):
    server = start()
    c = Client()
    check_counts(c)
    retry(c)
    check_counts(c)
    if i % 50 == 49:
        drain(c)
    if last is not None:
        for more, right in ((0, 204), (1, 409)):
            status, _ = c.call(f"/jobs/{last[0]}/ack", {"attempt": last[1] + more})
            counts["stale"] += 1
            if status != right:
                problem(f"a second ack of job {last[0]}, {more} attempts later, answered {status}")
    stop = threading.Event()
    threads = [threading.Thread(target=load, args=(stop, random.Random(rng.random()))) for _ in range(8)]
    for t in threads:
        t.start()
    time.sleep(rng.uniform(0.01, longest))
    server.send_signal(signal.SIGKILL)
    counts["kills"] += 1
    server.wait()
    stop.set()
    for t in threads:
        t.join()
    server.stderr.close()
    client_log.flush()
    if problems:
        break

if not problems:
    server = start()
    c = Client()
    check_counts(c)
    drain(c)
    server.send_signal(signal.SIGTERM)
    if server.wait() != 0:
        problem("the server did not shut down cleanly")
    out = subprocess.run([binary, "inspect", "--dir", data], capture_output=True, text=True)
    if out.returncode != 0:
        problem("inspect found damage: " + out.stdout)
    files = sorted(os.listdir(data))
    print(f"shard {seed}: ok in {time.time() - began:.0f} s, {counts}, "
          f"unanswered: {unsure_new} enqueues, {len(unsure)} acks; files left: {files}", flush=True)
sys.exit(1 if problems else 0)
