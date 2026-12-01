#!/bin/bash
# WORK holds the neug/ source tree (PathFold/ with patches/ applied), the builds,
# docs-exp4/ (the experiment package) and runs/.
WORK=${EXP4_WORK:?set EXP4_WORK to the Exp-4 working directory}
DATA=${PATHFOLD_DATA_DIR:?set PATHFOLD_DATA_DIR to the directory holding bi_sf1 and hetionet}
cd "$WORK"
echo "$(date -Is) START new specs (core 18, build2)" >> runs/status
python3 neug/tests/inc/framework/scripts/run_index_updates_sound.py --workload bi-sf1 --docs $WORK/docs-exp4 --database $DATA/bi_sf1 --build $WORK/build2 --output $WORK/runs/bi-sf1-new --indexes bi4m bi9p bi11s bi17f --core 18 --scan > runs/bi-sf1-new.log 2>&1
echo "$(date -Is) END new exit=$?" >> runs/status
