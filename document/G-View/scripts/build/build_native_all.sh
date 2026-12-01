#!/usr/bin/env bash
# Build from pinned upstream sources, or extend a prepared Part2 runtime.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
system=$(cd "$here/../.." && pwd)
: "${OUT:?Set OUT to a new external build directory}"
: "${JDK:?Set JDK to a JDK 21 installation}"
: "${NEO4J_HOME:?Set NEO4J_HOME to the Neo4j 5.26.28 distribution}"
test -f "$NEO4J_HOME/lib/neo4j-5.26.28.jar"
cp_jars="$NEO4J_HOME/lib/*"
if [[ -n "${BASE:-}" ]]; then
    test -f "$BASE/src/main/GViewSnbBiMain.java"
    test -d "$BASE/classes"
    mkdir "$OUT"
    cp -a "$BASE/src" "$BASE/classes" "$OUT/"
else
    : "${SOURCE:?Set SOURCE to the upstream G-View Git checkout}"
    : "${ANTLR:?Set ANTLR to the complete ANTLR 4.13.2 jar}"
    pin=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["commit"])' "$here/source.json")
    python3 - "$here/source.json" "$ANTLR" "$system/patches/gview-runtime.patch" "$system/patches/gview-part2-runtime.patch" <<'PY'
import hashlib, json, pathlib, sys
pin = json.loads(pathlib.Path(sys.argv[1]).read_text())
for file, field in zip(sys.argv[2:], ('antlr_tool_sha256', 'patch_sha256', 'part2_patch_sha256')):
    if hashlib.sha256(pathlib.Path(file).read_bytes()).hexdigest() != pin[field]:
        raise SystemExit(f"Unexpected SHA256 for {file}")
PY
    mkdir "$OUT"
    git -C "$SOURCE" archive "$pin" src | tar -x -C "$OUT"
    patch -d "$OUT" -p1 --batch < "$system/patches/gview-runtime.patch"
    (cd "$OUT" && "$JDK/bin/java" -jar "$ANTLR" -package gen -o generated src/View.g4)
    patch -d "$OUT" -p1 --batch < "$system/patches/gview-part2-runtime.patch"
    mkdir "$OUT/classes"
fi
cp "$here"/java/*.java "$OUT/src/main/"
sources=("$OUT"/src/main/*.java)
if [[ -z "${BASE:-}" ]]; then
    sources+=("$OUT"/generated/src/*.java)
fi
"$JDK/bin/javac" --release 21 -proc:none -cp "$OUT/classes:$cp_jars" -d "$OUT/classes" "${sources[@]}"
python3 - "$system/queries/index" > "$OUT/creates.txt" <<'PY'
import json, pathlib, sys
for catalog in sorted(pathlib.Path(sys.argv[1]).glob('*/views.json')):
    for view in json.loads(catalog.read_text())['views'].values():
        if view['kind'] == 'record':
            print(view['create'])
PY
"$JDK/bin/java" -cp "$OUT/classes:$cp_jars" main.GViewParseCheck "$OUT/creates.txt"
