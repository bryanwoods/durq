"""What a drive with a volatile cache may hold when the power goes. Runs in the guest, as root.

The disk under durq is a dm-log-writes device, which logs every write and flush with its contents. Clients
add a mark to that log after each answer. Afterwards the disk is rebuilt as of one flush after another:
everything before the flush is there, and of what was written since, any part may be missing. The file
system is mounted, durq is started on it, and everything answered by then is looked for.

Usage: replay.py FILE_SYSTEM SECONDS_OF_LOAD SECONDS_OF_REPLAY SEED. At most 1,000 jobs are made. /dev/vda is the disk, already
formatted, and /dev/vdb is room for the log. https://docs.kernel.org/admin-guide/device-mapper/log-writes.html"""
import http.client, json, os, random, re, struct, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor

system, load, replay, seed = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
SECTOR, FLUSH, FUA, DISCARD, MARK = 512, 1, 2, 4, 8
MAGIC = 0x6a736677736872
DMSETUP = ["/usr/sbin/dmsetup", "--noudevsync", "--noudevrules"]


def run(*a):
    subprocess.run(a, check=True, stdout=subprocess.DEVNULL)


def copy(a, b):
    """Only what was ever written, so that a copy is cheap."""
    with open(a, "rb") as f, open(b, "wb") as g:
        size, at = os.fstat(f.fileno()).st_size, 0
        os.ftruncate(g.fileno(), size)
        while at < size:
            try:
                at = os.lseek(f.fileno(), at, os.SEEK_DATA)
            except OSError:
                break
            end = os.lseek(f.fileno(), at, os.SEEK_HOLE)
            while at < end:
                at += os.sendfile(g.fileno(), f.fileno(), at, end - at) if os.lseek(g.fileno(), at, 0) >= 0 else 0


class Server:
    def __init__(self, folder):
        self.p = subprocess.Popen(["/durq", "serve", "--dir", folder, "--port", "0", "--workers", "16", "--segment-bytes", "6000",
                                   "--compact-min-bytes", "20000"], stderr=subprocess.PIPE, text=True)
        said = ""
        while line := self.p.stderr.readline():
            said += line
            if found := re.search(r"127\.0\.0\.1:(\d+)", line):
                self.port = int(found[1])
                return
        raise RuntimeError("durq did not start: " + said)

    def kill(self):
        self.p.kill()
        self.p.wait()
        self.p.stderr.close()


class Client:
    def __init__(self, server):
        self.c = http.client.HTTPConnection("127.0.0.1", server.port, timeout=60)

    def call(self, path, body):
        self.c.request("POST", path, json.dumps(body))
        r = self.c.getresponse()
        raw = r.read()
        return r.status, json.loads(raw) if raw else {}


def record():
    size = int(open("/sys/block/vda/size").read())
    run(*DMSETUP, "create", "logged", "--table", f"0 {size} log-writes /dev/vda /dev/vdb")
    run("/bin/busybox", "mount", "-t", system, "/dev/dm-0", "/data")
    server, end, sent = Server("/data/q"), time.time() + load, [0] * 6

    def mark(text):
        run(*DMSETUP, "message", "logged", "0", "mark", text)

    def client(k):
        r, c = random.Random(f"{seed} {k}"), Client(server)
        # The log is read into memory afterwards.
        while time.time() < end and sum(sent) < 1000:
            key = f"{k}-{sent[k]}"
            sent[k] += 1
            assert c.call("/queues/q/jobs", dict(payload="QUJD" * r.randrange(1, 60), key=key, max_attempts=1000))[0] == 201
            mark(f"added:{key}")
            if r.random() < 0.6:
                for j in c.call(f"/queues/q/lease", dict(max=1, lease_ms=600000))[1]["jobs"]:
                    # Which job it is shows only in its key, and leases do not carry that. Ask by number.
                    mark(f"acking:{j['id']}")
                    assert c.call(f"/jobs/{j['id']}/ack", dict(attempt=j["attempt"]))[0] == 204
                    mark(f"acked:{j['id']}")
        c.c.close()
    with ThreadPoolExecutor(len(sent)) as pool:
        list(pool.map(client, range(len(sent))))
    server.kill()
    run("/bin/busybox", "umount", "/data")
    run(*DMSETUP, "remove", "logged")
    return sum(sent)


def entries():
    """Each log entry: its flags, where it goes, and its bytes or its mark."""
    out = []
    with open("/dev/vdb", "rb") as f:
        magic, _, count, size = struct.unpack("<QQQI", f.read(28))
        assert magic == MAGIC and size == SECTOR, "no log"
        at = SECTOR
        for _ in range(count):
            f.seek(at)
            head = f.read(SECTOR)
            sector, sectors, flags, length = struct.unpack_from("<QQQQ", head)
            at += SECTOR
            if flags & MARK:
                out.append((flags, 0, head[32:32 + length].rstrip(b"\0").decode()))
                continue
            data = b"" if flags & DISCARD else f.read(sectors * SECTOR)
            out.append((flags, sector * SECTOR, sectors * SECTOR if flags & DISCARD else data))
            at += len(data) if not flags & DISCARD else 0
    return out


def put(f, e):
    flags, at, data = e
    f.seek(at)
    # What a discarded range reads as is up to the drive. Zeros are the common answer.
    f.write(b"\0" * data if flags & DISCARD else data)


def check(image, marks):
    """Mounts the image and looks for everything that was answered by then."""
    device = subprocess.run(["/usr/sbin/losetup", "-f", "--show", image], check=True, capture_output=True, text=True).stdout.strip()
    try:
        run("/bin/busybox", "mount", "-t", system, device, "/data")
        try:
            if not os.path.isdir("/data/q"):
                return [] if not marks else ["the queue is gone"]
            r = subprocess.run(["/durq", "inspect", "--dir", "/data/q"], capture_output=True, text=True)
            if r.returncode:
                return ["inspect: " + "; ".join(l for l in r.stdout.split("\n") if "PROBLEM" in l)[:300]]
            server = Server("/data/q")
            try:
                added = [m.split(":")[1] for m in marks if m.startswith("added")]
                started = {int(m.split(":")[1]) for m in marks if m.startswith("acking")}
                done = {int(m.split(":")[1]) for m in marks if m.startswith("acked")}

                def ask(keys):
                    c = Client(server)
                    got = [(k, *c.call("/queues/q/jobs", dict(payload="", key=k))) for k in keys]
                    c.c.close()
                    return got
                with ThreadPoolExecutor(8) as pool:
                    got = [x for part in pool.map(ask, [added[n::8] for n in range(8)]) for x in part]
            finally:
                server.kill()
            # A key answers 200 with its job's number while the job is there, and makes a new job otherwise.
            there = {out["id"] for _, status, out in got if status == 200}
            new = sum(status == 201 for _, status, _ in got)
            wrong = [f"job {i} came back after its ack was answered" for i in there & done]
            if new > len(started):
                wrong.append(f"{new} of {len(added)} added jobs are not there, and only {len(started)} can have been finished")
            if new < len(done):
                wrong.append(f"{len(done)} jobs were finished and only {new} are gone")
            return wrong
        finally:
            run("/bin/busybox", "umount", "/data")
    except (subprocess.CalledProcessError, RuntimeError) as e:
        return [str(e)[:400]]
    finally:
        run("/usr/sbin/losetup", "-d", device)


os.makedirs("/tmp/m", exist_ok=True)
run("/bin/busybox", "mount", "-t", "tmpfs", "-o", "size=90%", "tmpfs", "/tmp/m")
base = "/tmp/m/base"
with open("/dev/vda", "rb") as f, open(base, "wb") as g:
    while block := f.read(1 << 20):
        g.seek(len(block), 1) if not any(block) else g.write(block)
    g.truncate(f.tell())
jobs = record()
log = entries()
flushes = [n for n, e in enumerate(log) if e[0] & FLUSH and not e[0] & MARK]
print(f"replay: {system}: {jobs} jobs, {len(log)} entries, {len(flushes)} flushes, {sum(bool(e[0] & MARK) for e in log)} marks", flush=True)
r, end, images, at, failed = random.Random(seed), time.time() + replay, 0, 0, 0
# Every few flushes, so that the whole run is covered in the time there is.
step, spent, n = 1, time.time(), 0
with open(base, "r+b") as f:
    while n < len(flushes) and time.time() < end and failed < 3:
        last = flushes[n]
        following = flushes[n + 1] if n + 1 < len(flushes) else len(log)
        for e in log[at:last + 1]:
            if not e[0] & MARK and (e is not log[last] or e[0] & FUA):
                put(f, e)
        f.flush()
        # What came with the flush was written after it.
        open_ = [log[last]] * (not log[last][0] & FUA and bool(log[last][2])) + [e for e in log[last + 1:following] if not e[0] & MARK]
        marks = [e[2] for e in log[:following] if e[0] & MARK]
        for keep in (0, r.random(), 1):
            image = "/tmp/m/image"
            copy(base, image)
            with open(image, "r+b") as g:
                for e in open_:
                    if e[0] & FUA or r.random() < keep:
                        put(g, e)
            images += 1
            for why in check(image, marks):
                failed += 1
                print(f"replay: {system}: FAILED after flush {n}, keeping {keep:.2f} of {len(open_)} later writes: {why}", flush=True)
        if not log[last][0] & FUA and log[last][2]:
            put(f, log[last])
        at = last + 1
        each = (time.time() - spent) / (images / 3)
        n += max(1, round((len(flushes) - n) * each / max(end - time.time(), each)))
print(f"replay: {system}: {'FAILED' if failed else 'ok'}, {images} disks", flush=True)
