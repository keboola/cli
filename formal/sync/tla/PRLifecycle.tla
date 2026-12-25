-------------------------- MODULE PRLifecycle ---------------------------
EXTENDS Naturals, FiniteSets, TLC
CONSTANT Scenario
VARIABLE s
\* Values 1..3 identify reviewed revisions; 4/7 denote UI edits, 5 a credential.
\* Run slices separately to avoid the cross-product of independent inputs.
Queue == Scenario = "queue"
UI == Scenario \in {"ui","secret"}
Del == Scenario = "delete"
N == IF Queue THEN 3 ELSE 2
C == 1..2
Zero == [i \in C |-> 0]
Target(p) == IF p=2 THEN 2 ELSE 1
Desired(p) == IF Del /\ p=2 THEN 6 ELSE p
Init == s = [main |-> Zero, prod |-> Zero, dev |-> "idle", p |-> 1,
   updated |-> FALSE, pending |-> 0, running |-> 0, phase |-> "idle",
   snap |-> Zero, cursor |-> 1, crash |-> "none", record |-> "none",
   persisted |-> 0, effective |-> {}, duplicate |-> FALSE, loss |-> FALSE,
   origin |-> Zero, writer |-> Zero, held |-> FALSE, force |-> FALSE,
   edit |-> 0, drift |-> "none", observed |-> 0, captured |-> 0, baseline |-> 0,
   surfaced |-> FALSE, exposed |-> {}, closed |-> 0, creates |-> 0, polled |-> FALSE, report |-> {}]

\* change_service.finish, ci_templates.check and ci_templates_preview.
OpenPR == /\ s.dev="idle" /\ s.p<=N
          /\ s'=[s EXCEPT !.dev="open"]
UpdatePR == /\ s.dev \in {"checked","green"} /\ ~s.updated /\ s.p=1
            /\ s'=[s EXCEPT !.updated=TRUE, !.dev="open"]
Check == /\ s.dev="open" /\ s'=[s EXCEPT !.dev="checked"]
Preview == /\ s.dev="checked" /\ s'=[s EXCEPT !.dev="green"]
Close == /\ s.dev \in {"open","green"} /\ ~Queue
         /\ s'=[s EXCEPT !.dev="idle",!.p=@+1]
\* Newest waiting push wins. The checkout reads the base branch on admission.
Merge == /\ s.dev="green"
         /\ s'=[s EXCEPT !.main[Target(s.p)]=Desired(s.p),!.pending=s.p,
                  !.p=@+1,!.dev="idle"]
Start == /\ s.phase="idle" /\ s.pending#0
         /\ s'=[s EXCEPT !.phase="admitted",!.running=s.pending,!.pending=0,
              !.snap=s.main,!.cursor=1]
\* apply-deletions uses the same slot and the latest main, after approval.
Deletions == /\ Del /\ s.held /\ s.phase="idle" /\ s.pending=0
             /\ s'=[s EXCEPT !.phase="admitted",!.running=2,!.snap=s.main,
                   !.force=TRUE,!.cursor=1]
\* _sync_apply_receipt._run_recorded stamps STARTED before the first PUT.
Begin == /\ s.phase="admitted"
         /\ s'=[s EXCEPT !.record="started",!.phase="push"]
Owner(v) == IF v=6 THEN 2 ELSE IF v \in 1..3 THEN v ELSE 0
\* sync diff and conditional update. A live external edit is never blindly
\* overwritten; a later workflow must handle a stale checkout.
Push == /\ s.phase="push" /\ s.cursor<=2
        /\ LET i == s.cursor
               v == s.snap[i]
               diff == s.prod[i]#v
               conflict == diff /\ ((s.prod[i] \in {4,5,7} /\ s.drift#"accepted") \/ s.main[i]#v)
               wait == diff /\ v=6 /\ ~s.force
               put == diff /\ ~conflict /\ ~wait
               id == <<i,v>>
               who == IF s.running=Owner(v) THEN s.running ELSE 0
           IN s'=[s EXCEPT !.cursor=@+1,
               !.prod[i]=IF put THEN v ELSE @,
               !.duplicate=@ \/ (put /\ id \in s.effective),
               !.effective=IF put THEN @ \cup {id} ELSE @,
               !.writer[i]=IF put THEN Owner(v) ELSE @,
               !.origin[i]=IF put THEN who ELSE @,
               !.loss=@ \/ (put /\ s.main[i]#v),
               !.held=IF put /\ v=6 THEN FALSE ELSE @ \/ wait]
Receipt == /\ s.phase="push" /\ s.cursor=3
           /\ s'=[s EXCEPT !.phase="receipt",!.record="finished"]
Commit == /\ s.phase="receipt" /\ s'=[s EXCEPT !.phase="commit"]
Publish == /\ s.phase="commit"
           /\ s'=[s EXCEPT !.persisted=s.running,!.phase="idle",!.running=0,
                          !.force=FALSE]
\* One kill at any checkpoint including between the two writes. The
\* durable record survives. Recovery and rerun rescan current production.
Crash == /\ s.phase \in {"admitted","push","receipt","commit"} /\ s.crash="none"
         /\ s'=[s EXCEPT !.phase="interrupted",!.crash=s.phase]
Recover == /\ s.phase="interrupted" /\ s.record="started"
           /\ s'=[s EXCEPT !.record="recovered",!.phase="retry"]
Rerun == /\ s.phase="retry" \/ (s.phase="interrupted" /\ s.record#"started")
         /\ s'=[s EXCEPT !.phase="idle",!.running=0,
                  !.pending=IF s.pending=0 THEN s.running ELSE @]
\* Hourly scan, one refresh of an open PR, guarded rejection and reconcile.
Edit == /\ UI /\ s.edit=0
        /\ s'=[s EXCEPT !.prod[1]=IF Scenario="secret" THEN 5 ELSE 4,!.edit=1]
RefreshEdit == /\ s.drift="open" /\ s.edit=1
               /\ s'=[s EXCEPT !.edit=2,!.prod[1]=7,!.surfaced=FALSE]
\* A report is projected from the closure and current diff, never PR prose.
Decision == [path |-> 1, since |-> s.closed, link |-> 42, next |-> {"merge","reject"}]
\* The PR observes the edit. The manifest must also cover the restore write.
Scan == /\ s.edit>0 /\ (~s.surfaced \/ (s.drift="done" /\ s.baseline<s.edit+1))
        /\ LET unsafe == s.prod[1]=5
               create == ~unsafe /\ s.drift \notin {"open","retry"}
               payload == IF unsafe THEN {} ELSE {s.prod[1]}
           IN s'=[s EXCEPT !.drift=IF unsafe THEN "excluded" ELSE "open",
                  !.observed=s.edit,!.captured=s.main[1],!.surfaced=TRUE,
                  !.creates=IF create THEN @+1 ELSE @,
                  !.report=IF unsafe THEN {"credential path 1"}
                      ELSE IF s.closed#0 THEN {Decision} ELSE {},
                  !.exposed=@ \cup ({"PR","comment","report","upload"} \X payload)]
Poll == /\ s.drift="open" /\ s.surfaced /\ ~s.polled /\ s.closed#0
        /\ s'=[s EXCEPT !.polled=TRUE,!.creates=IF s.observed=s.edit THEN @ ELSE @+1]
Rebuild == /\ s.drift="open" /\ s.captured#s.main[1]
           /\ s'=[s EXCEPT !.captured=s.main[1]]
Accept == /\ s.drift="open" /\ s.surfaced /\ s.main[1]=s.captured
          /\ s'=[s EXCEPT !.main[1]=s.prod[1],!.drift="accepted",!.pending=4,!.report={}]
CloseDrift == /\ s.drift="open" /\ s.surfaced /\ s.closed=0
              /\ s'=[s EXCEPT !.drift="closed",!.closed=s.edit,!.surfaced=FALSE]
Reject == /\ s.drift="open" /\ s.surfaced
          /\ s'=[s EXCEPT !.drift="reject"]
Reconcile == /\ s.drift="reject"
             /\ LET ok == s.observed=s.edit /\ s.main[1]=s.captured
                IN s'=[s EXCEPT !.drift=IF ok THEN "done" ELSE "conflict",
                    !.prod[1]=IF ok THEN s.captured ELSE @,
                    !.baseline=IF ok THEN s.observed+1 ELSE @,
                    !.report=IF ok THEN {} ELSE {"reconcile conflict 1"},
                    !.loss=@ \/ (ok /\ s.captured#s.main[1])]
Next == OpenPR \/ UpdatePR \/ Check \/ Preview \/ Close \/ Merge \/
        Start \/ Begin \/ Push \/ Receipt \/ Commit \/ Publish \/ Crash \/
        Recover \/ Rerun \/ Deletions \/ Edit \/ RefreshEdit \/ Scan \/
        Poll \/ Rebuild \/ Accept \/ CloseDrift \/ Reject \/ Reconcile
Spec == Init /\ [][Next]_s /\ WF_s(Next)
Drained == s.dev="idle" /\ s.phase="idle" /\ s.pending=0 /\ ~s.held
Visible == CASE s.drift="excluded" -> "credential path 1" \in s.report
             [] s.drift="conflict" -> "reconcile conflict 1" \in s.report
             [] OTHER -> s.drift="open" /\ s.observed=s.edit /\
                         (s.closed=0 \/ Decision \in s.report)
Convergence == Drained ~> (s.prod=s.main \/ (Visible /\ s.prod[2]=s.main[2]))
Reappears == (s.drift="closed") ~> (s.drift="open" /\ s.observed=s.closed /\ Decision \in s.report)
SingleReplacement == s.creates<=2 /\ (s.closed=0 => s.creates<=1)
Resolved == /\ (s.drift \in {"done","accepted"} => s.report={})
            /\ (s.drift="done" => s.baseline=s.edit+1)
NoLostUpdate == ~s.loss
NoDouble == ~s.duplicate
Attribution == \A i \in C : s.origin[i] \in {0,s.writer[i]}
Containment == \A pair \in s.exposed : pair[2]#5
Recoverability == (s.phase="interrupted") ~> (s.phase="idle" /\ s.persisted#0 /\ s.record="finished")
Liveness == (s.edit>0 /\ ~s.surfaced) ~> Visible
=============================================================================
