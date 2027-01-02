---------------------------- MODULE TraceStorage ----------------------------
(* Checks that what the real log code did to the simulated disk is something Storage.tla allows. Each
   event is one disk call, a crash with what it left behind, or an acknowledgement. spec/trace.py
   writes TraceData. A trace is accepted if some behaviour of the specification explains every event. *)
EXTENDS Storage, TraceData

VARIABLES k, i
Trace == Traces[k]
E == Trace[i]
tvars == <<vars, k, i>>

\* Every disk call names the file it is for.
Name == CASE pc \in {"head", "headsync", "append", "sync"} -> {n \in DOMAIN live : n[1] = "wal" /\ live[n] = tail}
          [] pc \in {"snapwrite", "snapsync"} -> {SnapTmp(next)}
          [] pc \in {"copywrite", "copysync"} -> {SnapTmp(base)}
          [] pc \in {"tailwrite", "tailsync"} -> {WalTmp(Last)}
          [] OTHER -> {}
Call == CASE pc \in {"create", "snapopen", "tailopen", "copyopen"} -> "create"
          [] pc \in {"head", "append", "snapwrite", "tailwrite", "copywrite"} -> "append"
          [] pc \in {"headsync", "sync", "snapsync", "tailsync", "copysync"} -> "sync"
          [] pc \in {"snapname", "tailname", "copyname"} -> "rename"
          [] pc \in {"headdir", "snapdir", "taildir", "copydir"} -> "sync_dir"
          [] pc = "drop" -> (IF Replaced(next) # {} THEN "remove" ELSE "sync_dir")
          [] pc = "stale" -> (IF StaleSegs \cup StaleSnaps # {} THEN (IF todo \in {"safe", "stale-sync"} \/ base = 1 THEN "remove" ELSE "none")
                              ELSE IF todo = "stale-sync" THEN "sync_dir" ELSE "none")
          [] pc = "earlydrop" -> (IF StaleSegs \cup StaleSnaps # {} THEN "remove" ELSE "sync_dir")
          [] pc = "down" -> (IF Tmps # {} \/ (HalfMade /\ DropsHalfMade) THEN "remove" ELSE "none")
          [] OTHER -> "none"

\* The call had the effect the event shows.
Did ==
  CASE E.e \in {"create", "rename", "remove"} ->
         /\ Len(dirops') = Len(dirops) + 1
         /\ LET d == dirops'[Len(dirops')] IN d.op = E.e /\ d.name = E.p /\ (E.e = "rename" => d.to = E.to)
    [] E.e = "append" -> E.p \in Name /\ files'[live[E.p]].cache = files[live[E.p]].cache \o E.items
    [] E.e = "sync" -> E.p \in Name /\ files'[live[E.p]].pend = <<>>
    [] E.e = "sync_dir" -> dirops' = <<>>
\* A call that failed without effect. Which file it was for is known except for creates and removals.
Refused == (E.e \in {"append", "sync"} => E.p \in Name) /\ UNCHANGED disk

DiskCall ==
  /\ E.e \in {"create", "append", "sync", "rename", "remove", "sync_dir"} /\ Call = E.e
  /\ CASE E.how = "ok" -> Step /\ Did
       [] E.how = "drop" -> UNCHANGED ran /\ Fail /\ Did
       [] E.how = "fail" -> UNCHANGED ran /\ Fail /\ (IF E.e = "append" THEN Did ELSE Refused)
  /\ i' = i + 1

Power ==
  /\ E.e = "power" /\ i' = i + 1
  /\ \E keep \in SUBSET (1..Len(dirops)) :
       LET n == ApplyDirs(dur, dirops, keep) IN
       /\ DOMAIN n = DOMAIN E.disk
       /\ \A x \in DOMAIN n : E.disk[x] \in Torn(files[n[x]])
       /\ PowerLossTo(keep, [f \in Range(n) |-> E.disk[CHOOSE x \in DOMAIN n : n[x] = f]])
  /\ Forget /\ NoteLost /\ note' = E.note /\ ran' = (IF ran = "same" THEN "old" ELSE ran)
Killed == E.e = "kill" /\ i' = i + 1 /\ Kill /\ UNCHANGED ran
\* The note is written and synced between the steps of the log. A write that failed left it as it was, or
\* empty, and ended the notes of that run.
Noting ==
  /\ E.e = "note" /\ i' = i + 1 /\ WriteNote /\ note' = E.lsn /\ UNCHANGED ran
\* When the queue opens it makes the note's name durable. Nothing else is waiting for that.
NoteDir == E.e = "sync_dir" /\ At("open") /\ dirops = <<>> /\ i' = i + 1 /\ UNCHANGED vars
Told == E.e = "told" /\ i' = i + 1 /\ AnswerTo(E.lsn) /\ UNCHANGED ran
Open2 == E.e = "opened" /\ i' = i + 1 /\ Opened /\ next = E.next /\ UNCHANGED ran

\* How many records the next batch has, as far as the trace tells.
RECURSIVE Ahead(_, _)
Ahead(j, n) ==
  IF j > Len(Trace) \/ n = 0 THEN 1
  ELSE IF Trace[j].e = "append" /\ Len(Trace[j].want) > 0 THEN Len(Trace[j].want)
  ELSE IF Trace[j].e \in {"power", "kill"} THEN 1 ELSE Ahead(j + 1, n - 1)
\* Steps that touch no disk. They are taken only when a disk call is next, or the queue opens.
Silent ==
  /\ i' = i
  /\ \/ /\ E.e \in {"create", "append"} /\ At("idle") /\ UNCHANGED ran
        /\ \/ \E roll \in {r \in {TRUE, FALSE} : r => Len(files[tail].cache) > 1} : Begin(Ahead(i, 6), roll)
           \/ E.e = "create" /\ BeginCompact
     \/ E.e # "note" /\ WriteNote /\ note' \in {note, 0} /\ UNCHANGED ran
     \/ Call = "none" /\ pc \in {"down", "read", "stale", "early", "record"} /\ E.e \notin {"power", "kill"} /\ Step

TraceInit == Init /\ k \in DOMAIN Traces /\ i = 1
TraceNext == i <= Len(Trace) /\ UNCHANGED k /\ (DiskCall \/ Noting \/ NoteDir \/ Power \/ Killed \/ Told \/ Open2 \/ Silent) /\ PrintT(<<"AT", k, i'>>)
TraceSpec == TraceInit /\ [][TraceNext]_tvars
=============================================================================
