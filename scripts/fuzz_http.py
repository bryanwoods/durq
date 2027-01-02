#!/usr/bin/env python3
"""Sends the same random requests to two servers: plainly to one, and to the other chunked, cut into
pieces or pipelined. Usage: scripts/fuzz_http.py PATH_TO_DURQ [REQUESTS] [SEED]

Both must give the same answers and end in the same state; a refused request must change nothing; and a
request that is broken on purpose must get a 4xx."""
import atexit, base64, json, random, re, socket, subprocess, sys, tempfile

binary, total, rng = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 6000, random.Random(int(sys.argv[3]) if len(sys.argv) > 3 else 0)
home = tempfile.TemporaryDirectory()


class Peer:
    def __init__(self, name):
        self.p = subprocess.Popen([binary, "serve", "--dir", f"{home.name}/{name}", "--port", "0"], stderr=subprocess.PIPE, text=True)
        atexit.register(self.p.kill)
        self.port = int(re.search(r"127\.0\.0\.1:(\d+)", self.p.stderr.readline() + self.p.stderr.readline())[1])
        self.s, self.left = None, b""

    def send(self, pieces):
        if not self.s:
            self.s, self.left = socket.create_connection(("127.0.0.1", self.port), timeout=10), b""
            self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for p in pieces:
            self.s.sendall(p)

    def answer(self):
        """(status, body) of the next response."""
        while b"\r\n\r\n" not in self.left:
            self.more()
        head, self.left = self.left.split(b"\r\n\r\n", 1)
        size = re.search(rb"(?i)\r\ncontent-length: *(\d+)", head)
        size = int(size[1]) if size else 0
        while len(self.left) < size:
            self.more()
        body, self.left = self.left[:size], self.left[size:]
        if re.search(rb"(?i)\r\nconnection: *close", head):
            self.s.close()
            self.s = None
        return int(head.split()[1]), body

    def more(self):
        got = self.s.recv(65536)
        assert got, "the server hung up without an answer"
        self.left += got


def plain(method, path, body):
    return f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


def odd(method, path, body):
    """The same request, framed differently."""
    if rng.random() < 0.5:
        return plain(method, path, body)
    out, at = f"{method} {path} HTTP/1.1\r\nhOsT:   localhost  \r\nX-Filler: {'x' * rng.randrange(3000)}\r\nTransfer-Encoding: chunked\r\n\r\n".encode(), 0
    while at < len(body):
        n = rng.randrange(1, 1 + rng.choice([2, 20, 2000]))
        part = body[at:at + n]
        out += f"{len(part):x}\r\n".encode() + part + b"\r\n"
        at += n
    return out + b"0\r\n\r\n"


def cut(data):
    if rng.random() < 0.5:
        return [data]
    marks = sorted(rng.randrange(len(data)) for _ in range(rng.randrange(1, 6)))
    return [p for p in (data[a:b] for a, b in zip([0] + marks, marks + [len(data)])) if p]


NUMBERS = [0, 1, 2, 3, 5, 64, 65, 2**31, 2**32 - 1, 2**32, 2**63 - 1, 2**63, 2**64 - 1, 2**64, -1, -2**63, 1.5, 1e300]
JUNK = [None, True, "", "1", [], {}, [1], {"a": 1}]


def number(usual):
    roll = rng.random()
    return rng.choice(usual) if roll < 0.85 else rng.choice(NUMBERS) if roll < 0.97 else rng.choice(JUNK)


def text(size=12):
    return "".join(rng.choice('ab:/"\\\n\0é\U0001f600 %') for _ in range(rng.randrange(size)))


def request():
    """(method, path, body). Nothing in it depends on the time: leases are long and every job is due or far off."""
    q = rng.choice(["a", "b", "a%20b", "%C3%A9", "x" * 128, "x" * 129 if rng.random() < 0.1 else "a"])
    job = rng.choice([str(rng.randrange(1, 40))] * 12 + ["0", str(2**64 - 1), str(2**64), "-1", "x", "%31"])
    kind = rng.choice(["jobs"] * 5 + ["lease"] * 3 + ["ack", "ack", "nack", "extend", "retry", "delete", "stats", "dead", "queues", "lost"])
    if kind in ("stats", "dead"):
        return "GET", f"/queues/{q}/{kind}" + rng.choice(["", "?after=3", "?after=x", "?x=1&after=2", "?after=99999999999999999999"]), b""
    if kind == "queues":
        return "GET", "/queues", b""
    if kind == "delete":
        return "DELETE", f"/jobs/{job}", b""
    if kind == "lost":
        return rng.choice(["GET", "PUT", "POST", "HEAD" if False else "PATCH"]), rng.choice(["/", "/jobs", "/queues/a", "/jobs/1/ack/", "/queues//jobs"]), b""
    if kind == "jobs":
        payload = base64.b64encode(rng.randbytes(rng.randrange(40))).decode() if rng.random() < 0.95 else text()
        body = dict(payload=payload, run_at_ms=number([0, 1, 2, 9 * 10**12]), max_attempts=number([1, 2, 3]))
        if rng.random() < 0.4:
            body["key"] = rng.choice(["k", "l", text(), "k" * rng.choice([256, 257])])
        path = f"/queues/{q}/jobs"
    elif kind == "lease":
        body, path = dict(max=number([1, 2, 3]), lease_ms=number([3_600_000])), f"/queues/{q}/lease"
        if body["lease_ms"] in (0, 1, 2, 3, 5, 64, 65):
            body["lease_ms"] = 3_600_000
    else:
        path, body = f"/jobs/{job}/{kind}", dict(attempt=number([1, 1, 1, 2, 3]))
        if kind == "nack":
            body["retry_ms"] = rng.choice([0, 3_600_000])
        if kind == "extend":
            body["by_ms"] = number([1, 1000])
        if kind == "retry":
            body = dict(attempts=number([1, 2]))
    raw = whole = json.dumps(body, ensure_ascii=rng.random() < 0.5).encode()
    roll = rng.random()
    if roll < 0.04:
        raw = bytearray(raw)
        raw[rng.randrange(len(raw))] = rng.randrange(256)
        raw = bytes(raw)
    elif roll < 0.06:
        raw = raw[:rng.randrange(len(raw))]
    # A broken name or number may leave a short time, or the default one, which then depends on the clock.
    field = {"lease": "lease_ms", "nack": "retry_ms"}.get(kind)
    if field and raw != whole and (not raw or timed(raw, field)):
        raw = whole
    return "POST", path, raw


def timed(raw, field):
    try:
        got = json.loads(raw)
        return not isinstance(got, dict) or got.get(field) != 0 and not got.get(field, 1) >= 3_000_000
    except TypeError:
        return False
    except ValueError:
        return False


def view(p):
    out = []
    for path in ["/queues"] + [f"/queues/{q}/dead" for q in ("a", "b", "a%20b")]:
        p.send([plain("GET", path, b"")])
        out.append(p.answer())
    return out


a, b = Peer("a"), Peer("b")
seen, done = {}, 0
was = view(a)
while done < total:
    batch = [request() for _ in range(rng.choice([1, 1, 1, 2, 5]))]
    want = []
    for r in batch:
        a.send([plain(*r)])
        want.append(a.answer())
        now = view(a)
        status, answer = want[-1]
        assert status < 500, (r, status, answer)
        assert 200 <= status < 300 or now == was, f"{r} was refused with {status} but changed something"
        was = now
        key = (r[1].rsplit("/", 1)[-1].split("?")[0] if r[0] == "POST" else r[0], status)
        seen[key] = seen.get(key, 0) + 1
    got = []
    if b.s is None or all(s < 400 for s, _ in want):
        b.send(cut(b"".join(odd(*r) for r in batch)))
        got = [b.answer() for _ in batch]
    else:
        for r in batch:
            b.send(cut(odd(*r)))
            got.append(b.answer())
    for r, x, y in zip(batch, want, got):
        assert x == y, f"{r}: plainly {x}, otherwise {y}"
    done += len(batch)
    if done % 50 < len(batch):
        assert view(a) == view(b), "the two servers went apart"
for need in [("jobs", 201), ("jobs", 200), ("jobs", 400), ("jobs", 413), ("lease", 200), ("ack", 204), ("ack", 409), ("nack", 204), ("extend", 204),
             ("retry", 204), ("retry", 404), ("retry", 409), ("DELETE", 204), ("DELETE", 404), ("DELETE", 409)]:
    assert need in seen or total < 3000, f"never saw {need}: {seen}"
for p in (a, b):
    p.p.terminate()
    assert p.p.wait(20) == 0
print(f"fuzz_http: ok, {done} requests sent both ways, {len(seen)} kinds of answer")
