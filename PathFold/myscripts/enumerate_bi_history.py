#!/usr/bin/env python3
"""Prepare BI execution history, invoke the C++ enumerator, and write a report.

History is bound without opening a workload database. Generic physical
refinements are validated with source queries and native FILL on isolated empty
schema fixtures; their correctness on nonempty data is checked separately.
"""

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
from functools import lru_cache


def read_json(path, share_references=False):
    # Engine results repeat long definition keys and source computations in
    # thousands of witnesses. Share those immutable strings during decoding;
    # avoid a second traversal or retaining a separate text copy afterward.
    strings = {}
    fields = {"definition_key", "logical_definition_key", "source_query",
              "structural_key", "source", "cypher"}

    def shared(value):
        return strings.setdefault(value, value)

    def hook(item):
        for key in fields.intersection(item):
            if isinstance(item[key], str):
                item[key] = shared(item[key])
        if isinstance(item.get("definitions"), list):
            item["definitions"] = [shared(value) for value in item["definitions"]]
        return item

    with Path(path).open(encoding="utf-8") as handle:
        return json.load(handle, object_hook=hook if share_references else None)


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# json.dump and any indentation use the pure-Python encoder. Large artifacts
# are encoded compactly in one C pass; parsed content is identical.
READABLE_JSON_LIMIT = 1 << 20


def write_json(path, value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text) < READABLE_JSON_LIMIT:
        text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
    with Path(path).open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.write("\n")


def history_rows(path):
    path = Path(path)
    if path.suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as handle:
            yield from csv.DictReader(handle)
    elif path.suffix == ".jsonl":
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)
    else:
        data = read_json(path)
        yield from data if isinstance(data, list) else data["history"]


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def arrival_microseconds(value):
    """Parse an explicit timezone; integer microseconds keep window edges exact."""
    if not isinstance(value, str):
        raise ValueError("arrival_time must be an ISO-8601 string with timezone")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("missing timezone")
        delta = stamp.astimezone(timezone.utc) - EPOCH
        return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid arrival_time with timezone: {value!r}") from exc


def arrival_text(microseconds):
    return (EPOCH + timedelta(microseconds=microseconds)).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


# One C-level regex pass for ASCII text. Alternatives follow the reference
# lexer's order; the "bad" groups reproduce its errors. A quoted token whose
# next character repeats its quote is a backtracked unterminated token.
_ASCII_TOKEN = re.compile(
    r'(?P<comment>//[^\n\r]*|/\*.*?\*/)'
    r'|(?P<badcomment>/\*)'
    r'|(?P<quoted>"(?:\\.|""|[^"\\])*"|\'(?:\\.|\'\'|[^\'\\])*\'|`(?:``|[^`])*`)'
    r'|(?P<quotedparameter>\$`(?:``|[^`])*`)'
    r'|(?P<badquote>["\'`]|\$`)'
    r'|(?P<parameter>\$[A-Za-z0-9_]+)'
    r'|(?P<badparameter>\$)'
    r'|(?P<word>[A-Za-z_][A-Za-z0-9_]*)'
    r'|(?P<space>[ \t\n\r\x0b\x0c\x1c-\x1f]+)'
    r'|(?P<symbol>.)', re.DOTALL)
_TOKEN_ERRORS = {'badcomment': 'Unterminated Cypher comment',
                 'badquote': 'Unterminated Cypher string or identifier',
                 'badparameter': 'Invalid Cypher parameter token'}


def cypher_tokens(query):
    """Lex enough Cypher to keep data out of identifiers, comments and strings.

    Identical to reference_cypher_tokens; non-ASCII text uses it directly
    because str.isalpha/isalnum/isspace have Unicode rules.
    """
    if not query.isascii():
        yield from reference_cypher_tokens(query)
        return
    length = len(query)
    for match in _ASCII_TOKEN.finditer(query):
        kind, value = match.lastgroup, match.group()
        if kind in _TOKEN_ERRORS:
            raise ValueError(_TOKEN_ERRORS[kind])
        if kind == 'quoted' or kind == 'quotedparameter':
            end = match.end()
            if end < length and query[end] == value[-1]:
                raise ValueError('Unterminated Cypher string or identifier')
            if kind == 'quotedparameter':
                kind = 'parameter'
        yield kind, value


def reference_cypher_tokens(query):
    """Lex enough Cypher to keep data out of identifiers, comments and strings."""
    offset = 0
    while offset < len(query):
        start = offset
        ch = query[offset]
        if query.startswith("//", offset):
            ends = [end for end in (query.find("\n", offset), query.find("\r", offset)) if end >= 0]
            offset = min(ends) if ends else len(query)
            kind = "comment"
        elif query.startswith("/*", offset):
            # Cypher.g4 uses non-nested block comments. Treating nested openers
            # specially could hide an updating clause from this validation.
            end = query.find("*/", offset + 2)
            if end < 0:
                raise ValueError("Unterminated Cypher comment")
            offset = end + 2
            kind = "comment"
        elif ch in "\"'`" or (ch == "$" and query[offset:offset + 2] == "$`"):
            parameter = ch == "$"
            if parameter:
                offset += 1
                ch = "`"
            offset += 1
            while offset < len(query):
                if query[offset] == "\\" and ch != "`":
                    offset += 2
                elif query[offset] == ch:
                    offset += 1
                    if offset < len(query) and query[offset] == ch:
                        offset += 1
                    else:
                        break
                else:
                    offset += 1
            else:
                raise ValueError("Unterminated Cypher string or identifier")
            kind = "parameter" if parameter else "quoted"
        elif ch == "$":
            offset += 1
            while offset < len(query) and (query[offset].isalnum() or query[offset] == "_"):
                offset += 1
            if offset == start + 1:
                raise ValueError("Invalid Cypher parameter token")
            kind = "parameter"
        elif ch.isalpha() or ch == "_":
            offset += 1
            while offset < len(query) and (query[offset].isalnum() or query[offset] == "_"):
                offset += 1
            kind = "word"
        elif ch.isspace():
            offset += 1
            while offset < len(query) and query[offset].isspace():
                offset += 1
            kind = "space"
        else:
            offset += 1
            kind = "symbol"
        yield kind, query[start:offset]


def parameter_name(token):
    return token[2:-1].replace("``", "`") if token.startswith("$`") else token[1:]


def normalized_type(type_name):
    if not isinstance(type_name, str):
        raise ValueError("Parameter type must be a string")
    kind = re.sub(r"\s+", "", type_name).upper()
    if kind.startswith("LIST<") and kind.endswith(">"):
        kind = normalized_type(kind[5:-1]) + "[]"
    elif kind.endswith("[]"):
        kind = normalized_type(kind[:-2]) + "[]"
    elif kind not in {"BOOL", "BOOLEAN", "INT8", "INT16", "INT32", "INT64", "INT128",
                      "UINT8", "UINT16", "UINT32", "UINT64", "FLOAT", "DOUBLE",
                      "STRING", "DATE", "TIMESTAMP", "INTERVAL"}:
        raise ValueError(f"Unsupported parameter type for specialization: {type_name}")
    return "BOOL" if kind == "BOOLEAN" else kind


def cypher_string_literal(value):
    """Encode a string for NeuG's Cypher lexer, not for a JSON parser.

    Cypher.g4 accepts raw Unicode/control characters inside quotes. Its
    StringUtils::removeEscapedCharacters transformer removes one backslash;
    it does not interpret JSON escapes such as ``\\n`` or ``\\u2013``.
    Only the delimiter and literal backslash need escaping. A NUL cannot
    survive the query API's C-string boundary, and surrogate code points
    cannot be transmitted as UTF-8, so reject both instead of changing data.
    """
    if not isinstance(value, str):
        raise ValueError("Cypher string literal requires a string")
    if "\x00" in value:
        raise ValueError("NUL is not supported in a Cypher string literal")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Cypher string literal must contain valid Unicode scalar values") from exc
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def typed_literal(value, declared_type):
    """Render a value as an explicitly typed expression; never accept Cypher text."""
    kind = normalized_type(declared_type)
    type_text = json.dumps(kind)
    if value is None:
        return f"CAST(NULL, {type_text})"
    if kind.endswith("[]"):
        if not isinstance(value, list):
            raise ValueError(f"Expected a list for {kind}")
        elements = ", ".join(typed_literal(item, kind[:-2]) for item in value)
        return f"CAST([{elements}], {type_text})"
    if kind == "BOOL":
        if not isinstance(value, bool):
            raise ValueError("Expected a boolean for BOOL")
        literal = "true" if value else "false"
    elif re.fullmatch(r"U?INT(8|16|32|64|128)", kind):
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not re.fullmatch(r"[+-]?[0-9]+", str(value)):
            raise ValueError(f"Expected an integer for {kind}")
        number = int(value)
        bits = int(re.search(r"[0-9]+", kind).group())
        minimum = 0 if kind.startswith("U") else -(1 << (bits - 1))
        maximum = (1 << bits) - 1 if kind.startswith("U") else (1 << (bits - 1)) - 1
        if not minimum <= number <= maximum:
            raise ValueError(f"Integer out of range for {kind}")
        # A string cast also handles INT128 values beyond the parser's integer token.
        literal = json.dumps(str(number))
    elif kind in ("FLOAT", "DOUBLE"):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError(f"Expected a finite number for {kind}")
        try:
            number = float(value)
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"Expected a finite number for {kind}") from exc
        if not math.isfinite(number):
            raise ValueError(f"Expected a finite number for {kind}")
        literal = json.dumps(str(value))
    else:
        if not isinstance(value, str):
            raise ValueError(f"Expected a string value for {kind}")
        if kind == "DATE":
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(f"Invalid DATE parameter: {value!r}") from exc
        elif kind == "TIMESTAMP":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError(f"Invalid TIMESTAMP parameter: {value!r}") from exc
        elif kind == "INTERVAL" and not value.strip():
            raise ValueError("INTERVAL parameter must not be empty")
        literal = cypher_string_literal(value)
    return f"CAST({literal}, {type_text})"


def parameter_value(spec, name, value):
    """Legacy INTERVAL placeholders explicitly declare the numeric value's unit."""
    if normalized_type(spec["parameter_types"][name]) != "INTERVAL" or value is None:
        return value
    numeric = not isinstance(value, bool) and isinstance(value, (int, float, str)) and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", str(value))
    if not numeric:
        return value
    units = set()
    if name in spec.get("parameter_units", {}):
        units.add(spec["parameter_units"][name].upper())
    for substitution in spec.get("substitutions", []):
        if substitution["parameter"] == name:
            match = re.fullmatch(r"INTERVAL\s*\(\s*['\"]\{\}\s+([A-Za-z]+)['\"]\s*\)",
                                 substitution["text"], re.IGNORECASE)
            if match:
                units.add(match.group(1).upper())
    allowed = {unit + suffix for unit in ("YEAR", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND", "MILLISECOND", "MICROSECOND")
               for suffix in ("", "S")}
    if len(units) != 1 or not units.issubset(allowed):
        raise ValueError(f"Numeric INTERVAL parameter requires one explicit manifest unit: {name}")
    return str(value) + " " + next(iter(units))


def instantiate_query(source, spec, parameters, identity, specialize=False):
    types = spec.get("parameter_types", {})
    structural = set(spec.get("structural_parameters", []))
    missing = (set(types) | structural) - parameters.keys()
    if missing:
        raise ValueError(f"Missing parameters for {identity}: {sorted(missing)}")
    structural_values = {}
    for name in sorted(structural):
        value = parameters[name]
        if isinstance(value, bool) or not str(value).isdigit():
            raise ValueError(f"Structural path bound must be a nonnegative integer: {name}")
        structural_values[name] = str(int(value))
    query = source
    for replacement in spec.get("substitutions", []):
        old, name = replacement["text"], replacement["parameter"]
        if old not in query:
            raise ValueError(f"Substitution not found in {identity}: {old}")
        if name in structural:
            value = structural_values[name]
        else:
            if name not in types or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"Undeclared parameter: {name}")
            value = "$" + name
        query = query.replace(old, value, replacement.get("count", 1))
    if "{}" in query:
        raise ValueError(f"Unresolved placeholders in {identity}")
    if specialize:
        literals = {name: typed_literal(parameter_value(spec, name, parameters[name]), kind)
                    for name, kind in types.items()}
        rendered = []
        for kind, token in cypher_tokens(query):
            if kind == "parameter":
                name = parameter_name(token)
                if name not in literals:
                    raise ValueError(f"Undeclared runtime parameter in {identity}: {name}")
                token = literals[name]
            rendered.append(token)
        query = "".join(rendered)
        identity_values = {name: {"type": normalized_type(kind), "value": parameters[name]}
                           for name, kind in sorted(types.items())}
        signature = json.dumps([query, types, identity_values, structural_values], sort_keys=True, allow_nan=False)
    else:
        signature = json.dumps([query, types], sort_keys=True)
    return query, signature


def validate_structural_parameter_context(source, spec):
    """Only path bounds may need literal substitution to satisfy the parser.

    Their named relationship bindings are retained separately and excluded from
    materialization. Fixed bounds on other relationships remain legal. Never allow this escape hatch
    to turn an ordinary value predicate into a supposedly static constant.
    """
    structural = set(spec.get("structural_parameters", []))
    if not structural:
        return []
    query = source
    for replacement in spec.get("substitutions", []):
        query = query.replace(replacement["text"], "$" + replacement["parameter"],
                              replacement.get("count", 1))
    tokens = [(kind, token) for kind, token in cypher_tokens(query)
              if kind not in ("space", "comment")]
    stack, seen, affected, aliases = [], set(), set(), []
    for i, (kind, token) in enumerate(tokens):
        previous = tokens[i - 1][1] if i else ""
        if token in ("[", "(", "{") and kind == "symbol":
            relationship = token == "[" and previous == "-" and not stack
            alias = None
            if relationship and i + 1 < len(tokens) and tokens[i + 1][0] in ("word", "quoted"):
                alias = tokens[i + 1][1]
                if alias.startswith('`'):
                    alias = alias[1:-1].replace('``', '`')
                aliases.append(alias)
            stack.append({"open": token, "relationship": relationship, "star": False, "alias": alias})
        elif token in ("]", ")", "}") and kind == "symbol":
            if stack:
                stack.pop()
        elif token == "*" and stack and stack[-1]["relationship"]:
            stack[-1]["star"] = True
        elif kind == "parameter" and parameter_name(token) in structural:
            name = parameter_name(token)
            if not stack or not stack[-1]["relationship"] or not stack[-1]["star"] or previous not in ("*", "."):
                raise ValueError(f"Structural parameter {name} is not a relationship path bound")
            if not stack[-1]["alias"]:
                raise ValueError(f"Name the relationship carrying structural parameter {name} so its origin can be tracked")
            seen.add(name)
            affected.add(stack[-1]["alias"])
    if seen != structural:
        raise ValueError(f"Structural parameters lack a path-bound occurrence: {sorted(structural - seen)}")
    if any(aliases.count(alias) != 1 for alias in affected):
        raise ValueError("Structural-parameter relationship aliases must be unique across the query")
    return sorted(affected)


def require_runtime_independent_history(job):
    """Reject both new and historical inputs that erased parameter provenance."""
    metadata = job.get("history_metadata", {})
    if metadata.get("parameter_mode") == "specialized" or any(
            q.get("parameter_mode") == "specialized" for q in job.get("queries", [])):
        raise ValueError("Specialized history cannot generate index candidates: historical parameter values must remain runtime parameters. Re-prepare without --specialize-parameters.")
    if metadata.get("candidate_generation_allowed") is False:
        raise ValueError("This prepared history is for execution only, not candidate generation")
    for query in job.get("queries", []):
        if query.get("parameter_mode") == "shared" and "structural_parameters" not in query:
            raise ValueError("Prepared shared history lacks structural parameter provenance; re-prepare the original history")


def validate_candidate_parameter_independence(result):
    require_runtime_independent_history(result.get("input", {}))
    for candidate in result.get("candidates", []):
        if any(kind == "parameter" for kind, token in cypher_tokens(candidate["source_query"])):
            raise ValueError("Candidate build definition contains a runtime parameter: " + candidate.get("id", candidate.get("definition_key", "unknown")))


def validate_computation_source(query, identity):
    tokens = [(kind, token) for kind, token in cypher_tokens(query)
              if kind not in ("comment", "space")]
    words = [token.upper() for kind, token in tokens if kind == "word"]
    forbidden = {"ALTER", "ATTACH", "CALL", "COPY", "CREATE", "DELETE", "DETACH",
                 "DROP", "EXPORT", "FILL", "IMPORT", "INSTALL", "LOAD", "MERGE",
                 "REMOVE", "SET", "UNINSTALL"}
    if not words or words[0] not in {"MATCH", "OPTIONAL", "WITH", "UNWIND", "RETURN"} or "RETURN" not in words:
        raise ValueError(f"Computation source must be a read-only query with RETURN: {identity}")
    if forbidden.intersection(words):
        raise ValueError(f"Computation source is not read-only: {identity}")
    if any(token == ";" for _, token in tokens[:-1]):
        raise ValueError(f"Computation source must contain one read-only statement: {identity}")


def computation_registry(manifest, root):
    registry = dict(manifest.get("computation_sources", {}))
    associations = {}
    for template, spec in manifest["templates"].items():
        associated = []
        for entry in spec.get("computation_sources", []):
            if isinstance(entry, dict):
                entry = dict(entry)
                name = entry.pop("id")
                if name in registry and registry[name] != entry:
                    raise ValueError(f"Conflicting computation source: {name}")
                registry[name] = entry
            else:
                name = entry
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name):
                raise ValueError(f"Invalid computation source ID: {name}")
            associated.append(name)
        associations[template] = associated
    source_texts, order, active, visited = {}, [], set(), set()

    def visit(name):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name):
            raise ValueError(f"Invalid computation source ID: {name}")
        if name in active:
            raise ValueError(f"Cycle in computation source dependencies: {name}")
        if name in visited:
            return
        if name not in registry:
            raise ValueError(f"Unknown computation source dependency: {name}")
        spec = registry[name]
        if not isinstance(spec, dict) or not isinstance(spec.get("depends_on", []), list):
            raise ValueError(f"Invalid computation source declaration: {name}")
        path = (root / spec["file"]).resolve()
        source = path.read_text(encoding="utf-8")
        if digest(source) != spec["sha256"]:
            raise ValueError(f"Computation source changed: {name}; verify provenance")
        validate_computation_source(source, name)
        for parameter, kind in spec.get("parameter_types", {}).items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parameter):
                raise ValueError(f"Invalid computation source parameter: {name}/{parameter}")
            normalized_type(kind)
        probe = {parameter: None for parameter in spec.get("parameter_types", {})}
        probe.update({parameter: 0 for parameter in spec.get("structural_parameters", [])})
        prepared, _ = instantiate_query(source, spec, probe, name)
        validate_computation_source(prepared, name)
        undeclared = {parameter_name(token) for kind, token in cypher_tokens(prepared)
                      if kind == "parameter"} - spec.get("parameter_types", {}).keys()
        if undeclared:
            raise ValueError(f"Undeclared computation source parameters in {name}: {sorted(undeclared)}")
        # A hash-bound original SET can supply a safe endpoint source without
        # assuming one physical relationship per endpoint pair. Keep the old
        # read-only declaration and its file hash as provenance, not as the
        # implementation of the original update.
        provenance = spec.get("provenance", {})
        if (provenance.get("file") and provenance.get("sha256") and
                not spec.get("parameter_types") and not spec.get("depends_on")):
            original_text = (root / provenance["file"]).read_text(encoding="utf-8")
            if digest(original_text) != provenance["sha256"]:
                raise ValueError(f"Original computation producer changed: {name}")
            if any(kind == "word" and token.upper() == "SET"
                   for kind, token in cypher_tokens(original_text)):
                if __package__:
                    from .index_terminal_source_normalization import derive_terminal_edge_source
                    from .rewrite_index_query import Unsupported
                else:
                    # Run as a script: import through the package, as the helper does.
                    import sys
                    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                    from myscripts.index_terminal_source_normalization import derive_terminal_edge_source
                    from myscripts.rewrite_index_query import Unsupported
                spec = dict(spec)
                registry[name] = spec
                try:
                    derived = derive_terminal_edge_source(original_text,
                        expected_sha256=provenance["sha256"])
                except Unsupported as error:
                    spec["automatic_source_normalization"] = {
                        "status": "unsupported", "reason": str(error),
                        "original_sha256": provenance["sha256"]}
                else:
                    projection = spec.get("catalog_projections", [])
                    expected = {"kind": "edge", "relationship_type": derived["carrier"]["relationship_type"],
                                "property": derived["property"], "key_columns": [0, 1], "value_column": 2}
                    if (len(projection) != 1 or not projection[0].get("type") or
                            any(projection[0].get(key) != value for key, value in expected.items())):
                        raise ValueError(f"Original SET and declared source outputs disagree: {name}")
                    spec["declared_readonly_source"] = {"file": spec["file"], "sha256": spec["sha256"],
                        "cypher": source, "required_constraints": spec.get("required_constraints", {})}
                    spec["automatic_source_normalization"] = {key: value for key, value in derived.items()
                                                              if key != "cypher"}
                    constraints = dict(spec.get("required_constraints", {}))
                    if "unique_relationship_endpoints" in constraints:
                        constraints["unique_relationship_endpoints"] = [relation for relation in
                            constraints["unique_relationship_endpoints"]
                            if relation != derived["carrier"]["relationship_type"]]
                    spec["required_constraints"] = constraints
                    source = derived["cypher"]
                    validate_computation_source(source, name)
        source_texts[name] = source
        active.add(name)
        for dependency in spec.get("depends_on", []):
            visit(dependency)
        active.remove(name)
        visited.add(name)
        order.append(name)

    for name in registry:
        visit(name)
    for template, names in associations.items():
        parent = manifest["templates"][template]
        parent_types = parent.get("parameter_types", {})
        parent_structural = set(parent.get("structural_parameters", []))
        checked = set()

        def check(name):
            if name in checked:
                return
            if name not in registry:
                raise ValueError(f"Unknown computation source: {name}")
            checked.add(name)
            spec = registry[name]
            for parameter, kind in spec.get("parameter_types", {}).items():
                if parameter not in parent_types or normalized_type(parent_types[parameter]) != normalized_type(kind):
                    raise ValueError(f"Computation source parameter is not a declared parent subset: {template}/{name}/{parameter}")
            if not set(spec.get("structural_parameters", [])).issubset(parent_structural):
                raise ValueError(f"Computation source structural parameters are not a parent subset: {template}/{name}")
            for dependency in spec.get("depends_on", []):
                check(dependency)
        for name in names:
            check(name)
        associations[template] = [name for name in order if name in checked]
    return registry, source_texts, associations


def append_computation_queries(job, registry, source_texts, associations, specialize,
                               parent_specs):
    """Source computations reference business arrivals without creating new arrivals."""
    if not registry:
        return
    instances, cache = {}, {}
    for parent in list(job["queries"]):
        for execution in parent["executions"]:
            template = execution["template"]
            parameters = execution["parameters"]
            dependency_ids = {}
            for name in associations.get(template, []):
                spec = registry[name]
                if not specialize:
                    validate_structural_parameter_context(source_texts[name], spec)
                source_parameters = parameters
                if specialize:
                    source_parameters = dict(parameters)
                    for parameter in spec.get("parameter_types", {}):
                        # Preserve the parent's declared parameter semantics, e.g.
                        # legacy numeric INTERVAL values with explicit HOURS units.
                        source_parameters[parameter] = parameter_value(
                            parent_specs[template], parameter, parameters[parameter])
                selected = set(spec.get("structural_parameters", []))
                if specialize:
                    selected.update(spec.get("parameter_types", {}))
                values = {key: source_parameters[key] for key in sorted(selected)}
                dependencies = [dependency_ids[key] for key in spec.get("depends_on", [])]
                cache_key = (name, json.dumps(values, sort_keys=True, allow_nan=False), tuple(dependencies))
                if cache_key not in cache:
                    query, signature = instantiate_query(source_texts[name], spec,
                                                         source_parameters, name, specialize)
                    if dependencies:
                        signature = json.dumps([signature, dependencies])
                    key = (name, signature)
                    instance = instances.setdefault(key, {
                        "id": "computation-" + name + "-" + digest(signature)[:12],
                        "role": "computation_source",
                        "parameter_mode": "specialized" if specialize else "shared",
                        "computation_source_id": name,
                        "cypher": query,
                        "parameter_types": spec.get("parameter_types", {}),
                        "structural_parameters": sorted(spec.get("structural_parameters", [])),
                        "structural_parameter_relationships": (validate_structural_parameter_context(source_texts[name], spec)
                                                               if not specialize else []),
                        "executions": [],
                        "templates": [],
                        "workload_query_ids": [],
                        "depends_on": [],
                        "origin": spec.get("origin", "manifest.computation_sources"),
                        "provenance": {"declaration": spec.get("provenance", {}),
                                       **{key: spec[key] for key in
                                          ("file", "sha256", "parameter_types", "parameter_units", "substitutions", "structural_parameters")
                                          if key in spec}},
                        "computation_source_spec": spec,
                        "source_versions": {name: spec["sha256"]},
                    })
                    cache[cache_key] = instance
                instance = cache[cache_key]
                dependency_ids[name] = instance["id"]
                parent_sources = parent.setdefault("computation_source_query_ids", [])
                if instance["id"] not in parent_sources:
                    parent_sources.append(instance["id"])
                for dependency in spec.get("depends_on", []):
                    dependency_id = dependency_ids[dependency]
                    if dependency_id not in instance["depends_on"]:
                        instance["depends_on"].append(dependency_id)
                if parent["id"] not in instance["workload_query_ids"]:
                    instance["workload_query_ids"].append(parent["id"])
                if template not in instance["templates"]:
                    instance["templates"].append(template)
    for instance in instances.values():
        for field in ("workload_query_ids", "templates", "depends_on"):
            instance[field].sort()
    for parent in job["queries"]:
        if "computation_source_query_ids" in parent:
            parent["computation_source_query_ids"].sort()
    job["queries"].extend(sorted(instances.values(), key=lambda item: item["id"]))


def prepare(history, manifest_path, config_path, compact_history=False,
            window_seconds=1, specialize_parameters=False):
    """Pinned source text + explicit substitutions preserve parameter provenance."""
    manifest_path, config_path = Path(manifest_path), Path(config_path)
    manifest, job = read_json(manifest_path), read_json(config_path)
    root = (manifest_path.parent / manifest.get("root", ".")).resolve()
    schema = (config_path.parent / job["schema"]).resolve()
    job["schema"] = str(schema)
    job["schema_sha256"] = hashlib.sha256(schema.read_bytes()).hexdigest()
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, int) or window_seconds < 1:
        raise ValueError("window_seconds must be a positive integer")
    window_us = window_seconds * 1000000
    templates = manifest["templates"]
    registry, computation_texts, associations = computation_registry(manifest, root)
    groups, skipped, record_ids = {}, [], set()
    source_cache, variant_cache, execution_buckets = {}, {}, {}
    structural_relationships = {}
    windows, query_windows = {}, {}
    first_arrival = last_arrival = previous_arrival = None
    timestamp_mode = None
    arrivals_out_of_order = input_records = workload_records = execution_count = 0
    offered_rates, load_phases = set(), {}
    for line, row in enumerate(history_rows(history), 1):
        input_records += 1
        if not isinstance(row, dict):
            raise ValueError(f"History row {line} must be an object")
        record_id = str(row.get("execution_id") or f"row-{line}")
        if record_id in record_ids:
            raise ValueError(f"Duplicate execution_id: {record_id}")
        record_ids.add(record_id)
        phase = row.get("phase", "performance")
        if phase not in ("", "performance", "execution"):
            skipped.append({"record": record_id, "reason": f"excluded phase: {phase}"})
            continue
        template_id = row.get("template_id") or row.get("query")
        template_id = manifest.get("aliases", {}).get(template_id, template_id)
        if template_id not in templates:
            raise ValueError(
                f"Unknown template {template_id!r}; add its version to the manifest"
            )
        spec = templates[template_id]
        if template_id not in source_cache:
            source = (root / spec["file"]).read_text(encoding="utf-8")
            if digest(source) != spec["sha256"]:
                raise ValueError(
                    f"Template changed: {template_id}; verify its history provenance"
                )
            source_cache[template_id] = source
            if not specialize_parameters:
                structural_relationships[template_id] = validate_structural_parameter_context(source, spec)
        source = source_cache[template_id]
        parameters = row.get("parameters", {})
        if isinstance(parameters, str):
            parameters = json.loads(parameters)
        if not isinstance(parameters, dict):
            raise ValueError(f"parameters must be an object: {record_id}")
        types = spec.get("parameter_types", {})
        structural = set(spec.get("structural_parameters", []))
        missing = (set(types) | structural) - parameters.keys()
        if missing:
            raise ValueError(f"Missing parameters for {record_id}: {sorted(missing)}")
        values = {name: parameters[name] for name in sorted(structural | (set(types) if specialize_parameters else set()))}
        variant = (template_id, json.dumps(values, sort_keys=True, allow_nan=False))
        if variant not in variant_cache:
            query, signature = instantiate_query(source, spec, parameters, template_id,
                                                 specialize_parameters)
            if associations.get(template_id):
                # Equivalent query text with different declared source provenance
                # must not donate unrelated executions to a source computation.
                signature = json.dumps([signature, associations[template_id]])
            variant_cache[variant] = (query, signature, digest(signature)[:12])
        query, signature, signature_id = variant_cache[variant]
        group = groups.setdefault(
            signature,
            {
                "id": f"{template_id}-{signature_id}",
                "role": "workload",
                "parameter_mode": "specialized" if specialize_parameters else "shared",
                "templates": [],
                "cypher": query,
                "parameter_types": types,
                "structural_parameters": sorted(structural),
                "structural_parameter_relationships": structural_relationships.get(template_id, []),
                "executions": [],
                "source_versions": {},
            },
        )
        group["source_versions"][template_id] = spec["sha256"]
        if template_id not in group["templates"]:
            group["templates"].append(template_id)
        count = row.get("count", 1)
        if isinstance(count, bool) or not str(count).isdigit() or int(count) < 1:
            raise ValueError(f"count must be a positive integer: {record_id}")
        count = int(count)
        workload_records += 1
        execution_count += count
        timed = row.get("arrival_time") not in (None, "")
        if timestamp_mode is not None and timestamp_mode != timed:
            raise ValueError("Workload records must either all have arrival_time or all omit it")
        timestamp_mode = timed
        stamp = window = None
        if timed:
            stamp = arrival_microseconds(row["arrival_time"])
            if previous_arrival is not None and stamp < previous_arrival:
                arrivals_out_of_order += 1
            previous_arrival = stamp
            first_arrival = stamp if first_arrival is None else min(first_arrival, stamp)
            last_arrival = stamp if last_arrival is None else max(last_arrival, stamp)
            window = stamp // window_us
            entry = windows.setdefault(window, {"records": 0, "executions": 0})
            entry["records"] += 1
            entry["executions"] += count
            per_query = query_windows.setdefault(signature, {})
            per_query[window] = per_query.get(window, 0) + count
        if "offered_qps" in row:
            rate = row["offered_qps"]
            if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
                raise ValueError(f"offered_qps must be positive and finite: {record_id}")
            offered_rates.add(rate)
        if "load_phase" in row:
            phase_name = row["load_phase"]
            if not isinstance(phase_name, str):
                raise ValueError(f"load_phase must be a string: {record_id}")
            load_phases[phase_name] = load_phases.get(phase_name, 0) + count
        execution = {"id": record_id, "template": template_id,
                     "parameters": parameters, "count": count}
        if timed:
            execution["arrival_time"] = arrival_text(stamp)
        if compact_history:
            param_key = json.dumps(parameters, sort_keys=True, separators=(",", ":"), allow_nan=False)
            bucket = (signature, template_id, param_key, window)
            if bucket not in execution_buckets:
                execution["id"] = "bucket-" + digest(json.dumps(bucket))
                execution["records"] = 0
                execution["count"] = 0
                if timed:
                    execution.pop("arrival_time")
                    execution["window_start"] = arrival_text(window * window_us)
                    execution["first_arrival"] = execution["last_arrival"] = arrival_text(stamp)
                execution_buckets[bucket] = execution
                group["executions"].append(execution)
            aggregate = execution_buckets[bucket]
            aggregate["count"] += count
            aggregate["records"] += 1
            if timed:
                text = arrival_text(stamp)
                aggregate["first_arrival"] = min(aggregate["first_arrival"], text)
                aggregate["last_arrival"] = max(aggregate["last_arrival"], text)
        else:
            group["executions"].append(execution)
    for signature, group in groups.items():
        group["id"] = min(group["templates"]) + "-" + digest(signature)[:12]
        if timestamp_mode:
            group["arrival_windows"] = [
                {"window_start": arrival_text(w * window_us), "executions": count}
                for w, count in sorted(query_windows.get(signature, {}).items())
            ]
    job["queries"] = sorted(groups.values(), key=lambda q: q["id"])
    for query in job["queries"]:
        query["templates"].sort()
        query["executions"].sort(key=lambda e: e["id"])
    append_computation_queries(job, registry, computation_texts, associations,
                               specialize_parameters, templates)
    job["history_metadata"] = {
        "source": str(Path(history).resolve()),
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256(config_path.read_bytes()).hexdigest(),
        "skipped": skipped,
        "candidate_generation_allowed": not specialize_parameters,
        "candidate_parameter_policy": "runtime_independent",
        "parameter_policy": ("execution only; historical values must not be used to generate candidates"
                             if specialize_parameters else
                             "shared; runtime values never enter materialized expressions"),
        "parameter_mode": "specialized" if specialize_parameters else "shared",
        "computation_source_instances": sum(q.get("role") == "computation_source" for q in job["queries"]),
        "frequency_policy": "sum explicit counts; warmup/setup excluded",
        "input_records": input_records,
        "workload_records": workload_records,
        "execution_count": execution_count,
        "compact_history": compact_history,
        "retained_execution_records": sum(len(q["executions"]) for q in job["queries"]),
    }
    if timestamp_mode:
        window_count = last_arrival // window_us - first_arrival // window_us + 1
        job["history_metadata"]["arrival_summary"] = {
            "first_arrival": arrival_text(first_arrival),
            "last_arrival": arrival_text(last_arrival),
            "window_seconds": window_seconds,
            "window_range_start": arrival_text(first_arrival // window_us * window_us),
            "window_range_end": arrival_text((last_arrival // window_us + 1) * window_us),
            "window_count": window_count,
            "out_of_order_records": arrivals_out_of_order,
            "average_window_qps": execution_count / (window_count * window_seconds),
            "peak_window_qps": max(w["executions"] for w in windows.values()) / window_seconds,
            "offered_qps_values": sorted(offered_rates),
            "load_phase_executions": dict(sorted(load_phases.items())),
            "rate_policy": "UTC-aligned complete windows; edge windows use the full denominator; missing windows have zero arrivals; offline input rates, not database throughput",
            "windows": [
                {"window_start": arrival_text(w * window_us), **entry,
                 "qps": entry["executions"] / window_seconds}
                for w, entry in sorted(windows.items())
            ],
        }
    return job


def code(text):
    """Inline code that remains valid even when Cypher contains backticks."""
    text = str(text).replace("\n", " ").replace("|", "\\|")
    longest = max((len(x) for x in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    return fence + " " + text + " " + fence


def block(text):
    longest = max((len(x) for x in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}cypher\n{text.strip()}\n{fence}"


def expr(e, aliases=None):
    text = e["cypher"]
    for binding, name in (aliases or {}).items():
        text = text.replace(
            "`" + binding.replace("`", "``") + "`", "`" + name.replace("`", "``") + "`"
        )
    return text


def col_expression(column):
    kind = column["kind"]
    arg = expr(column["expression"]) if "expression" in column else "*"
    if column.get("distinct"):
        arg = "DISTINCT " + arg
    return {
        0: arg,
        1: "COUNT(*)",
        2: f"COUNT({arg})",
        3: f"SUM({arg})",
        4: f"AVG({arg})",
        5: arg,
        6: f"MIN({arg})",
        7: f"MAX({arg})",
        8: f"COUNT(DISTINCT {arg})",
    }[kind]


def recovery_text(rec, use, ids):
    if use.get('label_partition'):
        labels = ', '.join(use['label_partition']['covered_labels'])
        return ('Branch by the label of the graph key: ' + labels + ' read the materialized count, other labels run the original OPTIONAL COUNT; '
                'SUM at the original grouping boundary, keeping the multiplicity of each upstream row')
    if use.get('demand_domain_read'):
        return ('Choose the directed materialized count on the bound relationship by START_NODE/END_NODE; '
                'the unchosen direction runs the original OPTIONAL COUNT; SUM at the original grouping boundary')
    refs = []
    for read_no in rec["reads"]:
        read = use["reads"][read_no]
        per_read = set()
        for key in rec["required_columns"]:
            if key in read["columns"]:
                ref = f"{ids[use['definitions'][read_no]]}.value_{read['columns'][key]}"
                if ref not in per_read:
                    refs.append(ref)
                    per_read.add(ref)
    a = refs[0] if refs else "the original computation"
    outside = (
        expr(rec["outside_expression"], use.get("aliases"))
        if "outside_expression" in rec
        else ""
    )
    rule = rec["rule"]
    if rule in ("R2a", "R2b"):
        result = f"SUM₀({a})"
    elif rule == "R2c":
        result = f"SUM₀({a} × indicator({outside} IS NOT NULL))"
    elif rule == "R3a":
        result = f"SUM({a})"
    elif rule in ("R3b", "R3c"):
        result = f"SUM({a} × {outside})"
    elif rule == "R4a":
        result = f"SUM({a}) / SUM({refs[1]}); NULL when the denominator is 0"
    elif rule == "R7":
        result = "SUM₀(" + " × ".join(refs) + "); each OPTIONAL count factor is 1 when nothing matches"
    elif rule in ("MIN_MERGE", "MAX_MERGE"):
        result = f"{rule.split('_')[0]}({a})"
    elif rule == "DISTINCT_SAME_KEY":
        result = f"read {a} of the same key; once per original group, keeping the no-match branch"
    elif rule == "R9min":
        result = f"MIN({a})"
    elif rule == "R9max":
        result = f"MAX({a})"
    elif rule == "R2distinct":
        result = f"MAX({a}); empty counts become 0; only for proven plans whose final grouping fixes all storage keys"
    else:
        result = rule
    return result


def source_query_id(source, queries, required=True):
    if source in queries:
        return source
    matches = [key for key in queries if source.startswith(key + "/")]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous query ID prefixes for source: {source}")
    if not matches and required:
        raise ValueError(f"Usage source has no input query: {source}")
    return matches[0] if matches else None


def source_resolver(queries):
    @lru_cache(maxsize=None)
    def resolve(source, required=True):
        return source_query_id(source, queries, required)
    return resolve


def annotate_workload(result):
    """Associate arrivals with a union of source queries, never a sum of uses."""
    job = result["input"]
    queries = {q["id"]: q for q in job["queries"]}
    resolve_source = source_resolver(queries)
    if len(queries) != len(job["queries"]):
        raise ValueError("Duplicate input query IDs")
    workload = {key: q for key, q in queries.items()
                if q.get("role", "workload") != "computation_source"}
    counts = {key: sum(e["count"] for e in q["executions"])
              for key, q in workload.items()}
    associated = {}
    for key, query in queries.items():
        parents = {key} if key in workload else set(query.get("workload_query_ids", []))
        if not parents.issubset(workload):
            raise ValueError(f"Computation source references an unknown workload query: {key}")
        if key not in workload and query.get("executions"):
            raise ValueError(f"Computation sources must not add workload executions: {key}")
        associated[key] = parents
    related = {c["definition_key"]: set() for c in result["candidates"]}
    related_sources = {key: set() for key in related}
    covered_queries = set()
    for use in result["uses"]:
        source = use["source"]
        qid = resolve_source(source)
        covered_queries.update(associated[qid])
        for key in set(use["definitions"]):
            if key not in related:
                raise ValueError(f"Usage references an unknown candidate: {key}")
            related[key].update(associated[qid])
            related_sources[key].add(qid)
    per_candidate = []
    for key, qids in related.items():
        windows = {}
        for qid in qids:
            for w in queries[qid].get("arrival_windows", []):
                start = w["window_start"]
                windows[start] = windows.get(start, 0) + w["executions"]
        item = {"definition_key": key, "query_ids": sorted(qids),
                "source_query_ids": sorted(related_sources[key]),
                "templates": sorted({t for qid in qids for t in queries[qid]["templates"]}),
                "execution_count": sum(counts[qid] for qid in qids)}
        if "arrival_summary" in job.get("history_metadata", {}):
            item["arrival_windows"] = [{"window_start": w, "executions": n}
                                       for w, n in sorted(windows.items())]
        per_candidate.append(item)
    result["candidate_workload"] = per_candidate
    result["workload_summary"] = {
        "query_variants": len(workload),
        "enumeration_queries": len(queries),
        "computation_source_instances": len(queries) - len(workload),
        "execution_count": sum(counts.values()),
        "queries_with_candidate": len(covered_queries),
        "executions_with_candidate": sum(counts[q] for q in covered_queries),
        "logical_candidate_count": len({c.get("logical_definition_key", c["definition_key"])
                                        for c in result["candidates"]}),
        "physical_candidate_count": len(result["candidates"]),
        "frequency_policy": "Union associated workload query variants once per candidate and once for total coverage; computation sources add no arrivals; alternative usages and repeated reads do not multiply frequency; coverage includes declared source computations",
    }
    search = result.get("query_search")
    if search is None:
        search = result.get("coverage", [])
        scope = "legacy coverage stages"
    else:
        scope = "query_search totals"
    result["workload_summary"]["search_work"] = {
        "scope": scope,
        "generated": sum(row.get("generated", 0) for row in search),
        "combinations": sum(row.get("combinations", 0) for row in search),
        "truncated_queries": sum(bool(row.get("truncated")) for row in search),
    }


class ReportLines:
    """Write exactly the old newline-joined report without retaining its text."""
    def __init__(self, output):
        self.output = output
        self.first = True

    def append(self, value):
        if not self.first:
            self.output.write("\n")
        self.output.write(value)
        self.first = False

    def __iadd__(self, values):
        for value in values:
            self.append(value)
        return self


def render(result, max_uses=8, output=None):
    annotate_workload(result)
    job = result["input"]
    queries = {q["id"]: q for q in job["queries"]}
    resolve_source = source_resolver(queries)
    query_counts = {key: sum(e["count"] for e in query["executions"])
                    for key, query in queries.items()}
    stage_counts = {key: sum(query_counts[parent] for parent in set(query.get("workload_query_ids", [])))
                    if query.get("role") == "computation_source" else query_counts[key]
                    for key, query in queries.items()}
    ids = {
        c["definition_key"]: "I-" + digest(c["definition_key"])[:16]
        for c in result["candidates"]
    }
    if len(set(ids.values())) != len(ids):
        raise ValueError("Candidate ID hash collision")
    uses_by_candidate = {key: [] for key in ids}
    for use in result["uses"]:
        for key in set(use["definitions"]):
            uses_by_candidate[key].append(use)

    @lru_cache(maxsize=None)
    def stage_label(source):
        query_id = resolve_source(source, required=False)
        if query_id is None:
            return source
        query = queries[query_id]
        label = ", ".join(query["templates"])
        if query.get("role") == "computation_source":
            label += " / computation source " + query["computation_source_id"]
        if source == query_id:
            return label
        suffix = source[len(query_id) + 1 :].split("/")
        if len(suffix) == 2 and all(p.isdigit() for p in suffix):
            return (label
                    + f" / branch {int(suffix[0])+1} / query part {int(suffix[1])+1}")
        return label + " / " + "/".join(suffix)

    status = {
        "candidates": "candidates produced",
        "no_candidate": "no candidate",
        "not_applicable": "no replaceable path",
        "unsupported": "not supported yet",
        "bind_error": "bind failed",
        "error": "failed",
    }
    executions = sum(query_counts.values())
    workload = result["workload_summary"]
    candidate_workload = {c["definition_key"]: c for c in result["candidate_workload"]}
    lines = ReportLines(output) if output is not None else []
    lines += [
        "# BI history index candidate report",
        "",
        f"The input has {workload['query_variants']} merged workload query variants, {workload['computation_source_instances']} linked computation sources and {executions} executions, giving {workload['logical_candidate_count']} logical computations and {len(ids)} physical candidate definitions.",
        "",
        f"History executions of workload queries for which at least one query part (of the query or of its declared computation sources) has a candidate: {workload['executions_with_candidate']}, counted over the union of workload query variants; alternative plans are not counted twice. This does not mean every stage of these queries is covered.",
        "",
        "Validation scope: the semantic checks of the candidates rely on the data model, uniqueness, non-NULL, finite-path and storage contracts declared in the input; the actual data model must guarantee these contracts, and history samples cannot establish them. That the source queries bind only shows that the compiler accepts them; it does not mean every candidate has been executed and validated.",
        "",
        "Supported: complete optional path summaries, MIN/MAX merges, DISTINCT aggregates over complete groups, and existence replacements that keep the deduplicated input; local DISTINCT counts are not added. The WHERE attached to an OPTIONAL may read vertices bound in the same pattern; general scalar correlation outside the pattern is still unsupported.",
        "Per-candidate execution equivalence: not verified. Performance and index benefit: not measured. Existing execution regressions cover only their own test cases and do not replace the execution validation of each candidate in this report. Logical/physical candidate counts and history coverage frequencies are not the number of effective indexes, nor a proven benefit.",
        "",
        "Summary, DISTINCT count and extremum recovery each rest on the constraint proof of the concrete plan. Outer references of an OPTIONAL are verified rule by rule: direction-partitioned reads support pure outer guards, and other correlated predicates are not admitted on that basis.",
        "",
    ]
    if job.get("history_metadata", {}).get("parameter_mode") == "specialized":
        lines += ["History-specialized input: usable only for execution validation; it does not meet the parameter-independence requirement of the current candidate generation.", ""]
    else:
        lines += ["Candidate parameter policy: construction does not depend on runtime parameters. History parameters stay in the execution records, and parameter filters/computations stay in the online query; literals fixed by the template and fixed hop ranges may enter candidates.", ""]
    search = workload["search_work"]
    lines += [f"Search effort: {search['generated']} generation checks and {search['combinations']} combination checks; statistics scope {search['scope']}. Candidate usage plans are not counted as search effort.", ""]
    arrival = job.get("history_metadata", {}).get("arrival_summary")
    if arrival and arrival.get("normalization_only"):
        lines += ["## Benchmark frequency weights", "",
                  "The history has no arrival times; a weight is the execution count divided by the total execution count. "
                  "The time-window fields only normalize the cost interface; they are not real arrival rates or throughput.", ""]
    elif arrival:
        lines += [
            "## Arrival load",
            "",
            f"Input arrivals from {arrival['first_arrival']} to {arrival['last_arrival']}; counted over complete UTC-aligned windows of {arrival['window_seconds']} seconds.",
            "",
            f"Average window arrival rate {arrival['average_window_qps']:.3f}/s, peak window arrival rate {arrival['peak_window_qps']:.3f}/s. The first and last windows use the full window as denominator; empty windows in between count as zero.",
            "",
            "These values describe the arrival load of the input history, not database execution throughput or enumerator speed.",
            "",
            ("Declared input arrival rates: " + ", ".join(str(r) for r in arrival["offered_qps_values"]) + " /s."
             if arrival["offered_qps_values"] else "The input declares no target arrival rate."),
            "",
            f"{job['history_metadata']['workload_records']} original workload records, {job['history_metadata']['retained_execution_records']} retained frequency records; {arrival['out_of_order_records']} out-of-order records, assigned to windows by time.",
            "",
        ]
    lines += ["## Query stage coverage", "",
              "| Query / stage | Status | Candidates | Truncated | Reason | Pruned early |",
              "|---|---|---:|---|---|---|"]
    translations = {
        "storage_unavailable": "no storage carrier available",
        "shared_binding_hidden": "join binding missing",
        "bound_edge_hidden": "upstream edge binding not recoverable",
        "edge_reuse_not_excluded": "cannot exclude invalid edge reuse",
        "unreadable_filter": "remaining filter lacks fields",
        "unreadable_optional_filter": "optional filter lacks fields",
        "optional_filter_not_uniform": "optional filter not uniform per key",
        "unreadable_grouping": "grouping lacks fields",
        "missing_aggregate_recovery": "no complete aggregate recovery",
        "unreadable_output": "output lacks fields",
        "unreadable_post_expression": "later computation lacks fields",
        "overlapping_edges": "overlapping covered edges",
        "optional_key_not_bound": "optional path storage key not bound",
    }
    for row in result["coverage"]:
        reasons = list(row.get("reasons", []))
        if row["status"] == "no_candidate" and row.get("rejections"):
            reasons = [
                translations.get(k, k) + f" ({v} checks)"
                for k, v in sorted(
                    row["rejections"].items(), key=lambda kv: (-kv[1], kv[0])
                )[:3]
            ]
        lines.append(
            "| "
            + " | ".join(
                [
                    stage_label(row["source"]),
                    status[row["status"]],
                    str(row["candidates"]) if row["status"] in ("candidates", "no_candidate") else ("not applicable" if row["status"] == "not_applicable" else "not evaluated"),
                    ("yes" if row.get("truncated") else "no") if "truncated" in row else "—",
                    code("; ".join(reasons)) if reasons else "",
                    code("; ".join(translations.get(k, k) + f" ({v} times)"
                                   for k, v in sorted(row.get("pruned", {}).items())))
                    if row.get("pruned") else "",
                ]
            )
            + " |"
        )
    lines += [
        "",
        "Coverage status describes the support scope of the enumerator, not whether the original query can run. No candidate means that no complete replacement was proven within the constraints, storage capabilities and search scope of this run; truncated results are not guaranteed complete.",
        "",
        "## Candidate definitions",
        "",
    ]
    for candidate in result["candidates"]:
        key = candidate["definition_key"]
        uses = uses_by_candidate[key]
        stages = sorted({u["source"] for u in uses})
        lines += [f"### {ids[key]}", "", block(candidate["source_query"]), ""]
        if candidate.get("validation"):
            lines += ["Candidate validation record: " + code(json.dumps(candidate["validation"], ensure_ascii=False, sort_keys=True)), ""]
        lines += [f"Linked history executions: {candidate_workload[key]['execution_count']}, counted over the union of source query variants.", ""]
        labels = {n["binding"]: "/".join(n["labels"]) for n in candidate["nodes"]}
        lines += [
            "Storage keys: "
            + ", ".join(code(k) + " (" + labels[k] + ")" for k in candidate["keys"])
            + ".",
            "",
            "| Property column | Computation | Type |",
            "|---|---|---|",
        ]
        for i, col in enumerate(candidate["columns"]):
            lines.append(
                f"| value_{i} | {code(col_expression(col))} | {code(col['type'])} |"
            )
        if not candidate["columns"]:
            lines.append("| No computed column | Stores only keys or existence | — |")
        carrier_ids = sorted(
            {
                i
                for u in uses
                for no, k in enumerate(u["definitions"])
                if k == key
                for i in u["reads"][no]["carriers"]
            }
        )
        placement = []
        for no in carrier_ids:
            carrier = job["carriers"][no]
            label = carrier.get("name") or f"carrier-{no}"
            placement.append(
                f"{label} ("
                + {
                    "vertex": "vertex property",
                    "edge": "existing edge property",
                    "derived_edge": "derived edge property",
                }[carrier["kind"]]
                + ")"
            )
        if candidate.get("storage"):
            storage = candidate["storage"]
            kind = {"vertex": "vertex property", "edge": "existing edge property", "derived_edge": "derived edge property"}[storage["kind"]]
            location = "/".join(storage.get("source_labels", []))
            if storage["kind"] != "vertex":
                location += " → " + "/".join(storage.get("destination_labels", []))
                location += ", edge type " + storage.get("relationship_type", "")
            lines += ["Physical carrier: " + code(kind + "; " + location) + ".", ""]
        lines += [
            "",
            "Allowed storage locations: " + ", ".join(placement) + ".",
            "",
            "Applicable stages and history executions (counted per stage):",
            "",
        ]
        for stage in stages:
            qid = resolve_source(stage)
            count = stage_counts[qid]
            lines.append(f"- {stage_label(stage)}: {count}.")
        for i, use in enumerate(uses[:max_uses], 1):
            aliases = use.get("aliases", {})
            lines += [
                "",
                f"**Usage {i}: {stage_label(use['source'])}**",
                "",
                "Reads together: " + ", ".join(ids[k] for k in use["definitions"]) + ".",
                "",
            ]
            owner = queries[resolve_source(use["source"])]
            required_sources = use.get("requires_computation_sources",
                                      owner.get("computation_source_query_ids", owner.get("depends_on", [])))
            if required_sources:
                lines += ["Prerequisite computation sources: " + ", ".join(code(key) for key in required_sources) + ".", "",
                          "The temporary catalog declarations of these sources are for binding checks only and do not mean the properties or views are materialized; this plan requires the prerequisite computations.", ""]
            if use.get("scope") == "prefix":
                part = use.get("replaced_through_part", use.get("replacedThroughPart"))
                lines += [f"This plan replaces the query prefix up to query part {part}; later statements continue as the residual query.", ""]
                residual = use.get("residual_query", use.get("residualQuery"))
                if residual:
                    lines += ["Residual query:", "", block(residual), ""]
            if use.get("remaining_pattern"):
                lines += [
                    "Remaining relationship fragments (original clause boundaries and vertex scans kept):",
                    "",
                    block(
                        "\n".join(
                            expr({"cypher": p}, aliases)
                            for p in use["remaining_pattern"]
                        )
                    ),
                    "",
                ]
            if use.get("remaining_filters"):
                lines += [
                    "Filters kept before aggregation: "
                    + " AND ".join(
                        code(expr(e, aliases)) for e in use["remaining_filters"]
                    )
                    + ".",
                    "",
                ]
            if use.get("group_by"):
                lines += [
                    "Original grouping: "
                    + ", ".join(code(expr(e, aliases)) for e in use["group_by"])
                    + ".",
                    "",
                ]
            for no, read in enumerate(use["reads"]):
                if read["optional"]:
                    lines.append(
                        f"Match clause {read['clause'] + 1} performs an OPTIONAL read; outer rows and their multiplicities are kept."
                    )
                    if read["match_predicates"]:
                        lines.append(
                            "Checked before padding NULL: "
                            + " AND ".join(
                                code(expr(e, aliases)) for e in read["match_predicates"]
                            )
                            + "."
                        )
                for col, value in read.get("no_match_projections", {}).items():
                    lines.append(
                        f"Per-row expression of value_{col} when nothing matches: {code(expr(value, aliases))}."
                    )
            lines.append("")
            for rec in use["recoveries"]:
                lines.append(
                    "- "
                    + code(expr(rec["aggregate"], aliases))
                    + ": "
                    + code(recovery_text(rec, use, ids))
                    + f" ({rec['rule']})."
                )
                if "no_match_operand" in rec:
                    operand = expr(rec["no_match_operand"], aliases)
                    if (
                        rec["aggregate"]["name"] == "COUNT"
                        and not rec["aggregate"]["children"]
                    ):
                        explanation = "each outer row contributes 1"
                    elif rec["aggregate"]["name"] == "COUNT":
                        if rec["no_match_operand"]["kind"] == 0:
                            explanation = "each outer row contributes " + (
                                "0" if rec["no_match_operand"]["nullable"] else "1"
                            )
                        else:
                            explanation = (
                                f"tests whether {code(operand)} is non-NULL, contributing 0 or 1"
                            )
                    elif rec["aggregate"]["name"] == "AVG":
                        explanation = f"{code(operand)} forms the sum and non-NULL count contributions"
                    else:
                        explanation = f"contributes the original argument {code(operand)}; NULL contributes no value"
                    lines.append("  No-match branch: " + explanation + ".")
            if not use["recoveries"]:
                lines.append("Continue with the original projection or complete grouping result, keeping the original field dependencies.")
            lines += ["", "The original grouping, later operators and upstream multiplicities are kept; SUM₀ means empty results become 0."]
        if len(uses) > max_uses:
            lines += [
                "",
                f"{len(uses) - max_uses} more verified plans; see result.json for the full records.",
            ]
        lines += [""]
    lines += ["## Input queries", ""]
    for q in queries.values():
        lines += [f"### {stage_label(q['id'])}", "", block(q["cypher"]), ""]
        if q.get("role") == "computation_source":
            lines += ["Provenance: " + code(json.dumps(q.get("provenance", {}), ensure_ascii=False, sort_keys=True)), "",
                      "Linked workload queries: " + ", ".join(code(key) for key in q["workload_query_ids"]), "",
                      "Depends on: " + (", ".join(code(key) for key in q["depends_on"]) or "none"), ""]
        elif q.get("computation_source_query_ids"):
            lines += ["Declared prerequisite computation sources: " + ", ".join(code(key) for key in q["computation_source_query_ids"]), ""]
    return ("\n".join(lines) if output is None else None), ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--prepared", type=Path, help="reuse a prepared JSON job")
    parser.add_argument(
        "--engine", type=Path, help="path to enumerate_bi_history executable"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--max-uses", type=int, default=8)
    parser.add_argument("--refinement-runner", type=Path,
                        default=Path(__file__).resolve().parents[1] / 'build/tests/unittest/index_rewrite_fixture_runner',
                        help="isolated empty-schema source/FILL validator for new physical refinements")
    parser.add_argument("--skip-physical-refinements", action="store_true",
                        help="emit only core C++ candidates, for rule-isolation diagnostics")
    parser.add_argument("--compact-history", action="store_true",
                        help="aggregate repeated template/parameter/window arrivals while preserving exact counts")
    parser.add_argument("--window-seconds", type=int, default=1,
                        help="positive width of UTC-aligned arrival windows")
    parser.add_argument("--specialize-parameters", action="store_true",
                        help="execution fixtures only: render typed values; requires --prepare-only and cannot be used for candidate generation")
    args = parser.parse_args()
    if args.max_uses < 1:
        parser.error("--max-uses must be positive")
    if args.window_seconds < 1:
        parser.error("--window-seconds must be positive")
    if args.specialize_parameters and not args.prepare_only:
        parser.error("--specialize-parameters is execution-only; candidate generation must keep historical parameters variable")
    if args.prepared and (args.compact_history or args.window_seconds != 1 or args.specialize_parameters):
        parser.error("--prepared already fixes history compaction, parameter mode and window size")
    if args.prepared:
        job = read_json(args.prepared)
    elif all((args.history, args.manifest, args.config)):
        job = prepare(args.history, args.manifest, args.config,
                      args.compact_history, args.window_seconds, args.specialize_parameters)
    else:
        parser.error("supply --prepared, or --history --manifest --config")
    if not args.prepare_only:
        require_runtime_independent_history(job)
    args.output.mkdir(parents=True, exist_ok=True)
    prepared = args.output / "prepared-history.json"
    write_json(prepared, job)
    if args.prepare_only:
        print(prepared)
        return
    if not args.engine:
        parser.error("--engine is required unless --prepare-only")
    result_path = args.output / "result.json"
    subprocess.run(
        [
            str(args.engine.resolve()),
            str(prepared.resolve()),
            str(result_path.resolve()),
        ],
        check=True,
    )
    result = read_json(result_path, share_references=True)
    validate_candidate_parameter_independence(result)
    if not args.skip_physical_refinements:
        if __package__:
            from .index_candidate_refinements import (
                assign_candidate_ids, refine_candidates, validate_refinement_sources)
        else:
            from index_candidate_refinements import (
                assign_candidate_ids, refine_candidates, validate_refinement_sources)
        assign_candidate_ids(result)
        result = refine_candidates(result, validator=lambda enumeration, candidates:
            validate_refinement_sources(enumeration, candidates,
                runner=args.refinement_runner, folder=args.output / 'refinement-validation'))
    with (args.output / "report.md").open("w", encoding="utf-8") as report:
        _, ids = render(result, args.max_uses, output=report)
    for c in result["candidates"]:
        c["id"] = ids[c["definition_key"]]
    for use in result["uses"]:
        use["candidate_ids"] = [ids[key] for key in use["definitions"]]
    for usage in result["candidate_workload"]:
        usage["candidate_id"] = ids[usage["definition_key"]]
    write_json(result_path, result)
    with (args.output / "coverage.csv").open(
        "w", encoding="utf-8", newline=""
    ) as handle:
        columns = [
            "query",
            "source",
            "status",
            "candidates",
            "truncated",
            "generated",
            "combinations",
            "reasons",
            "pruned",
        ]
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in result["coverage"]:
            writer.writerow(
                {
                    k: "; ".join(row[k]) if k == "reasons"
                    else json.dumps(row.get(k, {}), ensure_ascii=False, sort_keys=True) if k == "pruned"
                    else row.get(k, "")
                    for k in columns
                }
            )
    arrival = result["input"].get("history_metadata", {}).get("arrival_summary")
    if arrival:
        with (args.output / "arrival-windows.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["window_start", "records", "executions", "qps"])
            writer.writeheader()
            writer.writerows(arrival["windows"])
    print(args.output / "report.md")


if __name__ == "__main__":
    main()
