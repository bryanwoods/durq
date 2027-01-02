#!/usr/bin/env python3
"""Opens directories written by earlier versions and checks that nothing in them changed meaning.

Usage: scripts/upgrade.py PATH_TO_DURQ            check every directory in fixtures/
       scripts/upgrade.py --make OLD_DURQ NAME    write fixtures/NAME-* with a server of that version

Each fixture was left by a SIGKILL. `expected.json` is what the old version itself found in it."""
import atexit, base64, http.client, json, pathlib, re, shutil, signal, subprocess, sys, tempfile

FIXTURES = pathlib.Path(__file__).resolve().parent.parent / "fixtures"
QUEUES = ["mail", "a%3Ab%20%C3%A9"]


class Server:
    def __init__(self, binary, data, *flags):
        self.p = subprocess.Popen([binary, "serve", "--dir", str(data), "--port", "0", *flags], stderr=subprocess.PIPE, text=True)
        atexit.register(self.p.kill)
        # The first release says one line, later ones two.
        text, found = "", None
        while not found and (line := self.p.stderr.readline()):
            text += line
            found = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not found:
            raise SystemExit(f"{data} does not open: {text}{self.p.stderr.read()}")
        self.c = http.client.HTTPConnection("127.0.0.1", int(found[1]), timeout=20)

    def call(self, path, body=None, method=None):
        self.c.request(method or ("GET" if body is None else "POST"), path, None if body is None else json.dumps(body))
        r = self.c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw else None

    def kill(self):
        self.p.send_signal(signal.SIGKILL)
        self.p.wait()
        self.p.stderr.close()


def contents(binary, data):
    """Everything the API shows, down to which jobs are handed out, in what order, as which attempt."""
    s = Server(binary, data)
    out = {}
    for q in QUEUES:
        out[q] = dict(stats=s.call(f"/queues/{q}/stats")[1], dead=s.call(f"/queues/{q}/dead")[1]["jobs"],
                      ready=s.call(f"/queues/{q}/lease", dict(max=64, lease_ms=60000))[1]["jobs"])
    s.kill()
    return out


def make(binary, name, compacted):
    target = FIXTURES / f"{name}-{'compacted' if compacted else 'log'}"
    shutil.rmtree(target, ignore_errors=True)
    # Remembering all the finished jobs below would put off the compaction.
    flags = subprocess.run([binary, "serve", "--help"], capture_output=True, text=True).stdout
    few = ["--remember-jobs", "30"] if compacted and "--remember-jobs" in flags else []
    s = Server(binary, target / "q", "--segment-bytes", "900", "--compact-min-bytes", "1200" if compacted else "1000000", *few)
    keys = s.call("/queues/probe/jobs", dict(payload="", key="k"))[1] == s.call("/queues/probe/jobs", dict(payload="", key="k"))[1]
    for q in QUEUES:
        for n in range(10):
            body = dict(payload=base64.b64encode(bytes([n, 0, 255]) * n).decode(), run_at_ms=1000 + n % 3, max_attempts=1 + n % 4)
            if keys and n % 2:
                body["key"] = f"key {n}"
            assert s.call(f"/queues/{q}/jobs", body)[0] == 201
        s.call(f"/queues/{q}/jobs", dict(payload="bGF0ZXI=", run_at_ms=8_000_000_000_000))
        held = s.call(f"/queues/{q}/lease", dict(max=7, lease_ms=600000))[1]["jobs"]
        for n, j in enumerate(held[:6]):
            path, body = f"/jobs/{j['id']}/", dict(attempt=j["attempt"])
            assert s.call(path + ("ack" if n % 3 == 0 else "nack"), body if n % 3 == 0 else dict(body, retry_ms=0))[0] == 204
        if keys:
            dead = s.call(f"/queues/{q}/dead")[1]["jobs"]
            assert s.call(f"/jobs/{dead[0]['id']}/retry", dict(attempts=2))[0] == 204
            last = s.call(f"/queues/{q}/jobs", dict(payload="Z29uZQ=="))[1]["id"]
            assert s.call(f"/jobs/{last}", method="DELETE")[0] == 204
    snaps = lambda: sorted((target / "q").glob("*.snap"))

    def churn(most, enough=lambda: False):
        for _ in range(most):
            if enough():
                return
            s.call("/queues/probe/jobs", dict(payload="", run_at_ms=0))
            for j in s.call("/queues/probe/lease", dict(max=9))[1]["jobs"]:
                s.call(f"/jobs/{j['id']}/ack", dict(attempt=j["attempt"]))

    churn(150 if compacted else 0)
    # An ack that newer versions recognize when it is repeated, from the snapshot if there is one.
    j = s.call(f"/queues/{QUEUES[0]}/lease", dict(max=1))[1]["jobs"]
    last = dict(id=j[0]["id"], attempt=j[0]["attempt"]) if j else None
    before = snaps()
    if last:
        s.call(f"/jobs/{last['id']}/ack", dict(attempt=last["attempt"]))
        last = last if s.call(f"/jobs/{last['id']}/ack", dict(attempt=last["attempt"]))[0] == 204 else None
    if last and compacted:
        churn(25, lambda: snaps() != before)
        assert snaps() != before and s.call(f"/jobs/{last['id']}/ack", dict(attempt=last["attempt"]))[0] == 204
    s.kill()
    assert compacted == any((target / "q").glob("*.snap"))
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(target / "q", tmp + "/q")
        found = contents(binary, tmp + "/q")
    (target / "q" / "lock").unlink(missing_ok=True)
    (target / "expected.json").write_text(json.dumps(dict(keys=keys, finished=last, queues=found), indent=1) + "\n")
    print(target.name, sorted(p.name for p in (target / "q").iterdir()), {q: v["stats"] for q, v in found.items()})


def check(binary, fixture):
    want = json.loads((fixture / "expected.json").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(fixture / "q", tmp + "/once")
        got = contents(binary, tmp + "/once")
        assert got == want["queues"], f"{fixture.name}: got {got}, expected {want['queues']}"
        # Then use it: finish what was there, compact, and open it again.
        shutil.copytree(fixture / "q", tmp + "/q")
        s = Server(binary, tmp + "/q", "--segment-bytes", "900", "--compact-min-bytes", "1500")
        if want.get("finished"):
            j = want["finished"]
            for attempt, right in ((j["attempt"], 204), (j["attempt"] + 1, 409)):
                status, _ = s.call(f"/jobs/{j['id']}/ack", dict(attempt=attempt))
                assert status == right, f"{fixture.name}: a repeated ack answered {status}"
        for q in QUEUES:
            if want["keys"]:
                status, _ = s.call(f"/queues/{q}/jobs", dict(payload="", key="key 5"))
                assert status == 200, f"{fixture.name}: a key was forgotten"
            jobs = s.call(f"/queues/{q}/lease", dict(max=64, lease_ms=60000))[1]["jobs"]
            assert all(s.call(f"/jobs/{j['id']}/ack", dict(attempt=j["attempt"]))[0] == 204 for j in jobs)
            new = [s.call(f"/queues/{q}/jobs", dict(payload="bmV3", run_at_ms=0))[1]["id"] for _ in range(20)]
            assert len(set(new)) == 20
        s.kill()
        # As after going back to an older version and forward again: the note is there, and behind.
        note = pathlib.Path(tmp, "q", "durable")
        stale = note.read_bytes()
        s = Server(binary, tmp + "/q")
        last = s.call("/queues/probe/jobs", dict(payload=""))[1]["id"]
        assert s.call(f"/jobs/{last}", method="DELETE")[0] == 204
        s.kill()
        newer = note.read_bytes()
        assert newer != stale
        # Cut short, the log is refused if the note knows better, and opens if it does not.
        newest = max(pathlib.Path(tmp, "q").glob("wal-*"))
        whole = newest.read_bytes()
        newest.write_bytes(whole[:-5])
        for known, code in ((newer, 1), (stale, 0), (None, 0)):
            note.unlink(missing_ok=True)
            if known is not None:
                note.write_bytes(known)
            r = subprocess.run([binary, "inspect", "--dir", tmp + "/q"], capture_output=True, text=True)
            assert r.returncode == code, r.stdout
        newest.write_bytes(whole)
        note.write_bytes(stale)
        files = subprocess.run([binary, "inspect", "--dir", tmp + "/q"], capture_output=True, text=True)
        assert files.returncode == 0, files.stdout
        after = contents(binary, tmp + "/q")
        for q in QUEUES:
            old = want["queues"][q]
            assert after[q]["dead"] == old["dead"] and len(after[q]["ready"]) == 20
            assert after[q]["stats"] == dict(ready=old["stats"]["ready"] - len(old["ready"]) + 20, leased=0, dead=old["stats"]["dead"],
                                             done=old["stats"]["done"] + len(old["ready"])), (fixture.name, after[q]["stats"], old["stats"])


if __name__ == "__main__":
    if sys.argv[1] == "--make":
        for compacted in (False, True):
            make(sys.argv[2], sys.argv[3], compacted)
    else:
        found = sorted(p for p in FIXTURES.iterdir() if p.is_dir())
        assert found
        for f in found:
            check(sys.argv[1], f)
        print(f"upgrade: ok, {len(found)} directories from earlier versions")
