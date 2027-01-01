------------------------------- MODULE Space -------------------------------
(* Room on the disk: `needed`, `tight_log` and the compaction rule in src/queue.blood, with BUGS.md #4.
   Sizes are in small units. The claim is that jobs already accepted can be leased, retried and
   finished for ever, across restarts, without the disk filling. *)
EXTENDS Integers

CONSTANTS
  Cap,       \* the disk
  Job,       \* a job: its record, and its share of a snapshot
  Rec,       \* a lease or nack record; less than half a job
  Mark,      \* a batch marker and a segment header
  Reserve, Seg, Ratio,
  Filler,    \* space something else on the disk may take or free
  Bug

VARIABLES live, wal, snap, tail, other, full, badcompact
vars == <<live, wal, snap, tail, other, full, badcompact>>

Max(a, b) == IF a > b THEN a ELSE b
Min(a, b) == IF a < b THEN a ELSE b
Less(a, b) == Max(a - b, 0)
Free == Cap - other - wal - snap

TightLog == live + Reserve \div 2
Needed(more) ==
  LET l == live + more
      g == TightLog + more
  IN IF Bug = "ForgetLogGrowth" THEN tail + l + 3 * (more + Mark) + Reserve ELSE
     Less(g, wal) + l + Less(l, snap) + l \div 2
     + Max(Max(tail, Min(Seg, g)), IF Bug = "ForgetSnapshotCopy" THEN 0 ELSE Max(l, snap)) + 4 * (more + Mark) + Reserve

Init == live = 0 /\ wal = Mark /\ snap = 0 /\ tail = Mark /\ other = 0 /\ full = FALSE /\ badcompact = FALSE

\* One commit of `bytes` of records, leaving `l` live. It may roll the segment, and compacts when the
\* log is long or space is short. Every moment of it must fit.
Commit(bytes, l) ==
  LET batch == bytes + Mark
      roll == tail > Mark /\ tail + bytes > Seg
      w == wal + batch + (IF roll THEN Mark ELSE 0)
      t == IF roll THEN Mark + batch ELSE tail + batch
      tight == Bug \notin {"NoReserve", "ForgetLogGrowth"} /\ Free < Needed(0) /\ wal + batch > TightLog
      fits == Bug \in {"NoReserve", "CompactAnyway"} \/ Free >= l + 2 * bytes + Reserve \div 4
      compact == fits /\ (tight \/ wal + bytes > Max(Job, Ratio * l))
      peak == w + snap + (IF compact THEN Mark + l ELSE 0)
  IN /\ live' = l
     /\ full' = (full \/ w + snap > Cap - other)
     /\ badcompact' = (badcompact \/ (compact /\ w + snap <= Cap - other /\ peak > Cap - other))
     /\ IF compact THEN wal' = Mark /\ tail' = Mark /\ snap' = l ELSE wal' = w /\ tail' = t /\ UNCHANGED snap
     /\ UNCHANGED other

Enqueue ==
  /\ Bug = "NoReserve" \/ Free >= Needed(Job)
  /\ Commit(Job, live + Job)
\* From one job's record to every lease running out at once.
Work == \E n \in {k \in {1, live \div Job} : k > 0 /\ live > 0} : Commit(n * Rec, live)
Finish == live > 0 /\ Commit(Rec, live - Job)
\* Recovery copies the last segment, and the snapshot if the crash left older files beside it.
Restart ==
  /\ full' = (full \/ Free < tail \/ Free < snap)
  /\ UNCHANGED <<live, wal, snap, tail, other, badcompact>>
\* Somebody else may take space, but only what the queue has not asked to keep, or the promise is void.
Squeeze ==
  /\ \E n \in 0..Filler : other' = n /\ (n > other => Cap - n - wal - snap >= (IF Bug = "CompactAnyway" THEN 0 ELSE Needed(0)))
  /\ UNCHANGED <<live, wal, snap, tail, full, badcompact>>

Next == Enqueue \/ Work \/ Finish \/ Restart \/ Squeeze
Spec == Init /\ [][Next]_vars

NeverFills == ~full
CompactionFits == ~badcompact
=============================================================================
