#!/bin/bash
set -e
# WORK holds the neug/ source tree (PathFold/ with patches/ applied), the builds,
# docs-exp4/ (the experiment package) and runs/.
WORK=${EXP4_WORK:?set EXP4_WORK to the Exp-4 working directory}
cd "$WORK"
cmake -S $WORK/neug -B $WORK/build2 -DCMAKE_BUILD_TYPE=Release -DBUILD_EXAMPLES=ON -DBUILD_TEST=OFF -DBUILD_PYTHON=OFF -DBUILD_EXTENSIONS=OFF -DENABLE_WERROR=OFF -DWITH_MIMALLOC=ON -DINC_INDEX_DEFINITION_ROOT=$WORK/neug/tests/inc/index
nice -n 10 cmake --build $WORK/build2 --parallel 12 --target bench_bi_all verify_bi_all
echo "$(date -Is) BUILD OK"
