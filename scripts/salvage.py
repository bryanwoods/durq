#!/usr/bin/env python3
"""Damages a real queue and salvages it from the command line.

Usage: scripts/salvage.py PATH_TO_DURQ"""
import base64, hashlib, pathlib, subprocess, sys, tempfile
from upgrade import Server

binary = sys.argv[1]


def salvage(source, target):
    r = subprocess.run([binary, "salvage", "--from", str(source), "--to", str(target)], capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def digest(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


def expect(ok, what, seen=""):
    if not ok:
        raise SystemExit(f"FAILED: {what}\n{seen}")
    print("ok ", what)


with tempfile.TemporaryDirectory() as tmp:
    tmp = pathlib.Path(tmp)
    q = tmp / "q"
    s = Server(binary, q)
    for n in range(20):
        assert s.call("/queues/mail/jobs", dict(payload=base64.b64encode(f"marker{n:02}".encode()).decode()))[0] == 201
    code, out = salvage(q, tmp / "busy")
    expect(code == 1 and not (tmp / "busy").exists(), "refuses while a server has the queue open", out)
    s.kill()

    code, out = salvage(q, tmp / "whole")
    expect(code == 0 and "LOST" not in out and "IN DOUBT" not in out, "an undamaged queue loses nothing", out)
    code, out = salvage(tmp / "missing", tmp / "nothing")
    expect(code == 1 and not (tmp / "nothing").exists(), "refuses a directory that is not there", out)

    [segment] = [p for p in q.iterdir() if p.suffix == ".seg" and b"marker07" in p.read_bytes()]
    b = bytearray(segment.read_bytes())
    b[b.index(b"marker07")] ^= 255
    segment.write_bytes(b)
    r = subprocess.run([binary, "serve", "--dir", str(q), "--port", "0"], capture_output=True, text=True, timeout=60)
    expect(r.returncode != 0, "a server refuses the damaged queue", r.stderr)

    before = digest(q)
    code, out = salvage(q, tmp / "saved")
    expect(code == 3 and "LOST" in out and "IN DOUBT" in out, "salvage says what is lost and in doubt", out)
    expect(digest(q) == before, "and leaves the damaged queue as it was")
    code, out = salvage(q, tmp / "saved")
    expect(code == 1, "refuses a directory that is not empty", out)

    s = Server(binary, tmp / "saved")
    got = sorted(base64.b64decode(j["payload"]).decode() for j in s.call("/queues/mail/lease", dict(max=64, lease_ms=60000))[1]["jobs"])
    s.kill()
    expect(got == [f"marker{n:02}" for n in range(20) if n != 7], "the other 19 jobs are handed out by a server", got)
