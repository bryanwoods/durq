---------------------------- MODULE GroupCommit ----------------------------
(* How concurrent callers share fsyncs: `Queue.wait`, `lead` and `commit_held` in src/queue.blood,
   with disk failures, crashes and recovery. Each critical section under the state lock is one step,
   and so is each disk call.

   Every caller makes requests for ever, so a caller can be starved by newcomers. To keep that finite,
   positions in the log are counted from the last record known to be durable: with `Relative`, each
   commit moves the origin. Traces of the real code use absolute positions instead. *)
EXTENDS Integers, FiniteSets

CONSTANTS Callers, MaxFaults, MaxCrashes, MaxOutside, Relative, Bug

VARIABLES
  at,       \* caller -> where it is
  lsn,      \* caller -> the record it waits for
  staged,   \* records accepted in memory
  taken,    \* records in the batches handed to the disk so far
  durable,  \* the queue believes records up to here are durable
  cache,    \* records a read of the file would show
  stable,   \* records that would survive power loss
  clean,    \* records the page cache thinks it need not write again
  acked,    \* the last record acknowledged or shown to anybody
  outside,  \* a commit by somebody who does not lead, by `Queue.compact` or `Queue.commit`: "no", "writes" or "wrote"
  outsides, \* how often that has happened
  heir,     \* the caller woken to lead next, until it has looked. A set of one, or Nobody
  leading, failed, up, faults, crashes

vars == <<at, lsn, staged, taken, durable, cache, stable, clean, acked, leading, failed, up, faults, crashes, outside, outsides, heir>>
log == <<staged, taken, durable, cache, stable, clean, acked>>
turn == <<outside, outsides, heir>>
Nobody == {}

Init ==
  /\ at = [c \in Callers |-> "out"] /\ lsn = [c \in Callers |-> 0]
  /\ staged = 0 /\ taken = 0 /\ durable = 0 /\ cache = 0 /\ stable = 0 /\ clean = 0 /\ acked = 0
  /\ leading = FALSE /\ failed = FALSE /\ up = TRUE /\ faults = 0 /\ crashes = 0
  /\ outside = "no" /\ outsides = 0 /\ heir = Nobody

Max(a, b) == IF a > b THEN a ELSE b
Waiting == {"staged", "parked", "blocked", "woken", "leads", "writes", "syncs", "synced", "wrote"}

\* submit_*: the request is judged and its record staged. The lock is held, no I/O happens.
Submit(c) ==
  /\ up /\ ~failed /\ at[c] = "out"
  /\ staged' = staged + 1 /\ lsn' = [lsn EXCEPT ![c] = staged + 1] /\ at' = [at EXCEPT ![c] = "staged"]
  /\ UNCHANGED <<taken, durable, cache, stable, clean, acked, leading, failed, up, faults, crashes, turn>>

\* A read, or a request refused for what the state is. It adds nothing, but its answer shows everything
\* staged so far, so it waits for that.
Look(c) ==
  /\ up /\ ~failed /\ at[c] = "out" /\ staged > durable
  /\ IF Bug = "ReadAhead" THEN acked' = staged /\ UNCHANGED <<at, lsn>>
     ELSE lsn' = [lsn EXCEPT ![c] = staged] /\ at' = [at EXCEPT ![c] = "staged"] /\ UNCHANGED acked
  /\ UNCHANGED <<staged, taken, durable, cache, stable, clean, leading, failed, up, faults, crashes, turn>>

\* Who is woken when `c` stops: everyone settled, and one more to lead next.
Parked == {k \in Callers : at[k] = "parked"}
Settled == {k \in Parked : lsn[k] <= durable \/ (failed /\ Bug # "FailureWakesNobody")}
Heirs == IF Parked = Settled \/ Bug = "NoHeir" \/ (failed /\ Bug = "FailureWakesNobody") THEN {Nobody} ELSE {{k} : k \in Parked \ Settled}
Wake(c, to, h) == [k \in Callers |-> IF k \in c THEN to ELSE IF k \in Settled \cup h THEN "woken" ELSE at[k]]
Leave(c) ==
  /\ lsn' = [lsn EXCEPT ![c] = 0] /\ at' = [at EXCEPT ![c] = "out"]
  /\ heir' = (IF c \in heir THEN Nobody ELSE heir)
Tell(c) == Leave(c) /\ acked' = Max(acked, lsn[c])

\* The top of the loop in `wait`.
Enter(c) ==
  /\ up /\ at[c] \in {"staged", "woken"} \cup (IF Bug = "Barging" /\ ~leading THEN {"blocked"} ELSE {})
  /\ \/ /\ lsn[c] <= durable /\ Tell(c) /\ UNCHANGED <<leading>>
     \/ /\ lsn[c] > durable /\ failed /\ Leave(c) /\ UNCHANGED <<leading, acked>>
     \/ /\ lsn[c] > durable /\ ~failed /\ ~leading
        /\ leading' = TRUE /\ at' = [at EXCEPT ![c] = "leads"] /\ heir' = Nobody /\ UNCHANGED <<lsn, acked>>
     \/ /\ lsn[c] > durable /\ ~failed /\ leading
        /\ IF Bug = "AnswerEarly" THEN Tell(c)
           ELSE /\ at' = [at EXCEPT ![c] = IF Bug = "Barging" THEN "blocked" ELSE "parked"] /\ UNCHANGED <<lsn, acked>>
                /\ heir' = (IF c \in heir THEN Nobody ELSE heir)
        /\ UNCHANGED leading
  /\ UNCHANGED <<staged, taken, durable, cache, stable, clean, failed, up, faults, crashes, outside, outsides>>

\* commit_held takes everything staged so far.
Take(c) ==
  /\ up /\ at[c] = "leads" /\ outside # "writes" /\ taken' = staged /\ at' = [at EXCEPT ![c] = "writes"]
  /\ UNCHANGED <<lsn, staged, durable, cache, stable, clean, acked, leading, failed, up, faults, crashes, turn>>
Append(c) ==
  /\ up /\ at[c] = "writes" /\ cache' = taken
  /\ at' = [at EXCEPT ![c] = IF Bug = "AckBeforeSync" THEN "synced" ELSE "syncs"]
  /\ UNCHANGED <<lsn, staged, taken, durable, stable, clean, acked, leading, failed, up, faults, crashes, turn>>
\* An fsync writes what is dirty. What the page cache wrongly thinks is clean stays lost, and so does
\* everything after it: the log ends at the first hole.
Flushed == IF clean > stable THEN stable ELSE cache
SyncOk(c) ==
  /\ up /\ at[c] = "syncs" /\ stable' = Flushed /\ clean' = cache /\ at' = [at EXCEPT ![c] = "synced"]
  /\ UNCHANGED <<lsn, staged, taken, durable, cache, acked, leading, failed, up, faults, crashes, turn>>
\* The commit becomes visible, and in relative terms the origin moves up to it.
Settle ==
  LET d == IF Relative THEN taken ELSE 0 IN
  /\ durable' = taken - d /\ staged' = staged - d /\ taken' = taken - d /\ cache' = cache - d
  /\ stable' = Max(stable - d, -1) /\ clean' = Max(clean - d, -1) /\ acked' = Max(acked - d, -1)
  /\ lsn' = [k \in Callers |-> IF at[k] \in Waiting THEN Max(lsn[k] - d, 0) ELSE 0]
Mark(c) ==
  /\ up /\ at[c] = "synced" /\ at' = [at EXCEPT ![c] = "wrote"] /\ Settle
  /\ UNCHANGED <<leading, failed, up, faults, crashes, turn>>

\* A compaction asked for from outside takes the log's lock, commits what is staged and leaves, without
\* leading. The caller woken to lead next may then find nothing left to do, so the outsider wakes the
\* others, unless somebody leads already and will do so.
OutsideTake ==
  /\ up /\ ~failed /\ outside = "no" /\ outsides < MaxOutside /\ staged > durable /\ \A c \in Callers : at[c] \notin {"writes", "syncs", "synced"}
  /\ outside' = "writes" /\ outsides' = outsides + 1
  /\ taken' = staged /\ cache' = staged /\ stable' = (IF clean > stable THEN stable ELSE staged) /\ clean' = staged
  /\ UNCHANGED <<at, lsn, staged, durable, acked, leading, failed, up, faults, crashes, heir>>
OutsideMark ==
  /\ up /\ outside = "writes" /\ outside' = "wrote" /\ UNCHANGED <<outsides, heir>>
  /\ \/ Settle /\ UNCHANGED <<at, leading, failed, up, faults, crashes>>
     \/ faults < MaxFaults /\ faults' = faults + 1 /\ failed' = TRUE /\ UNCHANGED <<at, lsn, log, leading, up, crashes>>
OutsideWake ==
  /\ up /\ outside = "wrote" /\ outside' = "no"
  /\ IF leading \/ Bug = "OutsideWakesNobody" THEN UNCHANGED <<at, heir>>
     ELSE \E h \in Heirs : at' = Wake(Nobody, "out", h) /\ heir' = h
  /\ UNCHANGED <<lsn, log, leading, failed, up, faults, crashes, outsides>>

\* A write or fsync fails. Part of the write may be there; a failed fsync may have dropped its pages,
\* after which the cache shows them, thinks them clean, and will never write them.
Fail(c) ==
  /\ up /\ at[c] \in {"writes", "syncs"} /\ faults < MaxFaults /\ faults' = faults + 1
  /\ \E n \in cache..taken : cache' = (IF at[c] = "writes" THEN n ELSE cache)
  /\ \/ UNCHANGED <<stable, clean>>
     \/ at[c] = "syncs" /\ clean' = cache /\ UNCHANGED stable
  /\ IF Bug = "RetryFailedSync" /\ at[c] = "syncs" THEN UNCHANGED <<at, failed>>
     ELSE failed' = TRUE /\ at' = [at EXCEPT ![c] = "wrote"]
  /\ UNCHANGED <<lsn, staged, taken, durable, acked, leading, up, crashes, turn>>

\* The end of `lead`: wake everyone this commit settled, and one more to lead the next.
HandOff(c) ==
  /\ up /\ at[c] = "wrote" /\ leading' = FALSE
  /\ \E h \in Heirs : at' = Wake({c}, "woken", h) /\ heir' = h
  /\ UNCHANGED <<lsn, log, failed, up, faults, crashes, outside, outsides>>

\* A failed queue never recovers, so the server must stop and let itself be restarted.
\* It finishes the requests in hand first, so one caller left asleep would keep it from stopping.
Exit ==
  /\ up /\ failed /\ Bug # "StayUp" /\ up' = FALSE /\ outside = "no" /\ \A c \in Callers : at[c] = "out"
  /\ UNCHANGED <<at, lsn, leading, log, failed, faults, crashes, turn>>
Kill ==
  /\ crashes < MaxCrashes /\ crashes' = crashes + 1 /\ up' = FALSE
  /\ at' = [c \in Callers |-> "out"] /\ lsn' = [c \in Callers |-> 0] /\ leading' = FALSE /\ outside' = "no" /\ heir' = Nobody /\ UNCHANGED outsides
  /\ UNCHANGED <<log, failed, faults>>
\* The power goes: any part of what was not synced may have reached the disk.
PowerLoss ==
  /\ crashes < MaxCrashes /\ crashes' = crashes + 1 /\ up' = FALSE
  /\ \E n \in stable..(IF clean > stable THEN stable ELSE Max(stable, cache)) : stable' = n /\ cache' = n /\ clean' = n
  /\ at' = [c \in Callers |-> "out"] /\ lsn' = [c \in Callers |-> 0] /\ leading' = FALSE /\ outside' = "no" /\ heir' = Nobody /\ UNCHANGED outsides
  /\ UNCHANGED <<staged, taken, durable, acked, failed, faults>>

\* Reopening reads the file, rewrites its tail to new pages and syncs those, so that what it saw is
\* what will survive. `TrustPageCache` syncs the old file instead.
Recover ==
  /\ ~up /\ up' = TRUE /\ failed' = FALSE
  /\ LET n == cache
         d == IF Relative THEN n ELSE 0
     IN /\ staged' = n - d /\ taken' = n - d /\ durable' = n - d /\ cache' = n - d
        /\ stable' = Max((IF Bug = "TrustPageCache" THEN Flushed ELSE n) - d, -1) /\ clean' = n - d
        \* Whatever was recovered can be seen from now on.
        /\ acked' = (IF acked > n THEN n + 1 ELSE n) - d
  /\ UNCHANGED <<at, lsn, leading, faults, crashes, turn>>

Next ==
  \/ \E c \in Callers : Submit(c) \/ Look(c) \/ Enter(c) \/ Take(c) \/ Append(c) \/ SyncOk(c) \/ Mark(c) \/ Fail(c) \/ HandOff(c)
  \/ OutsideTake \/ OutsideMark \/ OutsideWake \/ Exit \/ Kill \/ PowerLoss \/ Recover

Work(c) == Take(c) \/ Append(c) \/ SyncOk(c) \/ Mark(c) \/ HandOff(c)
\* A thread that can run does run. Nothing is assumed about who wins a lock.
Fair == WF_vars(OutsideMark) /\ WF_vars(OutsideWake) /\ WF_vars(Recover) /\ WF_vars(Exit) /\ \A c \in Callers : WF_vars(Enter(c)) /\ WF_vars(Work(c))
Spec == Init /\ [][Next]_vars /\ Fair

AckedIsDurable == acked <= stable
OneLeader == Cardinality({c \in Callers : at[c] \in {"leads", "writes", "syncs", "synced", "wrote"}}) <= 1
SomebodyLeads == leading <=> \E c \in Callers : at[c] \in {"leads", "writes", "syncs", "synced", "wrote"}
\* Whoever sleeps has somebody to wake it.
SleepersAreWatched == (up /\ Parked # {}) => leading \/ heir # Nobody \/ outside # "no"
TypeOK == durable <= taken /\ taken <= staged

\* Nobody waits for ever: each caller is answered, refused, or cut off by a crash.
EveryCallerReturns == \A c \in Callers : (at[c] \in Waiting) ~> (at[c] = "out")
FailureRestarts == failed ~> ~failed
=============================================================================
