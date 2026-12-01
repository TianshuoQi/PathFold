"""Build a small, complete BI schema and all 16 TP transaction classes.

The verifier executes bootstrap SQL in its one database session before FILL.
This fixture is deliberately separate from the real SF10 sample selection.
"""
import argparse
import collections
import json
from pathlib import Path

import yaml

from prepare_bi_index_samples import definitions


TIME = "2012-11-29 03:00:00.000"


def vertex(label, identifier, **properties):
    return dict(op="insert_vertex", label=label, id=identifier, properties=properties)


def edge(src_label, src, relation, dst_label, dst, **properties):
    if relation not in {"ISPARTOF", "HASTYPE", "ISSUBCLASSOF", "ORGANISATION_ISLOCATEDIN"}:
        properties.setdefault("creationDate", TIME)
    return dict(op="insert_edge", src_label=src_label, src=src, label=relation,
                dst_label=dst_label, dst=dst, properties=properties)


def delete(operation):
    result = dict(operation)
    result["op"] = result["op"].replace("insert_", "delete_")
    result.pop("properties", None)
    return result


def sql_type(prop):
    typ = prop["property_type"]
    if "string" in typ:
        return "STRING"
    if "temporal" in typ:
        return "DATE" if "date" in typ["temporal"] else "TIMESTAMP"
    return {"DT_SIGNED_INT64": "INT64", "DT_SIGNED_INT32": "INT32"}[typ["primitive_type"]]


def literal(value, typ):
    if typ in {"INT32", "INT64"}:
        return str(value)
    quoted = "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
    return typ + "(" + quoted + ")" if typ in {"DATE", "TIMESTAMP"} else quoted


def bootstrap_sql(schema, vertices, edges):
    commands, node_types, edge_types = [], {}, {}
    for table in schema["vertex_types"]:
        columns = {p["property_name"]: sql_type(p) for p in table["properties"]}
        node_types[table["type_name"]] = columns
        commands.append("CREATE NODE TABLE " + table["type_name"] + "(" +
                        ", ".join(name + " " + typ for name, typ in columns.items()) +
                        ", PRIMARY KEY(id))")
    for table in schema["edge_types"]:
        columns = {p["property_name"]: sql_type(p) for p in table["properties"]}
        edge_types[table["type_name"]] = columns
        parts = ["FROM " + pair["source_vertex"] + " TO " + pair["destination_vertex"]
                 for pair in table["vertex_type_pair_relations"]]
        parts += [name + " " + typ for name, typ in columns.items()]
        commands.append("CREATE REL TABLE " + table["type_name"] + "(" + ", ".join(parts) + ")")
    for op in vertices:
        columns = node_types[op["label"]]
        values = dict(op["properties"], id=op["id"])
        for name, typ in columns.items():
            values.setdefault(name, "1970-01-01" if typ == "DATE" else TIME if typ == "TIMESTAMP"
                              else "0" if typ in {"INT32", "INT64"} else "")
        props = ", ".join(name + ": " + literal(values[name], typ) for name, typ in columns.items())
        commands.append(f"CREATE (:{op['label']} {{{props}}})")
    for op in edges:
        props = ", ".join(name + ": " + literal(op["properties"][name], typ)
                          for name, typ in edge_types[op["label"]].items())
        commands.append(f"MATCH (s:{op['src_label']}), (d:{op['dst_label']}) "
                        f"WHERE s.id = {op['src']} AND d.id = {op['dst']} "
                        f"CREATE (s)-[:{op['label']} {{{props}}}]->(d)")
    return commands


def fixture(samples=3):
    vertices = [vertex("PLACE", 10, name="Country A", type="country"),
                vertex("PLACE", 11, name="City A", type="city"),
                vertex("PLACE", 20, name="Country B", type="country"),
                vertex("PLACE", 21, name="City B", type="city"),
                vertex("ORGANISATION", 30, name="University", type="university"),
                vertex("TAG", 40, name="Tag"), vertex("TAGCLASS", 41, name="TagClass")]
    edges = [edge("PLACE", 11, "ISPARTOF", "PLACE", 10),
             edge("PLACE", 21, "ISPARTOF", "PLACE", 20),
             edge("TAG", 40, "HASTYPE", "TAGCLASS", 41),
             edge("ORGANISATION", 30, "ORGANISATION_ISLOCATEDIN", "PLACE", 11)]
    transactions = []

    def add(kind, operations):
        seq = len(transactions)
        transactions.append(dict(id=f"synthetic:{seq}:{kind}", sequence=seq, kind=kind,
                                 timestamp=TIME, operations=operations,
                                 validation_sample=True, prerequisite_sequences=[]))

    for i in range(samples):
        base = 1000 + i * 100
        a, b, c, d, newcomer = (base + n for n in range(1, 6))
        forum, newforum = base + 10, base + 11
        post, otherpost, doomedpost, newpost = (base + n for n in range(20, 24))
        comment, parentreply, otherreply, doomedreply, newcomment = (base + n for n in range(30, 35))
        for person in (a, b, c, d):
            vertices.append(vertex("PERSON", person, firstName=f"Person {person}", creationDate=TIME))
            edges.append(edge("PERSON", person, "ISLOCATEDIN", "PLACE", 11 if person in (a, b) else 21))
        vertices.append(vertex("FORUM", forum, title=f"Forum {forum}", creationDate=TIME))
        edges.extend([edge("FORUM", forum, "HASMODERATOR", "PERSON", a),
                      edge("FORUM", forum, "HASMEMBER", "PERSON", a),
                      edge("FORUM", forum, "HASMEMBER", "PERSON", b),
                      edge("PERSON", a, "KNOWS", "PERSON", b),
                      edge("PERSON", b, "KNOWS", "PERSON", a),
                      edge("PERSON", a, "KNOWS", "PERSON", d),
                      edge("PERSON", a, "STUDYAT", "ORGANISATION", 30, classYear="2005"),
                      edge("PERSON", b, "STUDYAT", "ORGANISATION", 30, classYear="2007")])
        for identifier, author in ((post, a), (otherpost, c), (doomedpost, d)):
            vertices.append(vertex("POST", identifier, creationDate=TIME, content="post", length="4"))
            edges.extend([edge("POST", identifier, "HASCREATOR", "PERSON", author),
                          edge("FORUM", forum, "CONTAINEROF", "POST", identifier),
                          edge("POST", identifier, "ISLOCATEDIN", "PLACE", 10)])
        for identifier, author, parent_label, parent in (
                (comment, b, "POST", post), (parentreply, a, "COMMENT", comment),
                (otherreply, b, "POST", otherpost), (doomedreply, a, "POST", doomedpost)):
            vertices.append(vertex("COMMENT", identifier, creationDate=TIME, content="comment", length="7"))
            edges.extend([edge("COMMENT", identifier, "HASCREATOR", "PERSON", author),
                          edge("COMMENT", identifier, "REPLYOF", parent_label, parent),
                          edge("COMMENT", identifier, "ISLOCATEDIN", "PLACE", 10)])
        add("create_person", [vertex("PERSON", newcomer, creationDate=TIME, firstName="new person"),
                              edge("PERSON", newcomer, "ISLOCATEDIN", "PLACE", 11),
                              edge("PERSON", newcomer, "HASINTEREST", "TAG", 40)])
        add("create_forum", [vertex("FORUM", newforum, creationDate=TIME, title="new forum"),
                             edge("FORUM", newforum, "HASMODERATOR", "PERSON", b),
                             edge("FORUM", newforum, "HASTAG", "TAG", 40)])
        add("create_post", [vertex("POST", newpost, creationDate=TIME, content="new post", length="8"),
                            edge("POST", newpost, "HASCREATOR", "PERSON", a),
                            edge("FORUM", newforum, "CONTAINEROF", "POST", newpost),
                            edge("POST", newpost, "ISLOCATEDIN", "PLACE", 10)])
        # Exercise both sides of the BI13 predicate boundary.
        comment_time = (TIME, "2012-11-30 00:00:00.000", "2012-12-01 00:00:00.000")[i % 3]
        add("create_comment", [vertex("COMMENT", newcomment, creationDate=comment_time, content="new comment", length="11"),
                               edge("COMMENT", newcomment, "HASCREATOR", "PERSON", a),
                               edge("COMMENT", newcomment, "REPLYOF", "COMMENT", comment),
                               edge("COMMENT", newcomment, "ISLOCATEDIN", "PLACE", 10)])
        friendship = edge("PERSON", b, "KNOWS", "PERSON", c)
        comment_like = edge("PERSON", a, "LIKES", "COMMENT", comment)
        post_like = edge("PERSON", b, "LIKES", "POST", post)
        membership = edge("FORUM", forum, "HASMEMBER", "PERSON", c)
        add("add_friendship", [friendship])
        add("add_like_comment", [comment_like])
        # The last component contains equal-payload parallel edges. DeleteEdges
        # must remove every matching edge and maintain bag counts exactly.
        add("add_like_post", [post_like, dict(post_like)] if i % 3 == 2 else [post_like])
        add("add_forum_membership", [membership])
        add("remove_like_comment", [delete(comment_like)])
        add("remove_like_post", [delete(post_like)])
        add("remove_friendship", [delete(friendship)])
        add("remove_forum_membership", [delete(membership)])
        add("delete_comment_thread", [delete(vertex("COMMENT", newcomment))])
        add("delete_post_thread", [delete(vertex("COMMENT", doomedreply)), delete(vertex("POST", doomedpost))])
        add("delete_forum", [delete(vertex("POST", newpost)), delete(vertex("FORUM", newforum))])
        add("delete_person", [delete(vertex("PERSON", d))])
    schema_path = Path(__file__).resolve().parents[1] / "resources/ldbc/configs/graph-bi.yaml"
    schema = yaml.safe_load(schema_path.read_text())["schema"]
    return bootstrap_sql(schema, vertices, edges), transactions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--abort-every", type=int, default=1)
    parser.add_argument("--memory-level", type=int, choices=(0, 1, 2), default=1,
                        help="Database storage: 0=file-backed, 1=memory, 2=hugepages")
    args = parser.parse_args()
    if args.samples < 1 or args.abort_every < 0:
        parser.error("samples must be positive and abort-every nonnegative")
    args.output.mkdir(parents=True, exist_ok=True)
    bootstrap, transactions = fixture(args.samples)
    config = definitions("2012-11-30")
    config.update(source="deterministic synthetic full BI schema", bootstrap=bootstrap,
                  samples_per_kind=args.samples, samples=len(transactions), prerequisites=0,
                  selected_by_kind=dict(collections.Counter(t["kind"] for t in transactions)),
                  abort_every=args.abort_every, full_per_transaction=True, fail_fast=True,
                  memory_level=args.memory_level)
    (args.output / "validation_input.json").write_text(json.dumps(config, indent=2))
    (args.output / "samples.jsonl").write_text("".join(json.dumps(t) + "\n" for t in transactions))
    print(json.dumps(dict(bootstrap_statements=len(bootstrap), samples=len(transactions),
                         targets=len(config["targets"]), output=str(args.output)), indent=2))


if __name__ == "__main__":
    main()
