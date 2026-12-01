"""Select real social transactions and assemble the union of BI definitions.

This only writes test inputs. The C++ verifier owns the single database session.
Creation prerequisites are retained with their original transaction boundaries.
"""
import argparse
import collections
import json
import re
from pathlib import Path


def statements(text):
    text = re.sub(r"//[^\n]*", "", text)
    result, current, quote = [], [], None
    for c in text:
        if quote:
            current.append(c)
            if c == quote:
                quote = None
        elif c in "'\"`":
            quote = c
            current.append(c)
        elif c == ";":
            if "".join(current).strip():
                result.append("".join(current).strip())
            current = []
        else:
            current.append(c)
    if "".join(current).strip():
        result.append("".join(current).strip())
    return result


def edge_key(op):
    return (op["src_label"], op["src"], op["label"], op["dst_label"], op["dst"])


def select_samples(workload, output, samples):
    """Keep complete transaction boundaries and the transitive creation closure."""
    all_txns, creators, edge_inserts = [], {}, {}
    selected, counts = set(), collections.Counter()
    dependencies = {}
    with workload.open() as stream:
        for line in stream:
            txn = json.loads(line)
            seq = len(all_txns)
            deps = set()
            for op in txn["operations"]:
                if op["op"].endswith("edge"):
                    for key in ((op["src_label"], op["src"]),
                                (op["dst_label"], op["dst"])):
                        if key in creators and creators[key] != seq:
                            deps.add(creators[key])
                    if op["op"] == "delete_edge" and edge_key(op) in edge_inserts:
                        deps.add(edge_inserts[edge_key(op)])
                elif op["op"] == "delete_vertex":
                    key = (op["label"], op["id"])
                    if key in creators:
                        deps.add(creators[key])
                if op["op"] == "insert_vertex":
                    creators[(op["label"], op["id"])] = seq
                elif op["op"] == "insert_edge":
                    edge_inserts[edge_key(op)] = seq
            dependencies[seq] = deps - {seq}
            all_txns.append(txn)
            if counts[txn["kind"]] < samples:
                selected.add(seq)
                counts[txn["kind"]] += 1
    included = set(selected)
    pending = list(selected)
    while pending:
        for dep in dependencies[pending.pop()] - included:
            included.add(dep)
            pending.append(dep)
    with (output / "samples.jsonl").open("w") as out:
        for seq in sorted(included):
            txn = all_txns[seq]
            txn["validation_sample"] = seq in selected
            txn["prerequisite_sequences"] = [all_txns[x]["sequence"] for x in sorted(dependencies[seq])]
            out.write(json.dumps(txn, ensure_ascii=False) + "\n")

    return dict(samples_per_kind=samples, selected_by_kind=dict(sorted(counts.items())),
                samples=len(selected), prerequisites=len(included-selected),
                source=str(workload))


EXCLUDED_TARGETS = {
    "BI4_MESSAGE_COUNT()": "COUNT(DISTINCT message) needs unbounded per-message state; MANY_TO_MANY source schema does not prove one witness per message",
    "KNOWS(bi20_weight)": "wiki QueryPart Binding / Index: MIN has no invertible deletion summary",
    "FORUM(bi4MaxCountryMemberCount)": "Ordinary SET with MAX; no FILL definition or incremental maintainer",
}


def definitions(end_date):
    root = Path(__file__).resolve().parents[2] / "tests/inc/bi"
    build, targets, seen = [], [], set()
    owners = {
        "PERSON(countryName)": ["bi3", "bi10", "bi11"],
        "ROOT_POST()": ["bi3", "bi9", "bi15a", "bi17"],
    }
    for name in ("bi3", "bi4", "bi5", "bi6", "bi13", "bi14", "bi15a", "bi19a", "bi20"):
        sql = (root / name / "index.cypher").read_text()
        if name == "bi13":
            sql += (root / name / "parameter.cypher").read_text().replace("{}", end_date)
        for statement in statements(sql):
            if name == "bi15a" and "ROOT_POST" in statement and not statement.startswith("FILL KNOWS"):
                continue
            match = re.match(r"FILL\s+(\w+)\s*\(([^)]*)\)\s+FROM\s*\((.*)\)\s*$", statement, re.S | re.I)
            target = ""
            if match:
                table, cols, source = match.groups()
                table = table.upper()
                columns = [c.strip() for c in cols.split(",") if c.strip()]
                target = table + "(" + ",".join(columns) + ")"
                if target in seen:
                    continue
                seen.add(target)
                returns = list(re.finditer(r"\bRETURN\s+(DISTINCT\s+)?", source, re.I))
                ret = returns[-1]
                values = source[ret.end():]
                node = table in ("PERSON", "COMMENT", "POST", "FORUM")
                ids = re.match(r"\s*(\w+)\.id\s*,?" + (r"\s*(\w+)\.id\s*,?" if not node else ""), values)
                if not ids:
                    raise ValueError(f"Cannot find target keys: {target}")
                variables = ids.groups()
                keys = ", ".join(f"label({v}) AS key_label_{i}, {v}.id AS key_id_{i}"
                                 for i, v in enumerate(variables))
                tail = values[ids.end():].strip()
                oracle = source[:ret.end()] + keys + (", " + tail if tail else "")
                if name == "bi15a":
                    oracle = oracle.replace("[:ROOT_POST]", "[:REPLYOF*0..]")
                if table == "BI4_MESSAGE_COUNT":
                    columns = ["messageCount"]
                relation_dependencies = set()
                for rel in re.findall(r"\[[^\]]*?:(\w+(?::\w+)*)", source):
                    relation_dependencies.update(rel.upper().split(":"))
                target_owners = owners.get(target, [name])
                if name == "bi14":
                    target_owners = ["bi14", "bi14a"]
                targets.append(dict(target=target, table=table, columns=columns,
                                    node=node, derived=not node and not cols.strip(),
                                    oracle=oracle, owners=target_owners,
                                    anchor=variables[0],
                                    anchor_labels=(["COMMENT", "POST"] if table == "ROOT_POST"
                                                   else ["FORUM"] if table == "BI4_MESSAGE_COUNT"
                                                   else ["PERSON"] if table == "KNOWS" else [table]),
                                    dependencies=sorted(relation_dependencies)))
                if table == "BI4_MESSAGE_COUNT":
                    targets[-1]["batch_anchors"] = True
            build.append(dict(owner=name, target=target, sql=statement))
    targets.append(dict(target="FORUM(bi4MaxCountryMemberCount)", table="FORUM",
                        columns=["bi4MaxCountryMemberCount"], node=True, derived=False,
                        anchor="forum", anchor_labels=["FORUM"],
                        owners=["bi4"], dependencies=["HASMEMBER", "ISLOCATEDIN", "ISPARTOF"],
                        oracle="MATCH (country:PLACE)<-[:ISPARTOF]-(city:PLACE)<-[:ISLOCATEDIN]-(member:PERSON)<-[:HASMEMBER]-(forum:FORUM) WITH country, forum, count(member) AS n RETURN label(forum) AS key_label_0, forum.id AS key_id_0, max(n)"))
    for target in targets:
        target["required"] = target["target"] not in EXCLUDED_TARGETS
        if not target["required"]:
            target["exclusion_reason"] = EXCLUDED_TARGETS[target["target"]]
    return dict(bi13_end_date=end_date,
                  covered_bi_directories=sorted(p.name for p in root.iterdir() if (p / "index.cypher").is_file()),
                  build=build, targets=targets)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workload", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--end-date", default="2012-11-30")
    parser.add_argument("--abort-every", type=int, default=1,
                        help="Run exception and explicit rollback probes every N samples (0 disables)")
    parser.add_argument("--full-per-transaction", action="store_true")
    parser.add_argument("--memory-level", type=int, choices=(0, 1, 2), default=1,
                        help="Database storage: 0=file-backed, 1=memory, 2=hugepages")
    args = parser.parse_args()
    if args.samples < 1 or args.abort_every < 0:
        parser.error("samples must be positive and abort-every nonnegative")
    args.output.mkdir(parents=True, exist_ok=True)
    config = select_samples(args.workload, args.output, args.samples)
    config.update(definitions(args.end_date))
    config.update(abort_every=args.abort_every, full_per_transaction=args.full_per_transaction,
                  fail_fast=True, memory_level=args.memory_level)
    (args.output / "validation_input.json").write_text(json.dumps(config, indent=2))
    print(json.dumps({k:v for k,v in config.items() if k not in ("build", "targets")}, indent=2))
    print(f"{len(config['targets'])} unique targets; {len(config['build'])} setup statements")


if __name__ == "__main__":
    main()
