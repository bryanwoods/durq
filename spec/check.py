#!/usr/bin/env python3
"""Checks every specification with TLC, then puts each known bug back and requires TLC to notice.

Usage: spec/check.py [--full] [--only TEXT] [--jobs N]

Without --full the models are small and the whole run takes about a minute. TLC is downloaded once,
pinned by hash. Needs Java 11 or later: set JAVA, or have `java` on the path."""
import argparse, concurrent.futures, hashlib, os, pathlib, re, shutil, subprocess, sys, tempfile, time, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
VERSION, SHA256 = "1.7.4", "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"

STORAGE = ("NothingLost AckedIsDurable RefusesOnlyDamage TailIsOneSegment", "RecoveryEnds WritesEnd CompactionEnds")
COMMIT = ("AckedIsDurable OneLeader SomebodyLeads SleepersAreWatched TypeOK", "EveryCallerReturns FailureRestarts")
LEASES = ("RecordsFit TokensUnique Exclusive AttemptsBounded NothingLost NothingReturns KeysUnique Remembers RevivedOnce", "EveryJobEnds")
SPACE = ("NeverFills CompactionFits", "")
storage = dict(MaxRecords=3, MaxBatch=2, SegItems=4, MaxCrashes=2, MaxFaults=1, MaxCompactions=1, MaxRot=0)
commit = dict(Callers="{a, b, c}", MaxFaults=1, MaxCrashes=1, MaxOutside=1, Relative="TRUE")
leases = dict(Jobs="{1, 2}", Queues="{1}", Keys="{0, 1}", MaxAttempts=2, MaxRevives=0, LeaseTimes="{2}", Delays="{0, 1}",
              Jumps="{2}", MaxCrashes=1, MaxPend=2, MaxTries=2, Floor=0, CanExtend="TRUE", Forgets="FALSE")
one_job = dict(leases, Jobs="{1}", MaxRevives=1, MaxTries=3, MaxCrashes=2)
space = dict(Cap=150, Job=5, Rec=2, Mark=2, Reserve=12, Seg=20, Ratio=4, Filler=30)

# name, module, constants, invariants, temporal properties
QUICK = [
    ("storage", "Storage", storage, STORAGE[0], ""),
    ("storage, damaged", "Storage", dict(storage, MaxCrashes=1, MaxFaults=0, MaxRot=1), STORAGE[0], ""),
    ("storage, liveness", "Storage", dict(storage, MaxRecords=2, MaxCrashes=1), "", STORAGE[1]),
    ("group commit", "GroupCommit", commit, *COMMIT),
    ("leases", "Leases", dict(leases, MaxPend=1), LEASES[0], ""),
    ("leases, forgotten", "Leases", dict(leases, MaxPend=1, MaxCrashes=1, CanExtend="FALSE", Forgets="TRUE"), LEASES[0], ""),
    ("leases, one job retried", "Leases", one_job, LEASES[0], ""),
    ("leases, liveness", "Leases", dict(one_job, CanExtend="FALSE"), "", LEASES[1]),
    ("space", "Space", space, *SPACE),
]
FULL = QUICK + [
    ("storage, two compactions", "Storage", dict(storage, MaxRecords=4, MaxCompactions=2), STORAGE[0], ""),
    ("storage, three crashes", "Storage", dict(storage, MaxCrashes=3, MaxFaults=2), STORAGE[0], ""),
    ("storage, damaged and crashed", "Storage", dict(storage, MaxRecords=4, MaxCrashes=2, MaxRot=1), STORAGE[0], ""),
    ("group commit, four callers", "GroupCommit", dict(commit, Callers="{a, b, c, d}", MaxFaults=2, MaxCrashes=2), COMMIT[0], ""),
    ("group commit, liveness of four callers", "GroupCommit", dict(commit, Callers="{a, b, c, d}", MaxFaults=0), "", COMMIT[1]),
    ("leases, longer batches", "Leases", leases, LEASES[0], ""),
    ("leases, revived", "Leases", dict(leases, MaxRevives=1, MaxTries=3), LEASES[0], ""),
    ("leases, two crashes and queues", "Leases", dict(leases, MaxCrashes=2, Queues="{1, 2}", Delays="{0}"), LEASES[0], ""),
    ("leases, liveness of two jobs", "Leases", dict(leases, CanExtend="FALSE", MaxPend=1, Keys="{0}", Delays="{0}"), "", LEASES[1]),
    ("space, small jobs", "Space", dict(space, Job=3, Rec=1, Cap=170, Seg=40), *SPACE),
    ("space, large segments", "Space", dict(space, Seg=1000, Cap=200), *SPACE),
]

# bug, where it was found, module, constants, invariants, temporal properties, what may break.
# Entries named BUGS.md were real. The rest are mistakes that somebody changing this code could make.
BUGS = [
    ("AckBeforeSync", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable"),
    ("NoSegmentDirSync", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("NoSnapshotDirSync", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("DeleteFirst", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("RetryFailedSync", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("TrustPageCache", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("SkipMiddle", "planted", "Storage", dict(storage, MaxRot=1), STORAGE[0], "", "NothingLost"),
    ("HalfMadeForgives", "BUGS.md #1", "Storage", dict(storage, MaxRot=1), STORAGE[0], "", "NothingLost"),
    ("KeepBareMarker", "BUGS.md #3", "Storage", storage, STORAGE[0], "", "TailIsOneSegment|RefusesOnlyDamage|NothingLost|AckedIsDurable"),
    ("TrustTail", "BUGS.md, damage in the newest segment", "Storage", dict(storage, SegItems=6, MaxRot=1), STORAGE[0], "", "NothingLost"),
    ("DropHalfMade", "BUGS.md #7 and #8", "Storage", dict(storage, MaxRot=1), STORAGE[0], "", "NothingLost"),
    ("NoteBeforeSync", "planted", "Storage", storage, STORAGE[0], "", "RefusesOnlyDamage|NoteIsTrue"),
    ("IgnoreNote", "BUGS.md, damage reaching the end of the log", "Storage", dict(storage, MaxRot=1), STORAGE[0], "", "NothingLost"),
    ("TrustAnyBoot", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("ForgetBoot", "planted", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("TrustSnapshotName", "BUGS.md #5", "Storage", storage, STORAGE[0], "", "AckedIsDurable|NoteIsTrue"),
    ("AnswerEarly", "planted", "GroupCommit", commit, *COMMIT, "AckedIsDurable"),
    ("ReadAhead", "the README before it was fixed", "GroupCommit", commit, *COMMIT, "AckedIsDurable"),
    ("AckBeforeSync", "planted", "GroupCommit", commit, *COMMIT, "AckedIsDurable"),
    ("RetryFailedSync", "planted", "GroupCommit", commit, *COMMIT, "AckedIsDurable"),
    ("TrustPageCache", "planted", "GroupCommit", dict(commit, MaxCrashes=2), *COMMIT, "AckedIsDurable"),
    ("NoHeir", "planted", "GroupCommit", commit, "", "EveryCallerReturns", "temporal"),
    ("OutsideWakesNobody", "BUGS.md #6", "GroupCommit", commit, "", "EveryCallerReturns", "temporal"),
    ("FailureWakesNobody", "planted", "GroupCommit", dict(commit, MaxCrashes=0), "", "EveryCallerReturns", "temporal"),
    ("Barging", "BUGS.md, waits of 633 ms", "GroupCommit", commit, "", "EveryCallerReturns", "temporal"),
    ("StayUp", "BUGS.md, a failed server kept running", "GroupCommit", commit, "", "FailureRestarts", "temporal"),
    ("ReviveNeedsDead", "BUGS.md #2", "Leases", one_job, LEASES[0], "", "RecordsFit"),
    ("AcceptStaleAck", "planted", "Leases", one_job, LEASES[0], "", "NothingReturns|Remembers"),
    ("NoLeaseRecords", "planted", "Leases", one_job, LEASES[0], "", "TokensUnique|RecordsFit"),
    ("WallClockLeases", "planted", "Leases", one_job, LEASES[0], "", "Exclusive"),
    ("IgnoreLimitOnCrash", "planted", "Leases", one_job, LEASES[0], "", "RecordsFit|AttemptsBounded"),
    ("IgnoreKeys", "planted", "Leases", leases, LEASES[0], "", "RecordsFit|KeysUnique"),
    ("AnswerRepeatEarly", "planted", "Leases", leases, LEASES[0], "", "NothingLost"),
    ("AnswerRepeatAckEarly", "planted", "Leases", one_job, LEASES[0], "", "NothingReturns|Remembers"),
    ("AckAnyAttempt", "planted", "Leases", one_job, LEASES[0], "", "Remembers"),
    ("RepeatNackActs", "planted", "Leases", one_job, LEASES[0], "", "Exclusive"),
    ("ReviveAgain", "planted", "Leases", dict(one_job, MaxRevives=2, MaxTries=4, MaxCrashes=0), LEASES[0], "", "RevivedOnce"),
    ("ForgetKeys", "planted", "Leases", leases, LEASES[0], "", "KeysUnique"),
    ("SnapshotForgets", "planted", "Leases", one_job, LEASES[0], "", "Remembers"),
    ("NoExpiry", "planted", "Leases", dict(one_job, CanExtend="FALSE"), "", LEASES[1], "temporal"),
    ("ForgetLogGrowth", "BUGS.md #4", "Space", space, *SPACE, "NeverFills"),
    ("NoReserve", "BUGS.md, a full disk failed the queue", "Space", space, *SPACE, "NeverFills|CompactionFits"),
    ("ForgetSnapshotCopy", "planted", "Space", dict(space, Reserve=4, Seg=4, Cap=110), *SPACE, "NeverFills"),
    ("CompactAnyway", "BUGS.md, a compaction that could not fit", "Space", dict(space, Filler=100), "CompactionFits", "", "CompactionFits"),
]


def java():
    for j in [os.environ.get("JAVA"), "/opt/homebrew/opt/openjdk@21/bin/java", "java"]:
        if j and shutil.which(j):
            return j
    sys.exit("spec/check.py: no Java found; set JAVA")


def jar():
    path = pathlib.Path(os.environ.get("TLA_JAR") or pathlib.Path.home() / ".cache/durq" / f"tla2tools-{VERSION}.jar")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(f".{os.getpid()}")
        urllib.request.urlretrieve(f"https://github.com/tlaplus/tlaplus/releases/download/v{VERSION}/tla2tools.jar", part)
        part.rename(path)
    if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256:
        sys.exit(f"spec/check.py: {path} is not the expected TLC {VERSION}")
    return str(path)


def tlc(module, constants, invariants="", properties="", spec="Spec", workers=2, extra=(), where=HERE, memory="3g"):
    """Runs TLC. Answers (what broke or None, distinct states, output)."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = pathlib.Path(tmp, "model.cfg")
        cfg.write_text(f"SPECIFICATION {spec}\nCHECK_DEADLOCK FALSE\nCONSTANTS\n" + "".join(f"  {k} {v}\n" if str(v).startswith("<-") else f"  {k} = {v}\n" for k, v in constants.items())
                       + (f"INVARIANTS {invariants}\n" if invariants else "") + (f"PROPERTIES {properties}\n" if properties else ""))
        out = subprocess.run([java(), "-XX:+UseParallelGC", f"-Xmx{memory}", "-Xss16m", f"-DTLA-Library={HERE}", f"-Djava.io.tmpdir={tmp}", "-cp", jar(), "tlc2.TLC",
                              "-workers", str(workers), "-metadir", tmp, "-config", str(cfg), *extra, f"{module}.tla"],
                             cwd=where, capture_output=True, text=True).stdout
    states = re.findall(r"([\d,]+) distinct states found", out)
    count = int(states[-1].replace(",", "")) if states else 0
    if "Model checking completed. No error has been found." in out:
        return None, count, out
    broke = re.search(r"Invariant (\w+) is violated", out)
    if broke:
        return broke[1], count, out
    if "Temporal properties were violated" in out:
        return "temporal", count, out
    return "TLC ERROR", count, out


def main():
    ask = argparse.ArgumentParser(description=__doc__)
    ask.add_argument("--full", action="store_true")
    ask.add_argument("--only", default="", help="a regular expression for the names to check")
    ask.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    a = ask.parse_args()
    java(), jar()

    def good(m):
        began = time.time()
        broke, n, out = tlc(m[1], dict(m[2], Bug='"none"'), m[3], m[4])
        return broke is None, f"{'holds ' if broke is None else 'BROKEN'}  {m[0]}: {n:,} states, {time.time() - began:.0f} s", out

    def bad(b):
        broke, n, out = tlc(b[2], dict(b[3], Bug=f'"{b[0]}"'), b[4], b[5])
        ok = broke is not None and re.fullmatch(b[6], broke) is not None
        return ok, f"{'caught' if ok else 'MISSED'}  {b[2]}/{b[0]} ({b[1]}): {broke}", out

    work = [(good, m) for m in (FULL if a.full else QUICK)] + [(bad, b) for b in BUGS]
    work = [(f, x) for f, x in work if re.search(a.only, f"{x[0]} {x[2]}", re.I)]
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as pool:
        for ok, line, out in pool.map(lambda w: w[0](w[1]), work):
            print(line, flush=True)
            if not ok:
                failed += 1
                print(out[-6000:])
    print(f"{len(work) - failed} of {len(work)} as expected")
    return 1 if failed or not work else 0


if __name__ == "__main__":
    sys.exit(main())
