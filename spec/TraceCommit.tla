---------------------------- MODULE TraceCommit ----------------------------
(* Checks that what real threads did in `Queue.wait` is something GroupCommit.tla allows. The trace has
   what can be seen from outside: calls, returns, and disk calls. Who led, who slept and who was woken
   is for TLC to find. *)
EXTENDS GroupCommit, TraceData, Sequences, TLC

VARIABLES k, i, called
Trace == Traces[k]
E == Trace[i]
tvars == <<vars, k, i, called>>

Done == i' = i + 1
Called ==
  \/ /\ E.e = "call" /\ Done /\ called' = [called EXCEPT ![E.c] = [is |-> "asked", id |-> E.id]] /\ UNCHANGED vars
  \* A thread hears its answer when it next looks.
  \/ /\ E.e = "return" /\ Done /\ called' = [called EXCEPT ![E.c] = [is |-> "no", id |-> 0]]
     /\ \/ called[E.c].is = "in" /\ Enter(E.c) /\ at'[E.c] = "out" /\ (E.id # 0 => lsn[E.c] = E.id /\ acked' >= E.id)
           /\ (E.id = 0 => failed /\ lsn[E.c] > durable)
        \* Refused at the door.
        \/ called[E.c].is = "asked" /\ E.id = 0 /\ failed /\ UNCHANGED vars
Disk ==
  /\ Done /\ UNCHANGED called
  /\ \E c \in Callers :
       \/ E.e = "append" /\ Append(c) /\ cache' = E.last
       \/ E.e = "sync" /\ E.how = "ok" /\ SyncOk(c)
       \/ E.e = "sync" /\ E.how # "ok" /\ at[c] = "syncs" /\ Fail(c)
\* Steps nobody outside can see. A record's number says whose turn it was to submit.
Hidden ==
  /\ i' = i
  /\ \E c \in Callers :
       \/ /\ called[c].is = "asked" /\ (called[c].id \in {0, staged + 1}) /\ Submit(c)
          /\ (called[c].id = 0 => \A d \in Callers : called[d].is # "asked" \/ called[d].id # staged + 1)
          /\ called' = [called EXCEPT ![c].is = "in"]
       \/ ((Enter(c) /\ at'[c] # "out") \/ Take(c) \/ Mark(c) \/ HandOff(c)) /\ UNCHANGED called

TraceInit == Init /\ k \in DOMAIN Traces /\ i = 1 /\ called = [c \in Callers |-> [is |-> "no", id |-> 0]]
TraceNext == i <= Len(Trace) /\ UNCHANGED k /\ (Called \/ Disk \/ Hidden) /\ PrintT(<<"AT", k, i'>>)
TraceSpec == TraceInit /\ [][TraceNext]_tvars
=============================================================================
