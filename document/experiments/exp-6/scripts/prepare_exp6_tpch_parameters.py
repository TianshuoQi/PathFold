#!/usr/bin/env python3
"""Derive paired Exp6 TPC-H parameters from the fixed Exp1 SF10 input."""

import argparse
import csv
import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SOURCE = REPO / "parameters/tpch-sf10/experiment-benchmark.csv"
SCALES = (1, 3, 30)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render(sf: int) -> tuple[bytes, bytes]:
    with SOURCE.open(newline="") as handle:
        source = list(csv.DictReader(handle, delimiter="|"))
    assert len(source) == 220
    assert {(r["query"], int(r["sample_index"])) for r in source} == {
        (f"tpch-{q}", sample) for q in range(1, 23) for sample in range(1, 11)
    }
    from io import StringIO
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=source[0].keys(), delimiter="|", lineterminator="\n")
    writer.writeheader()
    for original in source:
        row = original.copy()
        row["source_file"] = f"tpch-sf10-paired-parameters-adjusted-sf{sf}"
        if row["query"] == "tpch-11":
            values = json.loads(row["parameters"])
            values["fraction"] = 0.0001 / sf
            row["parameters"] = json.dumps(values, separators=(",", ":"), ensure_ascii=False)
        writer.writerow(row)
    csv_bytes = stream.getvalue().encode()
    original = json.loads((SOURCE.parent / "qgen-provenance.json").read_text())
    provenance = {
        "derivation": "paired values from TPC-H SF10 qgen parameter set; Q11 fraction adjusted to 0.0001/SF",
        "scale_factor": sf,
        "source_parameter_csv": "../tpch-sf10/experiment-benchmark.csv",
        "source_parameter_sha256": sha256(SOURCE.read_bytes()),
        "source_qgen_sha256": original["qgen_sha256"],
        "source_dists_sha256": original["dists_sha256"],
        "source_seeds": original["seeds"],
        "parameter_csv_sha256": sha256(csv_bytes),
        "query_count": 22,
        "groups_per_query": 10,
    }
    return csv_bytes, (json.dumps(provenance, indent=2, ensure_ascii=False) + "\n").encode()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate delivered files without writing")
    args = parser.parse_args()
    for sf in SCALES:
        directory = REPO / f"parameters/tpch-sf{sf}"
        expected = dict(zip(("experiment-benchmark.csv", "parameter-provenance.json"), render(sf)))
        if args.check:
            for name, content in expected.items():
                if (directory / name).read_bytes() != content:
                    parser.error(f"{directory / name} differs from derived input")
        else:
            directory.mkdir(exist_ok=True)
            for name, content in expected.items():
                (directory / name).write_bytes(content)
        print(f"SF{sf}: 22 queries x 10 groups")


if __name__ == "__main__":
    main()
