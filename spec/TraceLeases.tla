---------------------------- MODULE TraceLeases ----------------------------
(* Checks that every answer the real queue gave, every record it wrote and every state it recovered is
   one Leases.tla allows. Times are ranks: trace.py numbers the distinct instants of a trace in order,
   which keeps every comparison the specification makes. *)
EXTENDS Leases, TraceData, TLC

FarPast == -1000000

VARIABLES k, i
Trace == Traces[k]
E == Trace[i]
tvars == <<vars, k, i>>

WaitOf(j) == IF j \in DOMAIN E.waits THEN E.waits[j] ELSE 0
Quiet == UNCHANGED vars
Sizes == Len(pend') = E.pend

Kept == {E.kept[x] : x \in DOMAIN E.kept}
\* What a request that changes nothing more may find.
AckedBy(j, a) == mem[j].phase = "done" /\ mem[j].attempt = a
GivenBack(j, a) == mem[j].phase \in {"ready", "dead"} /\ mem[j].attempt = a
\* A request to retry that does not say which attempt it saw means the one there is.
Seen == IF E.seen = -1 THEN mem[E.id].attempt ELSE E.seen
MovedOn(j, seen) == mem[j].attempt > seen \/ (mem[j].attempt = seen /\ mem[j].phase = "ready")

Op ==
  /\ E.e = "op" /\ i' = i + 1 /\ (E.op = "enqueue" \/ Expired = {})
  /\ CASE E.op = "enqueue" -> (Enqueue(E.q, E.key, E.max, E.wait) \/ EnqueueAnew(E.q, E.key, E.max, E.wait)) /\ ans'[Len(ans')].id = E.got
       [] E.op = "lease"  -> Lease(E.q, E.max, E.for) /\ ans'[Len(ans')].got = E.got
       [] E.op = "ack"    -> IF E.ok THEN Ack(E.id, E.attempt, (Finished \cup {E.id}) \ Kept) ELSE ~Holds(E.id, E.attempt) /\ ~AckedBy(E.id, E.attempt) /\ Quiet
       [] E.op = "nack"   -> IF E.ok THEN Nack(E.id, E.attempt, WaitOf(E.id)) ELSE ~Holds(E.id, E.attempt) /\ ~GivenBack(E.id, E.attempt) /\ Quiet
       [] E.op = "extend" -> IF E.ok THEN Extend(E.id, E.attempt, E.by) ELSE ~Holds(E.id, E.attempt) /\ Quiet
       [] E.op = "revive" -> IF E.ok THEN (E.seen = -1 => mem[E.id].phase = "dead") /\ Revive(E.id, E.more, Seen)
                            ELSE ~(mem[E.id].phase = "dead" /\ mem[E.id].attempt = Seen) /\ (E.seen = -1 \/ ~MovedOn(E.id, Seen)) /\ Quiet
       [] E.op = "drop"   -> IF E.ok THEN Drop(E.id) ELSE mem[E.id].phase \notin {"ready", "dead"} /\ Quiet
       [] E.op = "sweep"  -> Quiet
  /\ Sizes /\ \A j \in Jobs : (mem'[j].phase = "done") = (j \in Kept)
\* The sweep that starts an operation.
First2 == E.e = "op" /\ E.op # "enqueue" /\ i' = i /\ SweepWith([j \in Jobs |-> WaitOf(j)])
Time == E.e = "pass" /\ i' = i + 1 /\ Pass(E.mono, E.wall) /\ UNCHANGED jumps

\* A batch reached the disk. Its records, decoded from the bytes, are the ones this expected.
Short(r) == <<r.t, r.id, IF r.t \in {"enqueue", "revive"} THEN 0 ELSE r.attempt>>
Synced ==
  /\ E.e = "commit" /\ i' = i + 1 /\ E.recs = [x \in DOMAIN pend |-> Short(pend[x])]
  /\ IF pend = <<>> /\ ans = <<>> THEN Quiet ELSE Commit
Snapshot == E.e = "snapshot" /\ i' = i + 1 /\ (IF pend = <<>> /\ ans = <<>> THEN Compact ELSE Quiet)

Same(j, r) ==
  IF j \notin DOMAIN r THEN mem'[j].phase \in {"new", "gone"}
  ELSE /\ mem'[j].phase = r[j].phase /\ mem'[j].attempt = r[j].attempt /\ mem'[j].max = r[j].max
       /\ mem'[j].key = r[j].key /\ (r[j].phase # "done" => mem'[j].q = r[j].q)
Stopped == E.e = "crash" /\ i' = i + 1 /\ E.keep <= Len(pend) /\ Crash(E.keep) /\ \A j \in Jobs : Same(j, E.jobs)

TraceInit == Init /\ k \in DOMAIN Traces /\ i = 1
TraceNext == i <= Len(Trace) /\ UNCHANGED k /\ (Op \/ First2 \/ Time \/ Synced \/ Snapshot \/ Stopped) /\ PrintT(<<"AT", k, i'>>)
TraceSpec == TraceInit /\ [][TraceNext]_tvars
=============================================================================
