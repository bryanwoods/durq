#!/usr/bin/env python3
"""Checks runs of the real code, in the simulator, against Storage.tla, Leases.tla and GroupCommit.tla.

Usage: spec/trace.py DURQ [--seeds START:N] [--steps N] [--canary NAME | --canaries]

`durq sim --events` prints every disk call, crash, answer and recovered state. This decodes the bytes
with its own reading of the format in DESIGN.md, and asks TLC whether each specification allows them.
`durq sim --threads` does the same for real threads sharing commits, which GroupCommit.tla describes."""
import argparse, bisect, concurrent.futures, json, os, pathlib, re, struct, subprocess, sys, tempfile
import check

CRC = []
for n in range(256):
    for _ in range(8):
        n = n >> 1 ^ (0x82F63B78 if n & 1 else 0)
    CRC.append(n)


def crc32c(data):
    c = 0xFFFFFFFF
    for b in data:
        c = CRC[(c ^ b) & 255] ^ c >> 8
    return c ^ 0xFFFFFFFF


RECORDS = {1: "enqueue", 2: "lease", 3: "ack", 4: "nack", 5: "dead", 6: "enqueue", 7: "revive", 8: "drop", 10: "ack"}


def frames(data, at=0):
    """Yields (offset, type, body) for each good frame, then (offset, None, rest) if anything is left."""
    while at < len(data):
        if len(data) - at >= 9:
            size, crc = struct.unpack_from("<II", data, at)
            body = data[at + 8:at + 8 + size]
            if 0 < size == len(body) and crc32c(body) == crc:
                yield at, body[0], body[1:]
                at += 8 + size
                continue
        yield at, None, data[at:]
        return


def items(data, at, first):
    """A piece of segment `first` that starts at file offset `at`, as items of Storage.tla."""
    out, lsn = [], None
    if at == 0 and data:
        if data[:16] != b"DURQ\1\0\0\0" + struct.pack("<Q", first):
            return [("X", 0)]
        lsn = first
        out.append(("H", lsn))
    start = 16 if at == 0 else 0
    for off, kind, body in frames(data, start):
        if kind == 9 and len(body) == 16 and struct.unpack_from("<Q", body)[0] == at + off:
            lsn = struct.unpack_from("<Q", body, 8)[0]
            out.append(("M", lsn))
        elif kind in RECORDS and lsn is not None:
            out.append(("R", lsn))
            lsn += 1
        else:
            out.append(("X", 0))
            break
    return out


def records(data):
    out = []
    for _, kind, body in frames(data):
        if kind in RECORDS:
            t = RECORDS[kind]
            out.append((t, struct.unpack_from("<Q", body)[0], 0 if t in ("enqueue", "revive") else struct.unpack_from("<I", body, 8)[0]))
    return out


def snapshot(data):
    """(lsn, jobs) of a snapshot, or None when it does not check out."""
    if len(data) < 4 or crc32c(data[:-4]) != struct.unpack_from("<I", data, len(data) - 4)[0]:
        return None
    lsn, jobs = None, {}
    for _, kind, b in frames(data[:-4]):
        if kind == 16:
            lsn = struct.unpack_from("<Q", b)[0]
        elif kind in (18, 19):
            ident, run_at, attempt, limit, phase, n = struct.unpack_from("<QqIIBI", b)
            at = 29 + n
            m = struct.unpack_from("<I", b, at)[0]
            key = b[at + 8 + m:].decode() if kind == 19 else ""
            jobs[ident] = dict(phase=("ready", "leased", "dead")[phase], attempt=attempt, max=limit, q=b[29:29 + n].decode(), key=key)
        elif kind == 20:
            ident, attempt, _, n = struct.unpack_from("<QIqI", b)
            jobs[ident] = dict(phase="done", attempt=attempt, max=0, q=b[24:24 + n].decode(), key=b[28 + n:].decode())
    return lsn, jobs


NOTE = "/q/durable"
BOOT = "/q/boot"


def noted(data):
    """What the note says: its last good frame counts."""
    lsn = 0
    for _, kind, body in frames(data):
        if kind != 32:
            break
        lsn = struct.unpack_from("<Q", body)[0]
    return lsn


def name(path):
    m = re.fullmatch(r"/q/(wal|snap)-(\d{20})\.(?:seg|snap)(\.tmp)?", path)
    return (m[1] + (".tmp" if m[3] else ""), int(m[2])) if m else ("dir", 0)


def content(path, data):
    if name(path)[0].startswith("wal"):
        return items(data, 0, name(path)[1])
    s = snapshot(data)
    return [("S", s[0])] if s else ([("X", 0)] if data else [])


def tla(x):
    if isinstance(x, bool):
        return "TRUE" if x else "FALSE"
    if isinstance(x, int):
        return str(x)
    if isinstance(x, str):
        return json.dumps(x)
    if isinstance(x, (list, tuple)):
        return "<<" + ", ".join(map(tla, x)) + ">>"
    if all(isinstance(k, str) for k in x) and x:
        return "[" + ", ".join(f"{k} |-> {tla(v)}" for k, v in x.items()) + "]"
    return "(" + " @@ ".join(f"{tla(k)} :> {tla(v)}" for k, v in x.items()) + ")" if x else "<<>>"


def storage_trace(events):
    out, size = [], {}
    for e in events:
        kind = e["e"]
        if e.get("p") == BOOT:
            continue  # Storage.tla allows for any outcome.
        if e.get("p") == NOTE:
            # Creating and syncing it changes nothing that a later event does not show.
            if kind == "append" and e["how"] == "ok":
                out.append(dict(e="note", lsn=noted(bytes.fromhex(e["hex"]))))
            continue
        if kind in ("create", "rename", "remove", "sync_dir", "sync", "append"):
            p, line = name(e["p"]), dict(e=kind, p=name(e["p"]), how=e["how"])
            if kind == "rename":
                line["to"] = name(e["to"])
                if e["how"] == "ok":
                    size[line["to"]] = size.pop(p, 0)
            if kind == "create" and e["how"] == "ok":
                size[p] = 0
            if kind == "append":
                data = bytes.fromhex(e["hex"])
                at = size.get(p, 0)
                line["items"] = items(data, at, p[1]) if p[0].startswith("wal") else content(e["p"], data)
                # The batch had at least these records, and one more if the write stopped inside one.
                line["want"] = [x for x in line["items"] if x[0] in "RX"] if at and p[0] == "wal" else []
                size[p] = at + len(data)
            out.append(line)
        elif kind == "power":
            log = {p: bytes.fromhex(h) for p, h in e["disk"]}
            note = noted(log.pop(NOTE, b""))
            log.pop(BOOT, None)
            size = {name(p): len(b) for p, b in log.items()}
            out.append(dict(e=kind, disk={name(p): content(p, b) for p, b in log.items()}, note=note))
        elif kind == "kill":
            out.append(dict(e=kind))
        elif kind == "told":
            out.append(dict(e=kind, lsn=e["lsn"]))
        elif kind == "opened":
            out.append(dict(e=kind, next=snapshot(bytes.fromhex(e["image"]))[0]))
    return out


def leases_trace(events):
    # Every instant that matters, on each clock.
    monos, walls, deadline = set(), set(), {}
    for e in events:
        if e["e"] != "op":
            continue
        monos.add(e["mono"]), walls.add(e["wall"])
        walls.update(w for _, w in e["waits"])
        if e["op"] == "enqueue":
            walls.add(e["run_at"])
        if e["op"] == "lease":
            monos.add(e["mono"] + e["for"])
            deadline.update({i: e["mono"] + e["for"] for i, _ in e["got"]})
        if e["op"] == "extend" and e["ok"]:
            deadline[e["id"]] += e["by"]
            monos.add(deadline[e["id"]])
    monos, walls = sorted(monos), sorted(walls)
    m, w = (lambda x: bisect.bisect_left(monos, x)), (lambda x: bisect.bisect_left(walls, x))
    queues, keys = {"alpha": 1, "beta": 2}, lambda key: int(key[1:]) if key else 0
    out, now, durable, pending, stopped, batch, jobs = [], None, 1, [], False, None, 1
    deadline = {}
    for e in events:
        if e["e"] == "op":
            here = (m(e["mono"]), w(e["wall"]))
            if now and here != now:
                out.append(dict(e="pass", mono=here[0] - now[0], wall=here[1] - now[1]))
            now = here
            line = dict(e="op", op=e["op"], ok=e["ok"], pend=e["next"] - durable, waits={i: w(r) - here[1] for i, r in e["waits"]}, kept=e["kept"])
            if e["op"] == "enqueue":
                line.update(q=queues[e["q"]], key=keys(e["key"]), max=e["max"], wait=w(e["run_at"]) - here[1], got=e["got"])
                jobs = max(jobs, e["got"])
            elif e["op"] == "lease":
                line.update(q=queues[e["q"]], max=e["max"], **{"for": m(e["mono"] + e["for"]) - here[0]},
                            got=[dict(id=i, attempt=a) for i, a in e["got"]])
                deadline.update({i: e["mono"] + e["for"] for i, _ in e["got"]})
            elif e["op"] != "sweep":
                line.update({f: e[f] for f in ("id", "attempt", "more", "seen") if f in e})
                jobs = max(jobs, e["id"])
                if e["op"] == "extend" and e["ok"]:
                    old = deadline[e["id"]]
                    deadline[e["id"]] = old + e["by"]
                    line["by"] = m(old + e["by"]) - m(old)
            out.append(line)
        elif e["e"] == "append" and name(e["p"])[0] == "wal" and e["how"] == "ok" and not stopped:
            batch = records(bytes.fromhex(e["hex"])) if e["hex"][:8] != b"DURQ".hex() else None
        elif e["e"] == "sync" and e["how"] == "ok" and batch and not stopped:
            out.append(dict(e="commit", recs=batch))
            durable += len(batch)
            batch = None
        elif e["e"] == "rename" and name(e["to"])[0] == "snap" and e["how"] == "ok" and not stopped:
            out.append(dict(e="snapshot"))
        elif e["e"] in ("power", "kill"):
            stopped, batch = True, None
        elif e["e"] == "opened":
            lsn, found = snapshot(bytes.fromhex(e["image"]))
            if stopped:
                out.append(dict(e="crash", keep=lsn - durable, jobs={i: dict(j, q=queues.get(j["q"], 0), key=keys(j["key"])) for i, j in found.items()}))
            durable, stopped = lsn, False
    return out, jobs


def rejected(module, traces, constants, invariants, where):
    """Runs TLC over `traces`. Answers the ones it cannot explain as (index, event reached)."""
    pathlib.Path(where, "TraceData.tla").write_text(
        "---- MODULE TraceData ----\nEXTENDS Integers, TLC\n" + "".join(f"T{n} == <<\n" + ",\n".join(map(tla, t)) + "\n>>\n" for n, t in enumerate(traces, 1))
        + "Traces == <<" + ", ".join(f"T{n}" for n in range(1, len(traces) + 1)) + ">>\n====\n")
    for f in check.HERE.glob("*.tla"):
        pathlib.Path(where, f.name).write_text(f.read_text())
    broke, _, out = check.tlc(module, constants, invariants, spec="TraceSpec", workers=1, where=where)
    far = {}
    for n, at in re.findall(r'<<"AT", (\d+), (\d+)>>', out):
        far[int(n)] = max(far.get(int(n), 1), int(at))
    if broke == "TLC ERROR" or broke and not far:
        sys.exit(out[-1500:])
    bad = [(n, far.get(n, 1)) for n, t in enumerate(traces, 1) if far.get(n, 1) != len(t) + 1]
    return bad, broke, out


STORAGE = dict(MaxRecords=10**6, MaxBatch=1, SegItems=10**6, MaxCrashes=10**6, MaxFaults=10**6, MaxCompactions=10**6, MaxRot=0, Bug='"none"')
LEASES = dict(Queues="{1, 2}", Keys="{0}", MaxAttempts=1, MaxRevives=0, LeaseTimes="{1}", Delays="{0}", Jumps="{}", MaxCrashes=0,
              MaxPend=0, MaxTries=10**6, Floor="<- FarPast", CanExtend="TRUE", Forgets="TRUE", Bug='"none"')


COMMIT = dict(Callers="{0, 1, 2, 3}", MaxFaults=1, MaxCrashes=0, MaxOutside=0, Relative="FALSE", Bug='"none"')


def commit_trace(events):
    """Calls, returns and the disk calls between them. Each call is one record, and record n is job n."""
    calls, out = {}, []
    for at, e in enumerate(events):
        if e["e"] == "return":
            calls[max(j for j in range(at) if events[j]["e"] == "call" and events[j]["c"] == e["c"])] = e["id"]
    for at, e in enumerate(events):
        if e["e"] == "call":
            out.append(dict(e="call", c=e["c"], id=calls[at]))
        elif e["e"] == "return":
            out.append(dict(e="return", c=e["c"], id=e["id"]))
        elif e["e"] in ("append", "sync") and e["p"] not in (NOTE, BOOT):
            got = [r[1] for r in records(bytes.fromhex(e["hex"]))]
            out.append(dict(e=e["e"], how=e["how"], last=max(got, default=0)))
    return out


def threads_part(durq, seeds, canary):
    traces = [commit_trace([json.loads(l) for l in subprocess.run([durq, "sim", "--seed", str(s), "--threads", "4", "--canary", canary], capture_output=True,
                                                                text=True, check=True).stdout.splitlines()]) for s in seeds]
    with tempfile.TemporaryDirectory() as tmp:
        bad, broke, out = rejected("TraceCommit", traces, COMMIT, "AckedIsDurable OneLeader SomebodyLeads TypeOK", tmp)
    wrong = [f"TraceCommit, seeds {seeds.start}-{seeds.stop - 1}: {broke} does not hold"] if broke else [
        f"TraceCommit, seed {seeds[n - 1]}: event {at} of {len(traces[n - 1])} is not allowed: {traces[n - 1][at - 1]}" for n, at in bad]
    return sum(map(len, traces)), wrong


# Planted bugs that show in what the code does to a healthy disk. The others need damage or a full disk,
# which traces leave out; Storage.tla and Space.tla cover those.
CANARIES = ["ack-before-sync", "no-segment-dir-sync", "no-snapshot-dir-sync", "retry-failed-sync", "accept-stale-ack",
            "no-lease-records", "wall-clock-leases", "trust-page-cache", "trust-snapshot-name", "note-before-sync",
            "ack-any-attempt", "revive-again", "snapshot-forgets"]


# The ones that real threads can run into.
THREAD_CANARIES = ["ack-before-sync", "retry-failed-sync"]


def part(durq, seeds, steps, canary):
    """One TLC run per specification over a few seeds. Answers (events checked, complaints)."""
    runs = []
    for seed in seeds:
        out = subprocess.run([durq, "sim", "--seed", str(seed), "--steps", str(steps), "--events", "--canary", canary], capture_output=True, text=True)
        runs.append([json.loads(l) for l in out.stdout.splitlines()])
    total, wrong = 0, []
    disk = [storage_trace(r) for r in runs]
    work = [leases_trace(r) for r in runs]
    for module, traces, constants, invariants in [
        ("TraceStorage", disk, STORAGE, "NothingLost RefusesOnlyDamage"),
        ("TraceLeases", [t for t, _ in work], dict(LEASES, Jobs="{" + ", ".join(map(str, range(1, max(n for _, n in work) + 1))) + "}"), "RecordsFit TokensUnique Exclusive AttemptsBounded NothingLost NothingReturns Remembers RevivedOnce KeysUnique"),
    ]:
        with tempfile.TemporaryDirectory() as tmp:
            bad, broke, out = rejected(module, traces, constants, invariants, tmp)
        total += sum(map(len, traces))
        if broke:
            wrong.append(f"{module}, seeds {seeds.start}-{seeds.stop - 1}: {broke} does not hold")
        else:
            wrong += [f"{module}, seed {seeds[n - 1]}: event {at} of {len(traces[n - 1])} is not allowed: {str(traces[n - 1][at - 1])[:300]}" for n, at in bad]
    return total, wrong


def main():
    ask = argparse.ArgumentParser(description=__doc__)
    ask.add_argument("durq")
    ask.add_argument("--seeds", default="0:48")
    ask.add_argument("--steps", type=int, default=500)
    ask.add_argument("--canary", default="none")
    ask.add_argument("--canaries", action="store_true")
    a = ask.parse_args()
    start, count = map(int, a.seeds.split(":"))
    check.java(), check.jar()
    durq = os.path.abspath(a.durq)
    plans = CANARIES if a.canaries else [a.canary]
    parts = [(c, range(s, min(s + 6, start + count))) for c in plans for s in range(start, start + count, 6)]
    for c in THREAD_CANARIES if a.canaries else [a.canary]:
        parts += [("threads, " + c, range(s, min(s + 10, start + count))) for s in range(start, start + count, 10)]
    tally = {c: (0, []) for c, _ in parts}

    def work(p):
        kind, _, canary = p[0].partition(", ")
        return threads_part(durq, p[1], canary) if kind == "threads" else part(durq, p[1], a.steps, p[0])

    with concurrent.futures.ThreadPoolExecutor(max(1, (os.cpu_count() or 2) * 3 // 4)) as pool:
        for (c, _), (n, w) in zip(parts, pool.map(work, parts)):
            tally[c] = (tally[c][0] + n, tally[c][1] + w)
    # Some planted bugs need a rare failure to show, so look a little further before calling one missed.
    used = {c: count for c in tally}
    for c, (n, wrong) in tally.items():
        while a.canaries and not wrong and used[c] < 8 * count:
            more, w = work((c, range(start + used[c], start + used[c] + 6)))
            n, used[c] = n + more, used[c] + 6
            wrong += w
        for w in wrong[:1 if a.canaries else 20]:
            print("  " + w[:300])
        print(f"trace: {c}: {used[c]} seeds, {n:,} events, {len(wrong)} complaints", flush=True)
    return 0 if all(bool(w) == a.canaries for _, w in tally.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
