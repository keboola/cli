#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p out
for scenario in "$@"; do
  n="PR_$scenario"
  cat >"out/$n.cfg" <<CFG
CONSTANT Scenario = "$scenario"
SPECIFICATION Spec
INVARIANTS Settled NoLostUpdate NoDouble Attribution Containment
PROPERTIES Recoverability Liveness
CFG
  if [ "$scenario" = literal ]; then echo "INVARIANT Convergence" >>"out/$n.cfg"; fi
  status=0
  java -Xmx4g -XX:+UseParallelGC -cp "${TLA_JAR:-$HOME/tools/tla/tla2tools.jar}" tlc2.TLC -workers 4 -deadlock \
    -dumpTrace json "out/$n.json" -metadir "out/states_$n" -config "out/$n.cfg" PRLifecycle.tla >"out/$n.log" 2>&1 || status=$?
  echo "== $scenario ($status)"
  grep -E "violated|No error|states generated|distinct states|Error:" "out/$n.log" | tail -6
  if [ "$status" != 0 ]; then tail -16 "out/$n.log"; exit "$status"; fi
done
