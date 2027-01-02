#!/usr/bin/env python3
"""Records what concurrent HTTP clients saw while the server was killed under them, and checks that
one queue, doing one thing at a time, could have given those answers.

Usage: scripts/linear.py PATH_TO_DURQ [--runs N] [--rounds N] [--clients N] [--seed N] [--jobs N]
                         [--expect-violation] [--self-test] [--keep DIR]

The rules checked, which are the ones the README states:
  - Each request takes effect at one moment between its being sent and its being answered, or, if it
    was never answered, at one moment before the kill or not at all.
  - A kill may undo what was in memory only. What survives is a prefix of the order of effects, and it
    includes everything up to the last answer, and everything a read or a refusal showed.
  - SIGTERM undoes nothing.
  - A restart ends every lease. Otherwise a lease ends at its deadline and not before.
The server's clock readings are only known to lie within each request, so every time is an interval."""
import argparse, base64, collections, concurrent.futures, http.client, json, os, random, re, signal
import subprocess, sys, tempfile, threading, time

MS = 1_000_000
PAGE = 64              # the most dead jobs one answer lists, lowest id first
SLOP = 3 * MS          # the two processes' clocks, and the API's rounding to milliseconds
FAR = 10**30
# A finished job is remembered for longer than any of these runs take.
READY, LEASED, DEAD, DONE = "ready", "leased", "dead", "done"
Job = collections.namedtuple("Job", "id q key tag phase attempt max run0 run1 end0 end1")
# jobs in id order, the next id, and how many were acked in each queue
State = collections.namedtuple("State", "jobs next done")
# One request. `a` and `b` bound the moment of its effect; `status` is None if it was never answered.
Op = collections.namedtuple("Op", "n client kind args a b status answer")
EMPTY = State((), 1, (0, 0))
WRITES = {"enqueue", "lease", "ack", "nack", "extend", "retry", "delete"}


def find(s, ident):
    for i, j in enumerate(s.jobs):
        if j.id == ident:
            return i
    return None


def put(s, i, j):
    return s._replace(jobs=s.jobs[:i] + ((j,) if j else ()) + s.jobs[i + 1:])


def over(j, a, b, delay=None):
    """A lease that ended between a and b: a retry, or dead if that was the last attempt."""
    if j.attempt >= j.max:
        return j._replace(phase=DEAD, end0=0, end1=0)
    if delay is None:
        base = min(1000 * MS << min(j.attempt - 1, 30), 600_000 * MS)
        lo, hi = base, base + base // 5
    else:
        lo = hi = delay
    return j._replace(phase=READY, run0=a + lo, run1=b + hi, end0=0, end1=0)


def sweeps(s, a, b, must, matters=lambda j: True):
    """Every way leases may have run out by a moment in a..b. With `must`, those surely past are over.
    Where it is uncertain and does not matter to the request, it is left open: the job still counts as
    leased, and the first request that can tell the difference decides."""
    out = [s]
    for j in s.jobs:
        if j.phase == LEASED and j.end0 <= b and (must and j.end1 <= a or matters(j)):
            i = find(s, j.id)
            # Whoever looked first noticed, and the server itself looks every second. Saying so loosely
            # keeps histories that differ only in who noticed from being counted apart.
            ended = [put(x, i, over(j, j.end0, j.end1 + 2000 * MS)) for x in out]
            out = ended if must and j.end1 <= a else out + ended
    return out


def before(x, y):
    """x is surely ahead of y in the line."""
    return x.run1 < y.run0 or (x.run1 == y.run0 and x.id < y.id)


def leases(s, op, want):
    """Every way to hand out jobs that fits the answer, as lists of the states passed through."""
    q, most, length = op.args
    out = []

    def go(s, path, got):
        line = [j for j in s.jobs if j.q == q and j.phase == READY]
        full = len(got) == most
        if want is None or len(got) == len(want):
            if full or not any(j.run1 <= op.a for j in line):
                out.append(path)
        if full:
            return
        for j in line:
            if want is not None and (len(got) == len(want) or want[len(got)] != (j.id, j.attempt + 1, j.tag)):
                continue
            if j.run0 <= op.b and not any(before(k, j) for k in line):
                n = put(s, find(s, j.id), j._replace(phase=LEASED, attempt=j.attempt + 1, end0=op.a + length, end1=op.b + length))
                go(n, path + [n], got + [j.id])
    go(s, [], [])
    return out


def counts(s, q):
    phases = [j.phase for j in s.jobs if j.q == q]
    return (phases.count(READY), phases.count(LEASED), phases.count(DEAD), s.done[q])


def step(s, op):
    """Every way `op` can take effect in s with the answer it got: lists of the states it goes through,
    one for each record it may have logged. The last one is the state it leaves."""
    kind, args, known = op.kind, op.args, op.status is not None
    if kind == "enqueue":
        q, key, tag, limit, run_at = args
        old = next((j for j in s.jobs if key and j.q == q and j.key == key), None)
        if old:
            return [[s]] if not known or (op.status, op.answer) == (200, old.id) else []
        if known and (op.status, op.answer) != (201, s.next):
            return []
        run0, run1 = (run_at, run_at) if run_at is not None else (op.a, op.b)
        return [[State(s.jobs + (Job(s.next, q, key, tag, READY, 0, limit, run0, run1, 0, 0),), s.next + 1, s.done)]]
    if kind == "stats":
        return [[x] for x in sweeps(s, op.a, op.b, False, lambda j: j.q == args) if counts(x, args) == op.answer]
    if kind == "dead":
        return [[x] for x in sweeps(s, op.a, op.b, False, lambda j: j.q == args and j.attempt >= j.max)
                if tuple((j.id, j.attempt, j.tag) for j in x.jobs if j.q == args and j.phase == DEAD)[:PAGE] == op.answer]
    out = []
    if kind == "lease":
        # A job whose lease has just run out waits at least a second, so it is rarely in question.
        matters = lambda j: j.q == args[0] and j.attempt < j.max and j.end0 + 1000 * MS <= op.b
    else:
        matters = lambda j: j.id == args[0]
    for x in sweeps(s, op.a, op.b, True, matters):
        if kind == "lease":
            out += [[x] + path for path in leases(x, op, op.answer if known else None)]
            continue
        i = find(x, args[0])
        j = x.jobs[i] if i is not None else None
        if kind in ("ack", "nack", "extend"):
            if not j or j.phase != LEASED or j.attempt != args[1]:
                # Asked again: it was finished by this attempt, or given back and nobody has had it since.
                again = j and j.attempt == args[1] and (kind == "ack" and j.phase == DONE or kind == "nack" and j.phase in (READY, DEAD) and j.attempt)
                status, n = 204 if again else 409, x
            elif kind == "ack":
                status, n = 204, put(x, i, j._replace(phase=DONE, end0=0, end1=0, run0=0, run1=0, tag=""))._replace(done=tuple(d + (k == j.q) for k, d in enumerate(x.done)))
            elif kind == "nack":
                status, n = 204, put(x, i, over(j, op.a, op.b, args[2]))
            else:
                status, n = 204, put(x, i, j._replace(end0=j.end0 + args[2], end1=j.end1 + args[2]))
        elif kind == "retry":
            seen = args[2]
            if not j or j.phase == DONE and not (seen and j.attempt > seen):
                status, n = 404, x
            elif seen and (j.attempt > seen or j.attempt == seen and j.phase == READY):
                status, n = 204, x
            elif j.phase != DEAD or seen and j.attempt < seen:
                status, n = 409, x
            else:
                status, n = 204, put(x, i, j._replace(phase=READY, max=j.attempt + args[1], run0=op.a, run1=op.b))
        else:
            status = 404 if not j or j.phase == DONE else 409 if j.phase == LEASED else 204
            n = put(x, i, None) if status == 204 else x
        if not known or status == op.status:
            out.append([x, n])
    return out


def restart(s):
    return s._replace(jobs=tuple(
        j if j.phase != LEASED else j._replace(phase=DEAD if j.attempt >= j.max else READY, end0=0, end1=0) for j in s.jobs))


# What the history so far allows is a set of pairs. First, the states a kill could leave, oldest first:
# the last is the state now, and each carries the number of the unanswered request that made it, or 0.
# Second, the requests that have taken effect but are not answered yet.
def promises(op):
    """Whether the answer shows the state. That the queue has failed does not."""
    return op.status is not None and op.status != 503


def perform(config, op):
    trail, had = config
    for path in step(trail[-1][0], op):
        # Never answered and without effect, it may as well not have happened.
        if op.status is None and all(s == trail[-1][0] for s in path):
            continue
        new = list(trail)
        for s in path:
            if s != new[-1][0]:
                new.append((s, 0))
        if promises(op):
            new.append((new[-1][0], op.n))
        yield tuple(new), had | {op.n}


def settle(config, open_ops):
    """Lets every open request happen now if it changes nothing and its answer fits. Nothing is ruled out
    by that, because a request without effect is in nobody's way."""
    trail, had = config
    now = trail[-1][0]
    for op in open_ops.values():
        if op.n not in had and op.status is not None and any(all(x == now for x in path) for path in step(now, op)):
            had = had | {op.n}
            if promises(op):
                trail = trail + ((now, op.n),)
    return trail, had


def answered(config, op):
    """`op` has been answered, so everything up to it is on disk."""
    trail, had = config
    for i, (s, n) in enumerate(trail):
        if n == op.n:
            trail = ((s, 0),) + trail[i + 1:]
            break
    tidy = [trail[0]]
    for s, n in trail[1:]:
        if n or s != tidy[-1][0]:
            tidy.append((s, n))
    return tuple(tidy), had - {op.n}


class TooHard(Exception):
    pass


def check(events, most=30_000):
    """`events` is a list of ("call", op), ("return", op), ("kill",) and ("stop",). Answers None if the
    history is allowed, or the index of the first event that cannot be explained."""
    configs, open_ops = {(((EMPTY, 0),), frozenset())}, {}
    for at, e in enumerate(events):
        if e[0] == "call":
            if e[1].status is not None or e[1].kind in WRITES:
                open_ops[e[1].n] = e[1]
            continue
        if e[0] == "return":
            op, good = e[1], set()
            seen = {settle(c, open_ops) for c in configs}
            todo = list(seen)
            while todo:
                c = todo.pop()
                if op.n in c[1]:
                    good.add(answered(c, op))
                    continue
                for other in open_ops.values():
                    if other.n not in c[1]:
                        for n in perform(c, other):
                            n = settle(n, open_ops)
                            if n not in seen:
                                seen.add(n)
                                todo.append(n)
                if len(seen) > most:
                    raise TooHard(f"event {at}")
            configs = good
            del open_ops[op.n]
        else:
            # Everything still open was cut off. Any of it may have happened, in any order.
            left = set()
            seen = {(c[0][-1][0], c[1]) for c in configs}
            if e[0] == "kill":
                left = {s for c in configs for s, _ in c[0]}
            todo = list(seen)
            while todo:
                s, had = todo.pop()
                left.add(s)
                for op in open_ops.values():
                    if op.n not in had:
                        for path in step(s, op):
                            if op.status is None and all(x == s for x in path):
                                continue
                            left.update(path if e[0] == "kill" else ())
                            n = (path[-1], had | {op.n})
                            if n not in seen:
                                seen.add(n)
                                todo.append(n)
                if len(seen) > most:
                    raise TooHard(f"event {at}")
            # The housekeeping thread may have swept just before.
            now = e[1]
            configs = {(((restart(x), 0),), frozenset()) for s in left for x in sweeps(s, now, now, False)}
            open_ops = {}
        if not configs:
            return at
    return None


# ---- Recording ----

class DidNotStart(Exception):
    pass


class Recorder:
    def __init__(self, binary, home, seed, clients):
        self.binary, self.data, self.clients = binary, os.path.join(home, "q"), clients
        self.rng, self.lock = random.Random(seed), threading.Lock()
        self.events, self.count, self.tokens, self.latest = [], 0, [], None
        # Monotonic, but reading as wall time, which is what run_at needs.
        self.offset = time.time_ns() - time.monotonic_ns()

    def now(self):
        return time.monotonic_ns() + self.offset

    def start(self):
        self.server = subprocess.Popen(
            [self.binary, "serve", "--dir", self.data, "--port", "0", "--workers", "8", "--segment-bytes", "1500", "--compact-min-bytes", "3000"],
            stderr=subprocess.PIPE, text=True)
        first, second = self.server.stderr.readline(), self.server.stderr.readline()
        m = re.search(r"127\.0\.0\.1:(\d+)", second)
        if not m:
            raise DidNotStart(f"the server did not start: {first}{second}{self.server.stderr.read()}".strip())
        self.port = int(m[1])

    def request(self, conn, client, kind, args):
        """One request, recorded. Answers False when the server has gone."""
        post, path, body = True, None, None
        if kind == "enqueue":
            q, key, tag, limit, run_at = args
            path, body = f"/queues/q{q}/jobs", dict(payload=base64.b64encode(tag.encode()).decode(), max_attempts=limit)
            if key:
                body["key"] = key
            if run_at is not None:
                body["run_at_ms"] = run_at // MS
        elif kind == "lease":
            path, body = f"/queues/q{args[0]}/lease", dict(max=args[1], lease_ms=args[2] // MS)
        elif kind in ("stats", "dead"):
            post, path = False, f"/queues/q{args}/{kind}"
        elif kind == "delete":
            post, path = "DELETE", f"/jobs/{args[0]}"
        else:
            path = f"/jobs/{args[0]}/{kind}"
            body = dict(attempts=args[1]) if kind == "retry" else dict(attempt=args[1])
            if kind == "retry" and args[2]:
                body["attempt"] = args[2]
            if kind == "nack" and args[2] is not None:
                body["retry_ms"] = args[2] // MS
            if kind == "extend":
                body["by_ms"] = args[2] // MS
        with self.lock:
            self.count += 1
            n, a = self.count, self.now()
            self.events.append(["call", n])
            if kind in ("ack", "nack", "retry") or kind == "enqueue" and args[1]:
                self.latest = kind, args
        status = answer = None
        try:
            conn.request({True: "POST", False: "GET"}.get(post, post), path, json.dumps(body) if body is not None else None)
            r = conn.getresponse()
            raw = r.read()
            out = json.loads(raw) if raw else None
            status = r.status
            if kind == "enqueue":
                answer = out.get("id")
            elif status != 200 and kind in ("lease", "dead", "stats"):
                answer = ((0, status, "refused"),)
            elif kind in ("lease", "dead"):
                answer = tuple((j["id"], j["attempt"], base64.b64decode(j["payload"]).decode()) for j in out["jobs"])
            elif kind == "stats":
                answer = (out["ready"], out["leased"], out["dead"], out["done"])
        except (OSError, http.client.HTTPException, ValueError):
            status = answer = None
        with self.lock:
            b = self.now()
            op = Op(n, client, kind, args, a - SLOP, b + SLOP, status, answer)
            self.events.append(["op", op])
            if kind == "lease" and answer:
                self.tokens += [t[:2] for t in answer]
        return status is not None

    def choose(self, r, n):
        # Often what somebody else has just asked and may not have been answered yet.
        if self.latest and r.random() < 0.1:
            return self.latest
        roll, q = r.random(), r.randrange(2)
        if roll < 0.28:
            run_at = r.choice([None, None, 0, 5 * MS, self.now() // MS * MS + r.randrange(60) * MS])
            # A key is taken for good once used, so there are new ones all the time, each for a few requests.
            key = r.choice(["", r.choice("ab") + str(self.count // 30)])
            return "enqueue", (q, key, f"{n}-{r.randrange(10**9)}", r.randrange(1, 4), run_at)
        if roll < 0.50:
            return "lease", (q, r.randrange(1, 4), r.choice([15, 60_000, 60_000, 60_000]) * MS)
        if roll < 0.80 and self.tokens:
            # Often a token that is current, sometimes an old one or one somebody else is using too.
            ident, attempt = r.choice(self.tokens[-6:])
            return r.choice([("ack", (ident, attempt)), ("ack", (ident, attempt)), ("nack", (ident, attempt, r.choice([None, 0, 10 * MS]))),
                             ("extend", (ident, attempt, r.choice([5, 1000]) * MS))])
        ident, attempt = r.choice(self.tokens[-12:]) if self.tokens else (1, 1)
        return r.choice([("stats", q), ("dead", q), ("retry", (ident, r.randrange(1, 3), r.choice([None, attempt, attempt]))), ("delete", (ident,))])

    def outlive(self, conn, k, r):
        """Extends a short lease and uses it after it would have run out."""
        with self.lock:
            at = len(self.events)
        if not self.request(conn, k, "lease", (r.randrange(2), 1, 20 * MS)):
            return False
        with self.lock:
            mine = [e[1] for e in self.events[at:] if e[0] == "op" and e[1].client == k and e[1].answer]
        if not mine:
            return True
        token = mine[0].answer[0][:2]
        if not self.request(conn, k, "extend", token + (2000 * MS,)):
            return False
        time.sleep(0.03)
        return self.request(conn, k, "ack", token)

    def client(self, k, r):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        n = 0
        while self.request(conn, k, *self.choose(r, f"{k}.{n}")):
            n += 1
            if r.random() < 0.1 and not self.outlive(conn, k, r):
                break
            if r.random() < 0.3:
                time.sleep(r.random() * 0.004)
        conn.close()

    def run(self, rounds):
        for n in range(rounds + 1):
            self.start()
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
            for q in (0, 1):
                self.request(conn, 99, "stats", q), self.request(conn, 99, "dead", q)
            if n == rounds:
                # What is left, one by one.
                for q in (0, 1):
                    self.request(conn, 99, "lease", (q, 64, 60_000 * MS)), self.request(conn, 99, "stats", q)
            conn.close()
            threads = [threading.Thread(target=self.client, args=(k, random.Random(self.rng.random()))) for k in range(self.clients if n < rounds else 0)]
            [t.start() for t in threads]
            time.sleep(self.rng.uniform(0.02, 0.4) if threads else 0)
            stop = self.rng.random() < 0.2
            self.server.send_signal(signal.SIGTERM if stop else signal.SIGKILL)
            self.server.wait()
            [t.join() for t in threads]
            self.server.stderr.close()
            self.events.append(["stop" if stop else "kill", self.now()])
        ops = {e[1].n: e[1] for e in self.events if e[0] == "op"}
        out = []
        for e in self.events:
            if e[0] == "call":
                out.append(("call", ops[e[1]]))
            elif e[0] == "op":
                if e[1].status is not None:
                    out.append(("return", e[1]))
            else:
                out.append(tuple(e))
        return out


def altered(events, r):
    """The same history with one answer changed to something that cannot be right."""
    picks = [e[1] for e in events if e[0] == "return" and (e[1].kind == "stats" or e[1].kind == "enqueue" or e[1].kind == "lease" and e[1].answer
                                                          or e[1].kind == "ack" and e[1].status == 204)]
    op = r.choice(picks)
    if op.kind == "stats":
        new = op._replace(answer=op.answer[:3] + (op.answer[3] + 50,))
    elif op.kind == "enqueue":
        new = op._replace(answer=op.answer + 40)
    elif op.kind == "lease":
        # By more than the leases a kill may have left unanswered.
        new = op._replace(answer=((op.answer[0][0], op.answer[0][1] + 40, op.answer[0][2]),) + op.answer[1:])
    else:
        # An ack by another attempt that was accepted too.
        new, twice = op, op._replace(n=10**9, client=98, args=(op.args[0], op.args[1] + 40))
        at = events.index(("return", op))
        return events[:at + 1] + [("call", twice), ("return", twice)] + events[at + 1:]
    return [(e[0], new) if len(e) > 1 and e[1] == op else e for e in events]


def one(task):
    binary, seed, rounds, clients, self_test, keep = task
    with tempfile.TemporaryDirectory() as home:
        try:
            events = Recorder(binary, home, seed, clients).run(rounds)
        except DidNotStart as e:
            return seed, 0, 0, str(e), 0
    ops = sum(e[0] == "return" for e in events)
    cut = sum(e[0] == "call" and e[1].status is None for e in events)
    try:
        bad = check(events)
        missed = []
        if self_test and bad is None:
            r = random.Random(seed)
            missed = [n for n in range(5) if check(altered(events, r)) is None]
    except TooHard as e:
        return seed, ops, cut, "gave up at " + str(e), 0
    text = None
    if bad is not None:
        text = f"event {bad} of {len(events)} cannot be explained: {events[bad]}"
        if keep:
            os.makedirs(keep, exist_ok=True)
            with open(os.path.join(keep, f"linear-{seed}.txt"), "w") as f:
                f.writelines(f"{n} {e}\n" for n, e in enumerate(events))
    return seed, ops, cut, text, len(missed)


def main():
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("durq")
    for name, default in [("--runs", 24), ("--rounds", 12), ("--clients", 5), ("--seed", 0), ("--jobs", max(1, (os.cpu_count() or 2) // 2))]:
        ask.add_argument(name, type=int, default=default)
    ask.add_argument("--expect-violation", action="store_true")
    ask.add_argument("--self-test", action="store_true")
    ask.add_argument("--keep")
    a = ask.parse_args()
    tasks = [(os.path.abspath(a.durq), a.seed + n, a.rounds, a.clients, a.self_test, a.keep) for n in range(a.runs)]
    began, ops, cut, wrong, gave_up, missed = time.time(), 0, 0, 0, 0, 0
    with concurrent.futures.ProcessPoolExecutor(a.jobs) as pool:
        for seed, n, c, text, m in pool.map(one, tasks):
            ops, cut, missed = ops + n, cut + c, missed + m
            if text:
                gave_up += text.startswith("gave up")
                wrong += not text.startswith("gave up")
                print(f"seed {seed}: {text[:600]}", flush=True)
    print(f"linear: {a.runs} histories, {a.runs * a.rounds} restarts, {ops:,} answers, {cut} cut off: {wrong} not linearizable, {gave_up} undecided"
          + (f"; {missed} of {a.runs * 5} altered histories missed" if a.self_test else "") + f" ({time.time() - began:.0f} s)")
    if a.expect_violation:
        return 0 if wrong else 1
    # A few histories are too ambiguous to decide in the memory allowed. They count for nothing.
    return 1 if wrong or missed or gave_up * 10 > a.runs else 0


if __name__ == "__main__":
    sys.exit(main())
