#!/usr/bin/env python3
"""Checks that linear.py notices broken servers. Builds durq with each of these bugs, in a copy, and
requires a violation. Usage: scripts/linear_broken.py [--runs N]"""
import pathlib, shutil, subprocess, sys, tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
QUEUE, MACHINE, STATE = "src/queue.blood", "src/core/machine.blood", "src/core/state.blood"
WAIT = "    q.wait(p.lsn)?\n"
BUGS = {
    "a stale ack is accepted": (MACHINE, "if m.canary is .AcceptStaleAck && m.state", "if m.state"),
    "leases are not logged": (MACHINE, "if m.canary is .NoLeaseRecords && r", "if r"),
    "an enqueue is answered before the commit": (QUEUE, "q.submit_enqueue(queue, payload, opts)?\n" + WAIT, "q.submit_enqueue(queue, payload, opts)?\n"),
    "an ack is answered before the commit": (QUEUE, "q.submit_ack(t)?\n" + WAIT, "q.submit_ack(t)?\n"),
    "a repeated enqueue is answered before the first is durable":
        (QUEUE, "q.submit_enqueue(queue, payload, opts)?\n" + WAIT, "q.submit_enqueue(queue, payload, opts)?\n    if p.value.is_new { q.wait(p.lsn)? }\n"),
    "only the leader waits": (QUEUE, "if s.durable >= lsn { Role.Done }", "if s.durable >= lsn || s.leading { Role.Done }"),
    "extend does nothing": (MACHINE, "    m.state.set_deadline(t.id, at)\n}", "    let _ = at\n}"),
    "a crash on the last attempt gives another": (STATE, "if spent { Phase.Dead } else", "if spent && false { Phase.Dead } else"),
}
runs = sys.argv[sys.argv.index("--runs") + 1] if "--runs" in sys.argv else "24"
missed = []
for name, (path, old, new) in BUGS.items():
    with tempfile.TemporaryDirectory() as tmp:
        for f in ("package.blood", "package.lock"):
            shutil.copy(ROOT / f, tmp)
        shutil.copytree(ROOT / "src", tmp + "/src")
        text = pathlib.Path(tmp, path).read_text()
        assert text.count(old) == 1, f"{name}: the code it changes has moved"
        pathlib.Path(tmp, path).write_text(text.replace(old, new))
        subprocess.run(["blood", "build", "durq.main", "--release", "-o", "durq"], cwd=tmp, check=True, capture_output=True)
        r = subprocess.run([sys.executable, ROOT / "scripts/linear.py", tmp + "/durq", "--runs", runs, "--rounds", "6", "--expect-violation"],
                           capture_output=True, text=True)
    print("caught" if r.returncode == 0 else "MISSED", "", name + ":", r.stdout.strip().split("\n")[-1], flush=True)
    if r.returncode:
        missed.append(name)
sys.exit(1 if missed else 0)
