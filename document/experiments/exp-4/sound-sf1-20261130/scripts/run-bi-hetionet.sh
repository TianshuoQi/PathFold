#!/bin/bash
# WORK holds the neug/ source tree (PathFold/ with patches/ applied), the builds,
# docs-exp4/ (the experiment package) and runs/.
WORK=${EXP4_WORK:?set EXP4_WORK to the Exp-4 working directory}
DATA=${PATHFOLD_DATA_DIR:?set PATHFOLD_DATA_DIR to the directory holding bi_sf1 and hetionet}
cd "$WORK"
echo "$(date -Is) START bi (core 17) and hetionet (core 18)" >> runs/status
( python3 neug/tests/inc/framework/scripts/run_index_updates_sound.py --workload bi-sf1 --docs $WORK/docs-exp4 --database $DATA/bi_sf1 --build $WORK/build --output $WORK/runs/bi-sf1 --indexes bi2 bi3 bi4 bi5 bi6 bi8 bi11 bi12 bi13 bi14 bi15 bi16 bi19 bi20 --core 17 --scan > runs/bi-sf1.log 2>&1; echo "$(date -Is) END bi exit=$?" >> runs/status ) &
( python3 neug/tests/inc/framework/scripts/run_index_updates_sound.py --workload hetionet --database $DATA/hetionet --build $WORK/build --output $WORK/runs/hetionet --core 18 --scan > runs/hetionet.log 2>&1; echo "$(date -Is) END hetionet exit=$?" >> runs/status ) &
wait
echo "$(date -Is) ALLDONE" >> runs/status
