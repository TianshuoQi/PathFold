#!/bin/bash
# Full BI SF1 Exp-4 rerun on rewriter-fix build exp4-maint-fix (a36f28e5 tree path for any derived REL,
# e0ee2bf3 unique_walk for ROOT_FORUM, 31a44127 runner). Starts after the G-View comparison (ALLDONE2), so the
# two never share the host. Same protocol as runs/bi-sf1: 4 rounds, 3 FILL repeats, 1 thread, core 17.
# WORK holds the neug/ source tree (PathFold/ with patches/ applied), the builds,
# docs-exp4/ (the experiment package) and runs/.
WORK=${EXP4_WORK:?set EXP4_WORK to the Exp-4 working directory}
DATA=${PATHFOLD_DATA_DIR:?set PATHFOLD_DATA_DIR to the directory holding bi_sf1 and hetionet}
FIX_WORK=${EXP4_FIX_WORK:?set EXP4_FIX_WORK to the working directory of the fix build}
if [ -n "${GVIEW_STATUS:-}" ]; then until grep -q ALLDONE2 "$GVIEW_STATUS"; do sleep 60; done; fi
cd "$WORK"
echo "$(date -Is) START bi-sf1-fix (core 17, $FIX_WORK/build)" >> runs/status
python3 $FIX_WORK/neug/tests/inc/framework/scripts/run_index_updates_sound.py --workload bi-sf1 --docs $WORK/docs-exp4 --database $DATA/bi_sf1 --build $FIX_WORK/build --output $WORK/runs/bi-sf1-fix --indexes bi2 bi3 bi4 bi4m bi5 bi6 bi8 bi9p bi11 bi11s bi13 bi14 bi15 bi16 bi17f bi19 bi20 --core 17 --scan > runs/bi-sf1-fix.log 2>&1
echo "$(date -Is) END bi-sf1-fix exit=$?" >> runs/status
