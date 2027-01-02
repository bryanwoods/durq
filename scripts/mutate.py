#!/usr/bin/env python3
"""Changes the code in one small way at a time and checks that some test notices.

Usage: scripts/mutate.py [--files GLOB,...] [--shard I/N] [--jobs N] [--sample N] [--list] [--only ID,...]

A mutant that no check notices is a missing test, or changes nothing that matters. The second kind is
listed with its reason in scripts/mutants.txt; any other survivor fails the run. Planted bugs (`canary`)
are left alone, since nothing but the simulator turns them on."""
import argparse, concurrent.futures, hashlib, os, pathlib, queue, random, re, shutil, signal, subprocess, sys, tempfile, time

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILES = ["src/core/*.blood", "src/log/*.blood", "src/queue.blood"]
SWAPS = [
    (r" < ", [" <= "]), (r" <= ", [" < "]), (r" > ", [" >= "]), (r" >= ", [" > "]), (r" == ", [" != "]), (r" != ", [" == "]),
    (r" && ", [" || "]), (r" \|\| ", [" && "]), (r" \+ ", [" - "]), (r" - ", [" + "]), (r" \* ", [" + "]), (r" / ", [" * "]),
    (r" \+= ", [" -= "]), (r" -= ", [" += "]), (r"\btrue\b", ["false"]), (r"\bfalse\b", ["true"]),
    (r"std\.num\.max\(", ["std.num.min("]), (r"std\.num\.min\(", ["std.num.max("]),
    (r"(?<![\w.\"])(\d+)(?![\w.\"])", [lambda m: str(int(m[0]) + 1)]),
    (r"\.Ready\b", [".Dead"]), (r"\.(Included|Excluded)\(", [lambda m: ".Excluded(" if m[1] == "Included" else ".Included("]),
]


def mutants(path):
    """(id, line number, old line, new line) for each way to change this file."""
    lines, out, tests = path.read_text().split("\n"), [], re.compile(r"^\s*(///?|namespace|@|\}|pub const T_|priv const FORMAT|pub \w+: u64 = \d+,)")
    inside = None  # the indentation of a planted bug's own block
    for n, line in enumerate(lines):
        if inside is not None:
            inside = None if re.match(inside + r"\}", line) else inside
            continue
        if re.match(r"\s*if canary is \.\w+.*\{$", line):
            inside = re.match(r"\s*", line)[0]
            continue
        code = re.split(r"(?<!:)//", line)[0]
        if tests.match(line) or "canary" in line or not code.strip() or re.match(r"\s*(pub |priv )?(fn|struct|enum|layer|impl)\b.*\{\s*$", code):
            continue
        quoted = [(m.start(), m.end()) for m in re.finditer(r'"(\\.|[^"\\])*"', code)]
        for pattern, news in SWAPS:
            for m in re.finditer(pattern, code):
                # Messages are for people.
                if any(a < m.start() < b for a, b in quoted):
                    continue
                for new in news:
                    out.append((n, line, line[:m.start()] + (new(m) if callable(new) else new) + line[m.end():]))
        if m := re.match(r"(\s*(?:\} else )?if )(?!.*\bis \.\w+\(\w)([^{]+?)( \{.*)$", code):
            out.append((n, line, f"{m[1]}!({m[2]}){m[3]}"))
        # Leave a statement out.
        if re.match(r"\s*[\w.]+(\[[^\]]*\])?(\(.*\)\??| [-+]?= [^{]*)$", code) and not re.match(r"\s*(let|return|fail|defer|errdefer)\b", code):
            out.append((n, line, re.match(r"\s*", line)[0] + "()"))
    made, rel = {}, str(path.relative_to(ROOT))
    for n, old, new in out:
        if old != new:
            # Named by content, so that the list of known ones survives edits elsewhere in the file.
            ident = hashlib.sha256(f"{rel}|{old.strip()}|{new.strip()}".encode()).hexdigest()[:8]
            again = sum(k.split(".")[0] == ident for k in made)
            made[f"{ident}.{again}" if again else ident] = (rel, n, old, new)
    return made


def run(cmd, cwd, limit):
    """Exit code, or None when it ran too long. Kills everything it started."""
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=limit)
        return p.returncode, out
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return None, "too slow"


# Quickest first. Each is (name, command, seconds allowed).
CHECKS = [
    ("test", ["blood", "test", "-x", "--skip-tag", "threads"], 90),
    ("build", ["blood", "build", "durq.main", "--release", "-o", "durq"], 120),
    ("sim", ["./durq", "sim", "--seeds", "400", "--steps", "3000", "--jobs", "2", "--out", "failures"], 40),
    # How threads interleave is up to chance, so these get three tries.
    ("threads", ["blood", "test", "-x", "--tag", "threads"], 90),
    ("threads", ["blood", "test", "-x", "--tag", "threads"], 90),
    ("threads", ["blood", "test", "-x", "--tag", "threads"], 90),
    ("api", ["python3", "scripts/api.py", "./durq"], 40),
    ("upgrade", ["python3", "scripts/upgrade.py", "./durq"], 40),
]


def attempt(home, mutant):
    rel, n, old, new = mutant
    path = home / rel
    original = path.read_text()
    lines = original.split("\n")
    lines[n] = new
    path.write_text("\n".join(lines))
    try:
        code, out = run(["blood", "check"], home, 60)
        if code != 0:
            return "invalid"
        for name, cmd, limit in CHECKS:
            code, out = run(cmd, home, limit)
            if code != 0:
                return name if code is not None else name + " (too slow)"
        return "SURVIVED"
    finally:
        path.write_text(original)


def known():
    path = ROOT / "scripts/mutants.txt"
    return {l.split()[0] for l in path.read_text().splitlines() if l.strip() and not l.startswith("#")} if path.exists() else set()


def main():
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("--files", default=",".join(FILES))
    ask.add_argument("--shard", default="0/1")
    ask.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 3))
    ask.add_argument("--sample", type=int, default=0)
    ask.add_argument("--only", default="")
    ask.add_argument("--list", action="store_true")
    a = ask.parse_args()
    every = {}
    for g in a.files.split(","):
        for p in sorted(ROOT.glob(g)):
            if not p.name.endswith("_tests.blood"):
                every.update(mutants(p))
    fine = known()
    stale = [] if a.files != ",".join(FILES) else sorted(fine - every.keys())
    ids = [i for i in every if i in a.only.split(",")] if a.only else [i for i in every if i not in fine]
    shard, of = map(int, a.shard.split("/"))
    ids = sorted(ids)[shard::of]
    if a.sample:
        ids = random.Random(0).sample(ids, min(a.sample, len(ids)))
    if a.list:
        for i in ids:
            print(i, f"{every[i][0]}:{every[i][1] + 1}", every[i][3].strip())
        return 0
    began, tally, lived, homes = time.time(), {}, [], queue.Queue()
    with tempfile.TemporaryDirectory() as tmp:
        for n in range(a.jobs):
            home = pathlib.Path(tmp, str(n))
            shutil.copytree(ROOT, home, ignore=shutil.ignore_patterns(".git", ".blood", "durq", "durq-tsan", "failures", "__pycache__"))
            homes.put(home)

        def one(i):
            home = homes.get()
            try:
                return i, attempt(home, every[i])
            finally:
                homes.put(home)
        with concurrent.futures.ThreadPoolExecutor(a.jobs) as pool:
            for i, how in pool.map(one, ids):
                tally[how] = tally.get(how, 0) + 1
                rel, n, old, new = every[i]
                if how == "SURVIVED":
                    lived.append(i)
                print(f"{i} {how:10} {rel}:{n + 1}  {old.strip()}  =>  {new.strip()}", flush=True)
    valid = sum(tally.values()) - tally.get("invalid", 0)
    print(f"mutate: {valid} mutants, {valid - len(lived)} noticed, {len(lived)} survived, {len(fine)} known to change nothing ({time.time() - began:.0f} s) {tally}")
    if stale:
        print("in scripts/mutants.txt but gone from the code:", *stale)
    return 1 if lived or stale else 0


if __name__ == "__main__":
    sys.exit(main())
