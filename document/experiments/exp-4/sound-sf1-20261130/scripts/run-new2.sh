#!/bin/bash
# bi-sf1-new2 (2026-11-30 15:0x, core 18, build2): bi4m with the ROOT_POST subscription check;
# bi17f was tagged legacy here and is taken from bi-sf1-fix instead.
# WORK holds the neug/ source tree (PathFold/ with patches/ applied), the builds,
# docs-exp4/ (the experiment package) and runs/.
WORK=${EXP4_WORK:?set EXP4_WORK to the Exp-4 working directory}
DATA=${PATHFOLD_DATA_DIR:?set PATHFOLD_DATA_DIR to the directory holding bi_sf1 and hetionet}
cd "$WORK"
python3 neug/tests/inc/framework/scripts/run_index_updates_sound.py --workload bi-sf1 --docs $WORK/docs-exp4 --database $DATA/bi_sf1 --build $WORK/build2 --output $WORK/runs/bi-sf1-new2 --indexes bi4m bi17f --allow-legacy bi17f --core 18 --scan > runs/bi-sf1-new2.log 2>&1
