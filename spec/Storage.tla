------------------------------ MODULE Storage ------------------------------
(* The log on disk: appending, rolling segments, compaction and recovery, at the granularity of the
   calls in src/disk/disk.blood. The process or the power can go between any two calls, and any call
   can fail. See spec/README.md.

   A file is a sequence of items: <<"H", n>> a segment header, <<"M", n>> a batch marker, <<"R", n>>
   record n, <<"S", n>> a snapshot of every record before n, <<"X", 0>> bytes that do not check out. *)
EXTENDS Integers, Sequences, FiniteSets, TLC

CONSTANTS
  MaxRecords,      \* records ever written
  MaxBatch,        \* records in one batch
  SegItems,        \* a segment holding more items than this is rolled
  MaxCrashes,      \* power losses and process kills
  MaxFaults,       \* failed disk calls
  MaxCompactions,
  MaxRot,          \* acknowledged items damaged at rest
  Bug              \* "none", or a known bug to put back

VARIABLES
  files,    \* inode -> [cache, stable, pend]: what reads show, what survives, what may
  live,     \* name -> inode, as reads show it
  dur,      \* name -> inode, as it would survive
  dirops,   \* directory changes not yet synced
  pc,       \* the next disk call
  todo,     \* what follows the segment being created: "append", "snap" or "stale"
  tail,     \* inode of the open segment
  next,     \* the next record's number
  batch,    \* records in the batch being written
  synced,   \* the queue believes every record before this is durable
  acked,    \* every record before this has been acknowledged to somebody
  base,     \* recovery: the snapshot it starts from
  torn,     \* recovery: may the last segment end in an unfinished write?
  good,     \* recovery: how many items of the last segment to keep
  got,      \* recovery: the records it found, {0} before it has looked
  note,     \* the note of how far the log is durable, as reads show it: every record before this. 0 for none
  noted,    \* what the note may say after the power goes, besides nothing
  ran,      \* the boot the queue last ran in, by its own record: "same" as now, "old", or "none" if there is no record
  cut,      \* damage has reached the end of the log since the queue was last open
  crashes, faults, compactions, rots

disk == <<files, live, dur, dirops>>
side == <<note, noted, cut>>
counts == <<crashes, faults, compactions, rots>>
prog == <<pc, todo, tail, next, batch, synced, acked, base, torn, good, got>>
vars == <<disk, prog, counts, side, ran>>

X == <<"X", 0>>
None == {0}
Wal(n) == <<"wal", n>>
Snap(n) == <<"snap", n>>
WalTmp(n) == <<"wal.tmp", n>>
SnapTmp(n) == <<"snap.tmp", n>>

---------------------------------------------------------------------------
(* The disk. *)

Max(S) == CHOOSE x \in S : \A y \in S : y <= x
Min(S) == CHOOSE x \in S : \A y \in S : y >= x

Without(f, k) == [x \in DOMAIN f \ {k} |-> f[x]]
With(f, k, v) == (k :> v) @@ f

\* One pending write reaching the platter. A write beyond the end leaves a hole.
Land(s, w) ==
  IF w.item = <<"CUT", 0>> THEN SubSeq(s, 1, IF w.at - 1 < Len(s) THEN w.at - 1 ELSE Len(s))
  ELSE LET n == IF Len(s) < w.at THEN w.at ELSE Len(s)
       IN [i \in 1..n |-> IF i = w.at THEN w.item ELSE IF i <= Len(s) THEN s[i] ELSE X]

RECURSIVE LandAll(_, _)
LandAll(s, ws) == IF ws = <<>> THEN s ELSE LandAll(Land(s, Head(ws)), Tail(ws))

\* What a file can hold after the power goes: some prefix of its pending writes, perhaps then garbage.
Torn(f) ==
  {LandAll(f.stable, SubSeq(f.pend, 1, k)) : k \in 0..Len(f.pend)}
  \cup {Land(LandAll(f.stable, SubSeq(f.pend, 1, k - 1)), [at |-> f.pend[k].at, item |-> X]) :
          k \in {k \in 1..Len(f.pend) : f.pend[k].item[1] # "CUT"}}

ApplyDir(names, op) ==
  CASE op.op = "create" -> With(names, op.name, op.ino)
    [] op.op = "rename" ->
         LET n == IF op.name \in DOMAIN names /\ names[op.name] = op.ino THEN Without(names, op.name) ELSE names
         IN With(n, op.to, op.ino)
    [] op.op = "remove" ->
         IF op.name \in DOMAIN names /\ names[op.name] = op.ino THEN Without(names, op.name) ELSE names

RECURSIVE ApplyDirs(_, _, _)
ApplyDirs(names, ops, keep) ==
  IF ops = <<>> THEN names
  ELSE ApplyDirs(IF 1 \in keep THEN ApplyDir(names, Head(ops)) ELSE names, Tail(ops), {k - 1 : k \in keep})

Range(f) == {f[x] : x \in DOMAIN f}
\* Forgets files nothing can reach, so that equal disks are equal states.
Prune(fs, a, b, open) == [i \in DOMAIN fs \cap (Range(a) \cup Range(b) \cup open) |-> fs[i]]
NewIno == Min({i \in 1..(Cardinality(DOMAIN files) + 1) : i \notin DOMAIN files})

Open(name) ==
  /\ UNCHANGED dur
  /\ IF name \in DOMAIN live THEN UNCHANGED <<files, live, dirops>>
     ELSE /\ files' = With(files, NewIno, [cache |-> <<>>, stable |-> <<>>, pend |-> <<>>])
          /\ live' = With(live, name, NewIno)
          /\ dirops' = Append(dirops, [op |-> "create", name |-> name, ino |-> NewIno])
InoOf(name) == IF name \in DOMAIN live THEN live[name] ELSE NewIno

Write(i, items) ==
  /\ files' = [files EXCEPT ![i] = [@ EXCEPT
       !.cache = @ \o items,
       !.pend = @ \o [k \in 1..Len(items) |-> [at |-> Len(files[i].cache) + k, item |-> items[k]]]]]
  /\ UNCHANGED <<live, dur, dirops>>
Cut(i, n) ==
  /\ files' = [files EXCEPT ![i] = [@ EXCEPT !.cache = SubSeq(@, 1, n),
       !.pend = Append(@, [at |-> n + 1, item |-> <<"CUT", 0>>])]]
  /\ UNCHANGED <<live, dur, dirops>>
Sync(i) ==
  /\ files' = [files EXCEPT ![i] = [@ EXCEPT !.stable = LandAll(@, files[i].pend), !.pend = <<>>]]
  /\ UNCHANGED <<live, dur, dirops>>
Rename(a, b, open) ==
  LET op == [op |-> "rename", name |-> a, to |-> b, ino |-> live[a]]
      n == ApplyDir(live, op)
  IN /\ live' = n /\ dirops' = Append(dirops, op) /\ UNCHANGED dur
     /\ files' = [i \in DOMAIN files \cap (Range(n) \cup Range(dur) \cup open \cup {d.ino : d \in Range(dirops')}) |-> files[i]]
Remove(a) ==
  LET op == [op |-> "remove", name |-> a, ino |-> live[a]]
  IN live' = ApplyDir(live, op) /\ dirops' = Append(dirops, op) /\ UNCHANGED <<dur, files>>
SyncDir(open) ==
  LET n == ApplyDirs(dur, dirops, 1..Len(dirops))
  IN dur' = n /\ dirops' = <<>> /\ files' = Prune(files, live, n, open) /\ UNCHANGED live

---------------------------------------------------------------------------
(* Reading a directory back, as src/log/recovery.blood does. *)

Names(kind) == {n[2] : n \in {x \in DOMAIN live : x[1] = kind}}
Items(n) == files[live[Wal(n)]].cache
SnapOk(n) == files[live[Snap(n)]].cache = <<<<"S", n>>>>
HeadOk(n) == Len(Items(n)) > 0 /\ Items(n)[1] = <<"H", n>>

\* A last segment without a whole header held nothing. It counts as an empty segment, and is not removed:
\* it shows that the one before it was finished, which gets no allowance for an unfinished write.
HalfMade == Names("wal") # {} /\ LET l == Max(Names("wal")) IN ~HeadOk(l) /\ Len(Items(l)) <= 1
DropsHalfMade == Bug \in {"HalfMadeForgives", "DropHalfMade"}
Parts(n) == IF HalfMade /\ n = Max(Names("wal")) /\ ~DropsHalfMade THEN <<<<"H", n>>>> ELSE Items(n)

Marked(items, from) == \E k \in from..Len(items) : items[k][1] = "M"

\* Reads segment items from position `at`. `bare` is a marker with no records after it yet.
RECURSIVE Scan(_, _, _, _, _, _)
Scan(items, at, lsn, bare, recs, last) ==
  IF at > Len(items)
  THEN [ok |-> TRUE, lsn |-> lsn, recs |-> recs, good |-> IF bare > 0 /\ Bug # "KeepBareMarker" THEN bare - 1 ELSE at - 1]
  ELSE LET i == items[at] IN
    CASE i[1] = "M" -> IF i[2] # lsn THEN [ok |-> FALSE] ELSE Scan(items, at + 1, lsn, at, recs, last)
      [] i[1] = "R" -> Scan(items, at + 1, lsn + 1, 0, recs \cup {IF lsn >= base THEN i[2] ELSE lsn}, last)
      [] OTHER ->
         IF (last /\ torn /\ (Bug = "TrustTail" \/ ~Marked(items, at + 1))) \/ Bug = "SkipMiddle"
         THEN Scan(SubSeq(items, 1, at - 1), at, lsn, bare, recs, last)
         ELSE [ok |-> FALSE]

RECURSIVE ScanFrom(_, _, _)
ScanFrom(segs, lsn, recs) ==
  LET s == Min(segs)
      last == Cardinality(segs) = 1
      r == IF (s # lsn /\ Bug # "SkipMiddle") \/ Len(Parts(s)) = 0 \/ Parts(s)[1] # <<"H", s>> THEN [ok |-> FALSE] ELSE Scan(Parts(s), 2, s, 0, recs, last)
  IN IF ~r.ok \/ last THEN r ELSE ScanFrom(segs \ {s}, r.lsn, r.recs)

Look ==
  LET segs == Names("wal")
      old == {s \in segs : s <= base}
  IN IF segs = {} THEN (IF base # 1 THEN [ok |-> FALSE] ELSE [ok |-> TRUE, lsn |-> 1, recs |-> {}, good |-> 0])
     ELSE IF old = {} THEN [ok |-> FALSE]
     ELSE LET r == ScanFrom({s \in segs : s >= Max(old)}, Max(old), 1..(base - 1))
          IN IF r.ok /\ r.lsn < base THEN [ok |-> FALSE] ELSE r

---------------------------------------------------------------------------
(* The program: one disk call per step. `Fail` can replace any of them. *)

At(p) == pc = p
Goto(p) == pc' = p
Keep(S) == UNCHANGED S
Same == UNCHANGED <<counts, side>>

Init ==
  /\ files = <<>> /\ live = <<>> /\ dur = <<>> /\ dirops = <<>>
  /\ pc = "down" /\ todo = "none" /\ tail = 0 /\ next = 1 /\ batch = 0 /\ synced = 1 /\ acked = 1
  /\ base = 1 /\ torn = TRUE /\ good = 0 /\ got = None
  /\ crashes = 0 /\ faults = 0 /\ compactions = 0 /\ rots = 0
  /\ note = 0 /\ noted = {} /\ cut = FALSE /\ ran = "none"

\* A batch of k records is taken and the leader starts to write it, in a new segment if `roll`.
MustRoll(k) == Len(files[tail].cache) > 1 /\ Len(files[tail].cache) + k > SegItems
Begin(k, roll) ==
  /\ At("idle") /\ next + k - 1 <= MaxRecords
  /\ batch' = k
  /\ IF roll
     THEN Goto("create") /\ todo' = "append" ELSE Goto("append") /\ todo' = "none"
  /\ UNCHANGED <<disk, tail, next, synced, acked, base, torn, good, got>> /\ Same

BeginCompact ==
  /\ At("idle") /\ compactions < MaxCompactions /\ Len(files[tail].cache) > 1
  /\ compactions' = compactions + 1
  /\ Goto("create") /\ todo' = "snap"
  /\ UNCHANGED <<disk, tail, next, batch, synced, acked, base, torn, good, got, crashes, faults, rots, side>>

Create ==
  /\ At("create") /\ Open(Wal(next)) /\ tail' = InoOf(Wal(next)) /\ Goto("head")
  /\ UNCHANGED <<todo, next, batch, synced, acked, base, torn, good, got>> /\ Same
WriteHead ==
  /\ At("head") /\ Write(tail, <<<<"H", next>>>>) /\ Goto("headsync")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
AfterCreate == CASE todo = "append" -> "append" [] todo = "snap" -> (IF Bug = "DeleteFirst" THEN "drop" ELSE "snapopen") [] todo = "stale" -> "stale"
HeadSync ==
  /\ At("headsync") /\ Sync(tail) /\ Goto(IF Bug = "NoSegmentDirSync" THEN AfterCreate ELSE "headdir")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
HeadDir ==
  /\ At("headdir") /\ SyncDir({tail}) /\ Goto(AfterCreate)
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same

BatchItems == <<<<"M", next>>>> \o [k \in 1..batch |-> <<"R", next + k - 1>>]
AppendBatch ==
  /\ At("append") /\ Write(tail, BatchItems) /\ next' = next + batch
  /\ IF Bug = "AckBeforeSync" THEN synced' = next' /\ Goto("note") ELSE UNCHANGED synced /\ Goto("sync")
  /\ IF Bug = "NoteBeforeSync" THEN note' = next' /\ noted' = noted \cup {next'} /\ UNCHANGED cut ELSE UNCHANGED side
  /\ UNCHANGED <<todo, tail, batch, acked, base, torn, good, got>> /\ UNCHANGED counts
SyncBatch ==
  /\ At("sync") /\ Sync(tail) /\ synced' = next /\ Goto("note")
  /\ UNCHANGED <<todo, tail, next, batch, acked, base, torn, good, got>> /\ Same

\* The note follows the fsync. It is synced only now and then, and not here: a sync only rules out some of the
\* older notes that a power loss may leave. It goes at the end of a small file, which is emptied first when it
\* is full, so a power loss may also leave none. A write that fails may spoil the file. That is no reason to stop: the log is durable without it.
NoteValue == IF got = None THEN synced ELSE next
WriteNote ==
  /\ At("note") /\ Goto(IF got = None THEN "idle" ELSE "open") /\ UNCHANGED cut
  /\ (note' = NoteValue /\ noted' = noted \cup {NoteValue}) \/ UNCHANGED <<note, noted>> \/ (note' = 0 /\ UNCHANGED noted)
  /\ UNCHANGED <<disk, todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ UNCHANGED counts

\* Callers are told. Only then does losing a record matter.
AnswerTo(n) ==
  /\ n \in (acked + 1)..synced /\ pc \notin {"down", "refused"} /\ got = None
  /\ acked' = n
  /\ UNCHANGED <<disk, pc, todo, tail, next, batch, synced, base, torn, good, got>> /\ Same
Answer == AnswerTo(synced)

SnapOpen ==
  /\ At("snapopen") /\ Open(SnapTmp(next)) /\ Goto("snapwrite")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
SnapWrite ==
  /\ At("snapwrite") /\ Write(live[SnapTmp(next)], <<<<"S", next>>>>) /\ Goto("snapsync")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
SnapSync ==
  /\ At("snapsync") /\ Sync(live[SnapTmp(next)]) /\ Goto("snapname")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
SnapName ==
  /\ At("snapname") /\ Rename(SnapTmp(next), Snap(next), {tail})
  /\ Goto(IF Bug = "NoSnapshotDirSync" THEN "drop" ELSE "snapdir")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
SnapDir ==
  /\ At("snapdir") /\ SyncDir({tail}) /\ Goto(IF Bug = "DeleteFirst" THEN "idle" ELSE "drop")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same

\* Files the snapshot replaces: segments first, then older snapshots, in order.
Replaced(at) == {Wal(n) : n \in {m \in Names("wal") : m < at}} \cup {Snap(n) : n \in {m \in Names("snap") : m # at /\ (m < at \/ At("stale"))}}
Drop ==
  /\ At("drop")
  /\ IF Replaced(next) # {} THEN (\E n \in Replaced(next) : Remove(n)) /\ UNCHANGED pc
     ELSE SyncDir({tail}) /\ Goto(IF Bug = "DeleteFirst" THEN "snapopen" ELSE "idle")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same

\* ---- Recovery ----

Tmps == {n \in DOMAIN live : n[1] \in {"wal.tmp", "snap.tmp"}}
Clean ==
  /\ At("down") /\ Tmps # {} /\ (\E n \in Tmps : Remove(n))
  /\ UNCHANGED prog /\ Same
Pick ==
  /\ At("down") /\ Tmps = {}
  /\ base' = LET ok == {n \in Names("snap") : SnapOk(n)} IN IF ok = {} THEN 1 ELSE Max(ok)
  /\ IF HalfMade /\ DropsHalfMade
     THEN /\ Remove(Wal(Max(Names("wal")))) /\ torn' = (Bug = "HalfMadeForgives")
     ELSE /\ UNCHANGED disk /\ torn' = TRUE
  /\ Goto("read")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, good, got>> /\ Same
Read ==
  /\ At("read") /\ UNCHANGED disk
  /\ LET r == Look IN
     IF ~r.ok \/ (Bug # "IgnoreNote" /\ r.lsn < note) THEN Goto("refused") /\ UNCHANGED <<next, good, got, tail, todo>>
     ELSE /\ next' = r.lsn /\ good' = r.good /\ got' = r.recs
          /\ Goto("early")
          /\ IF Names("wal") = {} THEN todo' = "stale" /\ UNCHANGED tail
             ELSE tail' = live[Wal(Max(Names("wal")))] /\ UNCHANGED todo
  /\ UNCHANGED <<batch, synced, acked, base, torn>> /\ Same

Last == Max(Names("wal"))
TailOpen ==
  /\ At("tailopen")
  /\ IF Bug = "TrustPageCache" /\ ~HalfMade THEN Cut(tail, good) /\ UNCHANGED tail /\ Goto("tailsync")
     ELSE Open(WalTmp(Last)) /\ tail' = InoOf(WalTmp(Last)) /\ Goto("tailwrite")
  /\ UNCHANGED <<todo, next, batch, synced, acked, base, torn, good, got>> /\ Same
TailWrite ==
  /\ At("tailwrite") /\ Write(tail, SubSeq(Parts(Last), 1, good)) /\ Goto("tailsync")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
TailSync ==
  /\ At("tailsync") /\ Sync(tail) /\ Goto(IF tail = live[Wal(Last)] THEN "stale" ELSE "tailname")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
TailName ==
  /\ At("tailname") /\ Rename(WalTmp(Last), Wal(Last), {tail}) /\ Goto("taildir")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
TailDir ==
  /\ At("taildir") /\ SyncDir({tail}) /\ Goto("stale")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same

StaleSegs == {Wal(n) : n \in {m \in Names("wal") : m < Max({1} \cup {s \in Names("wal") : s <= base})}}
StaleSnaps == {Snap(n) : n \in {m \in Names("snap") : m # base}}
\* `todo` is "stale-sync" once something has been removed, or "safe" once the snapshot has been
\* copied into place again. The rename that named it may be visible and yet lost, if its directory fsync failed
\* and only the process restarted.
\* If room is short, the files the snapshot replaces go before anything is copied. That is safe only if no
\* rename since the last boot can be visible and yet lost, so only if the queue has not run in this boot.
Early ==
  /\ At("early") /\ UNCHANGED disk
  /\ \/ Goto("record")
     \/ (ran = "old" \/ Bug = "TrustAnyBoot") /\ StaleSegs \cup StaleSnaps # {} /\ Goto("earlydrop")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
EarlyDrop ==
  /\ At("earlydrop")
  /\ IF StaleSegs \cup StaleSnaps # {} THEN (\E n \in StaleSegs \cup StaleSnaps : Remove(n)) /\ UNCHANGED pc
     ELSE SyncDir({tail}) /\ Goto("record")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
\* Written and synced before anything is created or renamed. If that fails the record is emptied instead.
Record ==
  /\ At("record") /\ UNCHANGED disk
  /\ ran' \in (IF Bug = "ForgetBoot" THEN {IF ran = "none" THEN "same" ELSE ran} ELSE {"same", "none"})
  /\ Goto(IF Names("wal") = {} THEN "create" ELSE "tailopen")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
StaleStep ==
  /\ At("stale")
  /\ IF StaleSegs \cup StaleSnaps # {}
     THEN IF base # 1 /\ todo \notin {"safe", "stale-sync"} /\ Bug # "TrustSnapshotName"
          THEN UNCHANGED <<disk, todo>> /\ Goto("copyopen")
          ELSE /\ \E n \in StaleSegs \cup StaleSnaps : Remove(n)
               /\ todo' = "stale-sync" /\ UNCHANGED pc
     ELSE /\ IF todo = "stale-sync" THEN SyncDir({tail}) ELSE UNCHANGED disk
          /\ todo' = "none" /\ Goto("note")
  /\ UNCHANGED <<tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
CopyOpen ==
  /\ At("copyopen") /\ Open(SnapTmp(base)) /\ Goto("copywrite")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
CopyWrite ==
  /\ At("copywrite") /\ Write(live[SnapTmp(base)], <<<<"S", base>>>>) /\ Goto("copysync")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
CopySync ==
  /\ At("copysync") /\ Sync(live[SnapTmp(base)]) /\ Goto("copyname")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
CopyName ==
  /\ At("copyname") /\ Rename(SnapTmp(base), Snap(base), {tail}) /\ Goto("copydir")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
CopyDir ==
  /\ At("copydir") /\ SyncDir({tail}) /\ todo' = "safe" /\ Goto("stale")
  /\ UNCHANGED <<tail, next, batch, synced, acked, base, torn, good, got>> /\ Same
\* The queue is open. Whatever it recovered can now be seen, so none of it may be lost later.
Opened ==
  /\ At("open") /\ synced' = next /\ acked' = next /\ got' = None /\ base' = 1 /\ torn' = TRUE /\ good' = 0
  /\ Goto("idle") /\ UNCHANGED <<disk, todo, tail, next, batch>> /\ UNCHANGED counts /\ cut' = FALSE /\ UNCHANGED <<note, noted>>

Move ==
  \/ Create \/ WriteHead \/ HeadSync \/ HeadDir \/ AppendBatch \/ SyncBatch \/ WriteNote
  \/ SnapOpen \/ SnapWrite \/ SnapSync \/ SnapName \/ SnapDir \/ Drop
  \/ Clean \/ Pick \/ Read \/ Early \/ EarlyDrop \/ TailOpen \/ TailWrite \/ TailSync \/ TailName \/ TailDir
  \/ StaleStep \/ CopyOpen \/ CopyWrite \/ CopySync \/ CopyName \/ CopyDir \/ Opened
Step == Record \/ (UNCHANGED ran /\ Move)

\* ---- What goes wrong ----

Calls == {"create", "head", "headsync", "headdir", "append", "sync", "snapopen", "snapwrite", "snapsync",
          "snapname", "snapdir", "drop", "down", "tailopen", "tailwrite", "tailsync", "tailname", "taildir",
          "stale", "copyopen", "copywrite", "copysync", "copyname", "copydir", "earlydrop", "record"}
Written == CASE pc = "head" -> <<<<"H", next>>>> [] pc = "append" -> BatchItems
             [] pc = "snapwrite" -> <<<<"S", next>>>> [] pc = "copywrite" -> <<<<"S", base>>>> [] pc = "tailwrite" -> SubSeq(Parts(Last), 1, good)
             [] OTHER -> <<>>
Target == IF pc \in {"snapwrite", "snapsync"} THEN live[SnapTmp(next)]
          ELSE IF pc \in {"copywrite", "copysync"} THEN live[SnapTmp(base)] ELSE tail
Writes == {"head", "append", "snapwrite", "tailwrite", "copywrite"}
\* A failed write leaves part of itself. A failed fsync may throw away what it was asked to keep, while
\* reads go on showing it. That holds for directories too.
Fail ==
  /\ pc \in Calls /\ faults < MaxFaults /\ faults' = faults + 1
  /\ \/ /\ pc \notin Writes /\ UNCHANGED disk
     \/ \E k \in 0..Len(Written) : \E x \in (IF k < Len(Written) THEN {<<>>, <<X>>} ELSE {<<>>}) :
          pc \in Writes /\ Write(Target, SubSeq(Written, 1, k) \o x)
     \/ /\ pc \in {"headsync", "sync", "snapsync", "tailsync", "copysync"}
        /\ files' = [files EXCEPT ![Target] = [@ EXCEPT !.pend = <<>>]] /\ UNCHANGED <<live, dur, dirops>>
     \/ /\ \/ pc \in {"headdir", "snapdir", "taildir", "copydir"}
           \/ At("drop") /\ Replaced(next) = {}
           \/ At("earlydrop") /\ StaleSegs \cup StaleSnaps = {}
           \/ At("stale") /\ StaleSegs \cup StaleSnaps = {} /\ todo = "stale-sync"
        /\ dirops' = <<>> /\ UNCHANGED <<live, dur, files>>
  /\ IF Bug = "RetryFailedSync" /\ pc = "sync" THEN UNCHANGED pc ELSE Goto("failed")
  /\ UNCHANGED <<todo, tail, next, batch, synced, acked, base, torn, good, got, crashes, compactions, rots, side>>

NoteLost == \E n \in noted \cup {0} : note' = n /\ noted' = {n} \ {0} /\ UNCHANGED cut
Forget ==
  /\ Goto("down") /\ todo' = "none" /\ tail' = 0 /\ next' = 1 /\ batch' = 0 /\ synced' = 1
  /\ base' = 1 /\ torn' = TRUE /\ good' = 0 /\ got' = None /\ UNCHANGED acked
  /\ crashes' = crashes + 1 /\ UNCHANGED <<faults, compactions, rots>>
Fresh == files = <<>> /\ At("down")

PowerLossTo(keep, content) ==
  LET n == ApplyDirs(dur, dirops, keep)
  IN /\ live' = n /\ dur' = n /\ dirops' = <<>>
     /\ files' = [i \in Range(n) |-> [cache |-> content[i], stable |-> content[i], pend |-> <<>>]]
PowerLoss ==
  /\ crashes < MaxCrashes /\ ~Fresh
  /\ \E keep \in SUBSET (1..Len(dirops)) :
       LET n == ApplyDirs(dur, dirops, keep)
           dirty == {i \in Range(n) : files[i].pend # <<>>}
       IN \E c \in [dirty -> UNION {Torn(files[i]) : i \in dirty}] :
            /\ \A i \in dirty : c[i] \in Torn(files[i])
            /\ PowerLossTo(keep, [i \in Range(n) |-> IF i \in dirty THEN c[i] ELSE files[i].stable])
  /\ Forget /\ NoteLost
\* Only the process dies. The page cache, and its opinion of what is clean, lives on.
Kill ==
  /\ crashes < MaxCrashes /\ ~Fresh
  /\ files' = Prune(files, live, dur, {d.ino : d \in Range(dirops)}) /\ UNCHANGED <<live, dur, dirops>> /\ Forget /\ UNCHANGED side

\* Acknowledged data decays while the queue is down. Damage inside the log leaves a good batch after it.
LastMark(s) == Max({0} \cup {k \in 1..Len(s) : s[k][1] = "M"})
Newest(n) == n[1] = "wal" /\ n[2] = Max(Names("wal"))
Spoil(n, s) == files' = [files EXCEPT ![live[n]] = [@ EXCEPT !.stable = s, !.cache = s]]
Rot ==
  /\ At("down") /\ rots < MaxRot /\ live = dur /\ dirops = <<>> /\ rots' = rots + 1
  /\ \E n \in DOMAIN live : n[1] \in {"wal", "snap"} /\
       LET s == files[live[n]].stable IN
       /\ files[live[n]].pend = <<>>
       /\ \/ \E k \in 1..Len(s) :
               /\ Newest(n) => k < LastMark(s)
               /\ Newest(n) /\ k = 1 => FALSE
               /\ Spoil(n, [s EXCEPT ![k] = X]) /\ UNCHANGED cut
          \* Damage from item k to the end of the newest segment, or the file cut short there. Nothing in
          \* the log tells it from an unfinished write. Only the note can.
          \/ \E k \in 2..Len(s) : \E t \in {<<>>, <<X>>} :
               /\ Newest(n) /\ Spoil(n, SubSeq(s, 1, k - 1) \o t) /\ cut' = TRUE
  /\ UNCHANGED <<live, dur, dirops, prog, crashes, faults, compactions, note, noted>>

Next ==
  \/ Step
  \/ UNCHANGED ran /\ ((\E k \in 1..MaxBatch : Begin(k, At("idle") /\ MustRoll(k))) \/ BeginCompact \/ Answer \/ Fail \/ Kill \/ Rot)
  \/ PowerLoss /\ ran' = (IF ran = "same" THEN "old" ELSE ran)
Spec == Init /\ [][Next]_vars /\ WF_vars(Step) /\ WF_vars(UNCHANGED ran /\ Answer)

---------------------------------------------------------------------------
(* What must hold. *)

\* Recovery finds an unbroken run of records from the first, including every acknowledged one. Damage that
\* reaches the end of the log may cost those the note does not cover, and no others.
NothingLost == got # None => got = 1..(next - 1) /\ (acked <= next \/ (cut /\ note <= next))
\* Nothing is acknowledged before it would survive.
Survives == UNION {{r[2] : r \in {x \in Range(files[i].stable) : x[1] = "R"}} \cup
                   UNION {1..(r[2] - 1) : r \in {x \in Range(files[i].stable) : x[1] = "S"}} : i \in Range(dur)}
AckedIsDurable == (pc \notin {"down", "refused", "read"} /\ rots = 0) => 1..(acked - 1) \subseteq Survives
\* The note never promises what the disk does not hold, whichever version of it survives.
NoteIsTrue == (pc \notin {"down", "refused", "read"} /\ rots = 0) => \A n \in noted \cup {note} : n = 0 \/ 1..(n - 1) \subseteq Survives
\* Only damage stops the queue from opening.
RefusesOnlyDamage == At("refused") => rots > 0
\* Two segments never share a name.
TailIsOneSegment == At("idle") => \A k \in 2..Len(files[tail].cache) : files[tail].cache[k][1] \in {"M", "R"}

RecoveryEnds == At("down") ~> (pc \in {"idle", "failed", "refused"})
WritesEnd == At("append") ~> (pc \in {"idle", "failed", "down"})
CompactionEnds == At("snapopen") ~> (pc \in {"idle", "failed", "down"})
=============================================================================
