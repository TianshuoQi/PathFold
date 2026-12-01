"""Combined Exp-4 SF1 result: the earlier runs, with bi11/bi11s/bi17f from bi-sf1-fix (fixed maintenance
code, now develop 93f1296a + 714747bd). bi12 (old spec; Exp-1 BI12 now reads BI3's ROOT_POST) is left out.
Writes <out>/{results,fill-runs,index-summary}.csv with a source_run column, and sources.json."""
import csv, collections, statistics, json
from pathlib import Path

import argparse
HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--runs", type=Path, default=HERE.parent / "runs")
ap.add_argument("--out", type=Path, default=HERE.parent / "results")
args = ap.parse_args()
R = args.runs
OUT = args.out
OUT.mkdir(exist_ok=True)
sources = {
    "bi-sf1": {"bi2", "bi3", "bi4", "bi5", "bi6", "bi8", "bi13", "bi14a", "bi15", "bi16", "bi19", "bi20"},
    "bi-sf1-new": {"bi9p"},
    "bi-sf1-new2": {"bi4m"},
    "bi-sf1-fix": {"bi11", "bi11s", "bi17f"},
    "hetionet": None,
}


def take(folder, name, keep):
    rows = list(csv.DictReader(open(R / folder / name)))
    return [dict(r, source_run=folder) for r in rows if keep is None or r["index"] in keep]


for name in ("results.csv", "fill-runs.csv", "index-summary.csv"):
    rows = [r for f, k in sources.items() for r in take(f, name, k)]
    with open(OUT / name, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

src = {}
for f, k in sources.items():
    j = json.load(open(R / f / "run.json"))
    for i in sorted(k or {r["index"] for r in take(f, "results.csv", None)}):
        src[i] = {"run": f, "engine": j["engine"], "engine_sha256": j["engine_sha256"], "core": j["core"]}
json.dump(src, open(OUT / "sources.json", "w"), indent=1)

rows = [r for f, k in sources.items() for r in take(f, "results.csv", k)]
mean = collections.defaultdict(list)
for r in rows:
    mean[(r["index"], r["percentage"], r["operation"])].append(float(r["compute_ratio_percent"]))
pcts = ["1", "5", "10", "15"]


def key(i):
    if i.startswith("hetionet"):
        return (1, 0, i)
    return (0, int("".join(c for c in i[2:] if c.isdigit())), i)


idx = sorted({r["index"] for r in rows}, key=key)
m = lambda i, p, o: statistics.mean(mean[(i, p, o)])
for name, sel in (("BI", [i for i in idx if not i.startswith("hetionet")]),
                  ("Hetionet", [i for i in idx if i.startswith("hetionet")])):
    print("##", name, len(sel))
    print("| Index | Run | 1% | 5% | 10% | 15% |")
    print("|---|---|---|---|---|---|")
    for i in sel:
        print("| %s | %s | " % (i.replace("hetionet_", ""), src[i]["run"])
              + " | ".join("%.1f/%.1f" % (m(i, p, "DELETE"), m(i, p, "INSERT")) for p in pcts) + " |")
    print("| **Median** | | " + " | ".join("**%.2f/%.2f**" % (statistics.median(m(i, p, "DELETE") for i in sel),
                                                          statistics.median(m(i, p, "INSERT") for i in sel)) for p in pcts) + " |")
    print("| Mean | | " + " | ".join("%.2f/%.2f" % (statistics.mean(m(i, p, "DELETE") for i in sel),
                                                    statistics.mean(m(i, p, "INSERT") for i in sel)) for p in pcts) + " |")
    print("index-level cells below p: %d of %d" % (
        sum(1 for i in sel for p in pcts for o in ("DELETE", "INSERT") if m(i, p, o) < float(p)), len(sel) * 8))
print("legacy:", sorted({r["index"] for r in rows if "legacy" in r["paths"]}))
