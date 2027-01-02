#!/usr/bin/env python3
"""Checks that linear.py notices broken servers. Builds durq with each of these bugs, in a copy, and
requires a violation. Their fsyncs take 5 ms more, because some bugs only show while one is under way, and
a fast disk leaves them too little time. Usage: scripts/linear_broken.py [--runs N] [--only TEXT]"""
import pathlib, shutil, subprocess, sys, tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
QUEUE, MACHINE, STATE = "src/queue.blood", "src/core/machine.blood", "src/core/state.blood"
WAIT = "    q.wait(p.lsn)?\n"
ELSE = " catch { QueueFailed {} => fail QueueFailed {}, e => fail shown(q, e)? }\n"
BUGS = {
    "a stale ack is accepted": (MACHINE, "if m.canary is .AcceptStaleAck && m.state", "if m.state"),
    "leases are not logged": (MACHINE, "if m.canary is .NoLeaseRecords && r", "if r"),
    "an enqueue is answered before the commit": (QUEUE, "q.submit_enqueue(queue, payload, opts)" + ELSE + WAIT, "q.submit_enqueue(queue, payload, opts)" + ELSE),
    "an ack is answered before the commit": (QUEUE, "q.submit_ack(t)" + ELSE + WAIT, "q.submit_ack(t)" + ELSE),
    "a repeated enqueue is answered before the first is durable":
        (QUEUE, "q.submit_enqueue(queue, payload, opts)" + ELSE + WAIT, "q.submit_enqueue(queue, payload, opts)" + ELSE + "    if p.value.is_new { q.wait(p.lsn)? }\n"),
    "a read is answered before what it shows is durable": (QUEUE, "s.m.stats(queue)) }\n    if failed { fail QueueFailed {} }\n    settle(q)?\n", "s.m.stats(queue)) }\n    if failed { fail QueueFailed {} }\n"),
    "a refusal is answered before what it shows is durable": (QUEUE, "    if !(e is .TooLarge | .BadAttempts) { settle(q)? }\n", ""),
    "only the leader waits": (QUEUE, "if s.durable >= lsn { Role.Done }", "if s.durable >= lsn || s.leading { Role.Done }"),
    "a repeated ack is answered before the first is durable":
        (QUEUE, "    let p = q.submit_ack(t)" + ELSE + WAIT, "    let again = q.mem.with { s => s.m.state.finish_of(t.id) is .Some(_) }\n    let p = q.submit_ack(t)" + ELSE + "    if !again { q.wait(p.lsn)? }\n"),
    "any attempt may say that it finished a job": (MACHINE, "f.0 == t.attempt || m.canary is .AckAnyAttempt", "f.0 >= t.attempt"),
    "a compaction forgets the finished jobs": (QUEUE, "!(q.cfg.canary is .SnapshotForgets)", "false"),
    "a repeated retry gives more attempts again": (MACHINE, "if seen is .Some(a) && !(m.canary is .ReviveAgain)", "if seen is .Some(a) && a == 0"),
    "extend does nothing": (MACHINE, "    m.state.set_deadline(t.id, at)\n}", "    let _ = at\n}"),
    "a crash on the last attempt gives another": (STATE, "if spent { Phase.Dead } else", "if spent && false { Phase.Dead } else"),
}
DISK = "src/disk/real.blood"
SYNC = "fn sync(f: FileId) fails { IoError } { "
SLOW = SYNC + "let _ = std.sync.WaitFlag.new().wait_timeout(5000000); "
runs = sys.argv[sys.argv.index("--runs") + 1] if "--runs" in sys.argv else "24"
missed = []
only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else ""
for name, (path, old, new) in BUGS.items():
    if only not in name:
        continue
    with tempfile.TemporaryDirectory() as tmp:
        for f in ("package.blood", "package.lock"):
            shutil.copy(ROOT / f, tmp)
        shutil.copytree(ROOT / "src", tmp + "/src")
        text = pathlib.Path(tmp, path).read_text()
        assert text.count(old) == 1, f"{name}: the code it changes has moved"
        pathlib.Path(tmp, path).write_text(text.replace(old, new))
        disk = pathlib.Path(tmp, DISK).read_text()
        assert disk.count(SYNC) == 1, "the code that syncs has moved"
        pathlib.Path(tmp, DISK).write_text(disk.replace(SYNC, SLOW))
        subprocess.run(["blood", "build", "durq.main", "--release", "-o", "durq"], cwd=tmp, check=True, capture_output=True)
        # Each needs a kill at the right moment, so a miss gets new seeds before it counts.
        for seed in range(0, 4000, 1000):
            r = subprocess.run([sys.executable, ROOT / "scripts/linear.py", tmp + "/durq", "--runs", runs, "--rounds", "6", "--seed", str(seed),
                                "--expect-violation"], capture_output=True, text=True)
            if r.returncode == 0:
                break
    print("caught" if r.returncode == 0 else "MISSED", "", name + ":", r.stdout.strip().split("\n")[-1], flush=True)
    if r.returncode:
        missed.append(name)
sys.exit(1 if missed else 0)
