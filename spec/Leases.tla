------------------------------- MODULE Leases -------------------------------
(* What the queue promises about jobs: leases, attempts, retries, keys, and what a crash does to them.
   Follows src/core/machine.blood and src/core/state.blood, with the log as they see it.

   `mem` is the state in memory. `log` is what replaying the durable records gives, before recovery
   ends the leases, so a job whose lease a crash cut off still looks leased there. `pend` holds the
   records not yet durable and `ans` the answers withheld until they are. Storage.tla and
   GroupCommit.tla justify treating a commit here as one step.

   Times are distances from now. A lease has `left` on the monotonic clock. A waiting job has `wait`
   on the wall clock, which can jump. *)
EXTENDS Integers, Sequences, FiniteSets

CONSTANTS
  Jobs,          \* 1..n, the ids jobs get, in order
  Queues, Keys,  \* key 0 is no key
  MaxAttempts, MaxRevives, LeaseTimes, Delays, Jumps,
  MaxCrashes, MaxPend, MaxTries,
  CanExtend,     \* a worker that extends for ever keeps its job for ever, so liveness needs FALSE
  Floor,         \* how far into the past `wait` is tracked; 0 keeps the model finite
  Bug

VARIABLES
  mem, log, pend, ans,
  issued,     \* job -> the highest attempt any worker has been given
  mine,       \* job -> how long its latest worker may believe in its lease
  known,      \* jobs whose enqueue was acknowledged
  ending,     \* jobs somebody has asked to finish or delete
  ended,      \* jobs whose ack or delete was acknowledged
  broken,     \* rules broken by an answer or a record
  crashes, revives, jumps

vars == <<mem, log, pend, ans, issued, mine, known, ending, ended, broken, crashes, revives, jumps>>

Blank == [phase |-> "new", q |-> 0, key |-> 0, attempt |-> 0, max |-> 0, wait |-> 0, left |-> 0]
Exists(s, j) == s[j].phase \in {"ready", "leased", "dead"}
Max(a, b) == IF a > b THEN a ELSE b
MaxOf(S) == CHOOSE x \in S : \A y \in S : y <= x

---------------------------------------------------------------------------
(* Records, and what each does to a state. *)

Valid(s, r) ==
  LET j == s[r.id] IN
  CASE r.t = "enqueue" -> j.phase = "new" /\ r.max > 0 /\ (r.key = 0 \/ \A k \in Jobs : ~(Exists(s, k) /\ s[k].q = r.q /\ s[k].key = r.key))
    [] r.t = "lease"  -> j.phase \in {"ready", "leased"} /\ r.attempt = j.attempt + 1 /\ r.attempt <= j.max
    [] r.t \in {"ack", "nack", "dead"} -> j.phase = "leased" /\ j.attempt = r.attempt
    \* A crash during the last attempt kills a job without a record, so here it may look leased.
    [] r.t = "revive" -> j.phase = "dead" \/ (Bug # "ReviveNeedsDead" /\ j.phase = "leased" /\ j.attempt >= j.max)
    [] r.t = "drop"   -> Exists(s, r.id) /\ j.attempt = r.attempt

Apply(s, r) ==
  IF r.t = "enqueue" THEN [s EXCEPT ![r.id] = [phase |-> "ready", q |-> r.q, key |-> r.key, attempt |-> 0, max |-> r.max, wait |-> r.wait, left |-> 0]]
  ELSE [s EXCEPT ![r.id] =
    CASE r.t = "lease"  -> [@ EXCEPT !.phase = "leased", !.attempt = r.attempt, !.left = r.left]
      [] r.t = "ack"    -> [Blank EXCEPT !.phase = "gone"]
      [] r.t = "drop"   -> [Blank EXCEPT !.phase = "gone"]
      [] r.t = "nack"   -> [@ EXCEPT !.phase = "ready", !.wait = r.wait, !.left = 0]
      [] r.t = "dead"   -> [@ EXCEPT !.phase = "dead", !.left = 0]
      [] r.t = "revive" -> [@ EXCEPT !.phase = "ready", !.max = @ + 0, !.wait = r.wait, !.left = 0]]

\* Revive also raises the limit to the attempts used so far plus the new ones.
Do(s, r) == IF r.t = "revive" THEN [Apply(s, r) EXCEPT ![r.id].max = s[r.id].attempt + r.more] ELSE Apply(s, r)

RECURSIVE Replay(_, _)
Replay(s, rs) == IF rs = <<>> THEN s ELSE Replay(Do(s, Head(rs)), Tail(rs))
RECURSIVE Accepts(_, _)
Accepts(s, rs) == rs = <<>> \/ (Valid(s, Head(rs)) /\ Accepts(Do(s, Head(rs)), Tail(rs)))

\* What a restart does: every lease ends, and a job on its last attempt is dead.
EndLeases(s) == [j \in Jobs |->
  IF s[j].phase # "leased" THEN s[j]
  ELSE [s[j] EXCEPT !.left = 0, !.phase = IF s[j].attempt >= s[j].max /\ Bug # "IgnoreLimitOnCrash" THEN "dead" ELSE "ready"]]

---------------------------------------------------------------------------

Init ==
  /\ mem = [j \in Jobs |-> Blank] /\ log = mem /\ pend = <<>> /\ ans = <<>>
  /\ issued = [j \in Jobs |-> 0] /\ mine = [j \in Jobs |-> 0]
  /\ known = {} /\ ending = {} /\ ended = {} /\ broken = {} /\ crashes = 0 /\ revives = 0 /\ jumps = 0

Logged(rs) == IF Bug = "NoLeaseRecords" THEN SelectSeq(rs, LAMBDA r : r.t # "lease") ELSE rs

\* Applies records to memory, stages them, and withholds answer `a` until they are durable.
Emit(rs, a) ==
  /\ mem' = Replay(mem, rs)
  /\ pend' = pend \o Logged(rs)
  \* Whoever ends a lease no longer believes in it, even if its answer is still on the way.
  /\ LET over == {rs[i].id : i \in {x \in DOMAIN rs : rs[x].t \in {"ack", "nack", "dead"}}}
         left == [i \in DOMAIN ans |-> IF ans[i].t = "lease" THEN [ans[i] EXCEPT !.good = @ \ over] ELSE ans[i]]
     IN ans' = IF a = <<>> THEN left ELSE Append(left, a[1])
  /\ broken' = broken \cup (IF Accepts(mem, rs) THEN {} ELSE {"record"})
  /\ UNCHANGED log

Expired == {j \in Jobs : mem[j].phase = "leased" /\ mem[j].left <= 0}
\* Every operation first ends the leases that have run out, so the others need this to have happened.
Swept == Expired = {} \/ Bug = "NoExpiry"
Release(j, d) == IF mem[j].attempt >= mem[j].max THEN [t |-> "dead", id |-> j, attempt |-> mem[j].attempt]
                 ELSE [t |-> "nack", id |-> j, attempt |-> mem[j].attempt, wait |-> d]

RECURSIVE InOrder(_)
InOrder(S) == IF S = {} THEN <<>> ELSE LET m == CHOOSE x \in S : \A y \in S : x <= y IN <<m>> \o InOrder(S \ {m})

SweepWith(delay) ==
  /\ Expired # {} /\ Bug # "NoExpiry"
  /\ LET js == InOrder(Expired) IN Emit([i \in 1..Len(js) |-> Release(js[i], delay[js[i]])], <<>>)
  /\ UNCHANGED <<issued, mine, known, ending, ended, crashes, revives, jumps>>

Keyed(q, key) == {j \in Jobs : Exists(mem, j) /\ mem[j].q = q /\ mem[j].key = key}
NextId == MaxOf({0} \cup {j \in Jobs : mem[j].phase # "new"}) + 1

\* A repeated key answers with the job that has it, and waits for that job to be durable too.
Enqueue(q, key, limit, wait) ==
  /\ IF key # 0 /\ Keyed(q, key) # {} /\ Bug # "IgnoreKeys"
     THEN LET j == CHOOSE j \in Keyed(q, key) : TRUE IN
          IF Bug = "AnswerRepeatEarly" THEN known' = known \cup {j} /\ UNCHANGED <<mem, log, pend, ans, broken>>
          ELSE Emit(<<>>, <<[t |-> "enqueue", id |-> j, n |-> Len(pend)]>>) /\ UNCHANGED known
     ELSE /\ NextId \in Jobs
          /\ Emit(<<[t |-> "enqueue", id |-> NextId, q |-> q, key |-> key, max |-> limit, wait |-> wait]>>,
                  <<[t |-> "enqueue", id |-> NextId, n |-> Len(pend) + 1]>>)
          /\ UNCHANGED known
  /\ UNCHANGED <<issued, mine, ending, ended, crashes, revives, jumps>>

Due(s, q) == {j \in Jobs : s[j].phase = "ready" /\ s[j].q = q /\ s[j].wait <= 0}
First(s, q) == CHOOSE j \in Due(s, q) : \A k \in Due(s, q) : s[j].wait < s[k].wait \/ (s[j].wait = s[k].wait /\ j <= k)

\* Up to n due jobs, earliest first and then by id.
RECURSIVE Grant(_, _, _, _)
Grant(s, q, n, for) ==
  IF n = 0 \/ Due(s, q) = {} THEN <<>>
  ELSE LET j == First(s, q)
           r == [t |-> "lease", id |-> j, attempt |-> s[j].attempt + 1, left |-> for]
       IN <<r>> \o Grant(Do(s, r), q, n - 1, for)

Tokens(rs) == [i \in 1..Len(rs) |-> [id |-> rs[i].id, attempt |-> rs[i].attempt]]
Lease(q, n, for) ==
  /\ Swept
  /\ LET rs == Grant(mem, q, n, for) IN
     Emit(rs, <<[t |-> "lease", got |-> Tokens(rs), good |-> {rs[i].id : i \in DOMAIN rs}, for |-> for, n |-> Len(pend) + Len(Logged(rs))]>>)
  /\ UNCHANGED <<issued, mine, known, ending, ended, crashes, revives, jumps>>

Holds(j, a) == mem[j].phase = "leased" /\ mem[j].attempt = a
\* A worker may present any attempt it was ever given, however old.
Ack(j, a) ==
  /\ Swept
  /\ \/ Holds(j, a) /\ Emit(<<[t |-> "ack", id |-> j, attempt |-> a]>>, <<[t |-> "done", id |-> j, n |-> Len(pend) + 1]>>)
     \/ Bug = "AcceptStaleAck" /\ ~Holds(j, a) /\ Exists(mem, j) /\ Emit(<<>>, <<[t |-> "done", id |-> j, n |-> Len(pend)]>>)
  /\ ending' = ending \cup {j} /\ mine' = [mine EXCEPT ![j] = 0]
  /\ UNCHANGED <<issued, known, ended, crashes, revives, jumps>>
Nack(j, a, d) ==
  /\ Swept /\ Holds(j, a) /\ Emit(<<Release(j, d)>>, <<[t |-> "ok", id |-> j, n |-> Len(pend) + 1]>>)
  /\ mine' = [mine EXCEPT ![j] = 0]
  /\ UNCHANGED <<issued, known, ending, ended, crashes, revives, jumps>>
\* Never logged, like every deadline.
Extend(j, a, by) ==
  /\ Swept /\ Holds(j, a) /\ mem' = [mem EXCEPT ![j].left = @ + by]
  /\ ans' = Append(ans, [t |-> "extend", id |-> j, attempt |-> a, by |-> by, n |-> Len(pend)])
  /\ UNCHANGED <<log, pend, broken, issued, mine, known, ending, ended, crashes, revives, jumps>>
Revive(j, more) ==
  /\ Swept /\ mem[j].phase = "dead"
  /\ Emit(<<[t |-> "revive", id |-> j, more |-> more, wait |-> 0]>>, <<[t |-> "ok", id |-> j, n |-> Len(pend) + 1]>>)
  /\ revives' = revives + 1
  /\ UNCHANGED <<issued, mine, known, ending, ended, crashes, jumps>>
Drop(j) ==
  /\ Swept /\ mem[j].phase \in {"ready", "dead"}
  /\ Emit(<<[t |-> "drop", id |-> j, attempt |-> mem[j].attempt]>>, <<[t |-> "done", id |-> j, n |-> Len(pend) + 1]>>)
  /\ ending' = ending \cup {j}
  /\ UNCHANGED <<issued, mine, known, ended, crashes, revives, jumps>>

\* ---- Becoming durable ----

\* The attempts of job j in a lease answer.
Given(a, j) == {a.got[i].attempt : i \in {k \in DOMAIN a.got : a.got[k].id = j}}
\* One answer reaches its caller. `w` carries the history kept about callers.
Tell(w, a) ==
  CASE a.t = "enqueue" -> [w EXCEPT !.known = @ \cup {a.id}]
    [] a.t = "done"    -> [w EXCEPT !.ended = @ \cup {a.id}]
    [] a.t = "extend"  -> IF w.issued[a.id] = a.attempt /\ w.mine[a.id] > 0 THEN [w EXCEPT !.mine[a.id] = @ + a.by] ELSE w
    [] a.t = "lease"   -> [w EXCEPT
         !.issued = [j \in Jobs |-> IF Given(a, j) = {} THEN @[j] ELSE MaxOf(Given(a, j))],
         !.mine = [j \in Jobs |-> IF j \in a.good THEN a.for ELSE @[j]],
         !.broken = @ \cup {b \in {"token", "shared", "limit"} : \E i \in DOMAIN a.got :
            LET g == a.got[i] IN
            CASE b = "token"  -> g.attempt <= w.issued[g.id]
              [] b = "shared" -> w.mine[g.id] > 0
              [] b = "limit"  -> g.attempt > MaxTries}]
    [] OTHER -> w
RECURSIVE TellAll(_, _)
TellAll(w, as) == IF as = <<>> THEN w ELSE TellAll(Tell(w, Head(as)), Tail(as))

Commit ==
  /\ pend # <<>> \/ ans # <<>>
  /\ log' = Replay(log, pend) /\ pend' = <<>> /\ ans' = <<>>
  /\ LET w == TellAll([known |-> known, ended |-> ended, issued |-> issued, mine |-> mine,
                       broken |-> broken \cup (IF Accepts(log, pend) THEN {} ELSE {"replay"})], ans)
     IN known' = w.known /\ ended' = w.ended /\ issued' = w.issued /\ mine' = w.mine /\ broken' = w.broken
  /\ UNCHANGED <<mem, ending, crashes, revives, jumps>>

\* A snapshot stores the state in memory, leases and all, in place of the records that led to it.
Compact ==
  /\ pend = <<>> /\ ans = <<>> /\ log' = mem
  /\ UNCHANGED <<mem, pend, ans, issued, mine, known, ending, ended, broken, crashes, revives, jumps>>

\* The process stops with the first n pending records on disk. Nobody hears the withheld answers.
Crash(n) ==
  /\ LET keep == SubSeq(pend, 1, n) IN
     /\ broken' = broken \cup (IF Accepts(log, keep) THEN {} ELSE {"replay"})
     /\ log' = Replay(log, keep) /\ mem' = EndLeases(log')
  /\ pend' = <<>> /\ ans' = <<>> /\ mine' = [j \in Jobs |-> 0] /\ crashes' = crashes + 1
  /\ UNCHANGED <<issued, known, ending, ended, revives, jumps>>

\* ---- Time ----

Later(s, mono, wall) == [j \in Jobs |-> IF s[j].phase \in {"new", "gone"} THEN s[j] ELSE [s[j] EXCEPT
   !.left = Max(@ - (IF Bug = "WallClockLeases" THEN wall ELSE mono), 0), !.wait = Max(@ - wall, Floor)]]
LaterRec(r, wall) == IF r.t \in {"enqueue", "nack", "revive"} THEN [r EXCEPT !.wait = Max(@ - wall, Floor)] ELSE r
\* Lease times in pending records don't matter: recovery ends every lease.
Pass(mono, wall) ==
  /\ mem' = Later(mem, mono, wall) /\ log' = Later(log, 0, wall)
  /\ pend' = [i \in DOMAIN pend |-> LaterRec(pend[i], wall)]
  \* A lease not yet answered runs down too, so its worker gets what is left of it.
  /\ ans' = [i \in DOMAIN ans |-> IF ans[i].t = "lease" THEN [ans[i] EXCEPT !.for = Max(@ - mono, 0)] ELSE ans[i]]
  /\ mine' = [j \in Jobs |-> Max(mine[j] - mono, 0)]
  /\ UNCHANGED <<issued, known, ending, ended, broken, crashes, revives>>

Tick == /\ \E j \in Jobs : mem[j].left > 0 \/ mem[j].wait > 0 \/ mine[j] > 0
        /\ Pass(1, 1) /\ UNCHANGED jumps
Jump == \E d \in Jumps : jumps = 0 /\ Pass(0, d) /\ jumps' = 1

Room == Len(pend) < MaxPend /\ Len(ans) < MaxPend
Ask ==
  \/ \E q \in Queues, k \in Keys, d \in Delays : Enqueue(q, k, MaxAttempts, d)
  \/ \E j \in Jobs : \E a \in 1..issued[j] :
       Ack(j, a) \/ (\E d \in Delays : Nack(j, a, d)) \/ (CanExtend /\ mem[j].left <= 1 /\ Extend(j, a, 1))
  \/ \E j \in Jobs : (revives < MaxRevives /\ Revive(j, 1)) \/ Drop(j)
Take == Room /\ \E q \in Queues, t \in LeaseTimes : Due(mem, q) # {} /\ Lease(q, 1, t)
Sweep == \E d \in Delays : SweepWith([j \in Jobs |-> d])
Next == (Room /\ Ask) \/ Take \/ Sweep \/ Commit \/ Compact \/ Tick \/ Jump
        \/ (crashes < MaxCrashes /\ \E n \in 0..Len(pend) : Crash(n))

\* Workers need not ever finish a job, or behave. They only have to keep asking for more.
Spec == Init /\ [][Next]_vars /\ WF_vars(Commit) /\ WF_vars(Tick) /\ WF_vars(Sweep) /\ SF_vars(Take)

---------------------------------------------------------------------------

\* Every record follows from the state it meets, in memory and when the log is replayed.
RecordsFit == broken \cap {"record", "replay"} = {}
\* No attempt number is given out twice, and nobody is given a job while another lease on it is good.
TokensUnique == "token" \notin broken
Exclusive == "shared" \notin broken
AttemptsBounded == "limit" \notin broken /\ \A j \in Jobs : mem[j].attempt <= mem[j].max
\* An acknowledged job exists until somebody asks for its end, and never again once that is acknowledged.
NothingLost == \A j \in known \ ending : Exists(mem, j)
NothingReturns == \A j \in ended : mem[j].phase = "gone" /\ log[j].phase = "gone"
KeysUnique == \A s \in {mem, log} : \A j, k \in Jobs :
  (j # k /\ Exists(s, j) /\ Exists(s, k) /\ s[j].q = s[k].q /\ s[j].key # 0) => s[j].key # s[k].key

\* With workers that keep asking, every job in the queue ends: finished, deleted or dead.
EveryJobEnds == \A j \in Jobs : (mem[j].phase \in {"ready", "leased"}) ~> (mem[j].phase \in {"new", "gone", "dead"})
=============================================================================
