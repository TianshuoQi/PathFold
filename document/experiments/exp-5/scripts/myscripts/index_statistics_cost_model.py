"""Typed-cardinality model for selection, independent of observed query latency.

Enabled by selection_statistics.version=1. Keeps the legacy estimator available
for old artifacts. Statistics are priors, not semantic equivalence proofs.
"""
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction as F
from functools import lru_cache

NAME = r'[A-Za-z_][A-Za-z_0-9]*'
COST_MODEL_VERSION = 'typed-ndv-fd-v2'
COST_UNIT = 'estimated_row_work'


@dataclass(frozen=True)
class Scalar:
    """A known typed value, SQL NULL, or an expression we cannot resolve."""
    kind: str
    value: object = None


UNKNOWN = Scalar('unknown')
NULL = Scalar('null')


def scalar(value):
    if value is None: return NULL
    if isinstance(value, bool): return Scalar('boolean', value)
    if isinstance(value, (int, float, F)):
        try: return Scalar('number', F(str(value)))
        except (ValueError, OverflowError): return UNKNOWN
    if isinstance(value, str): return Scalar('string', value)
    return UNKNOWN


def numeric(value, entry=None):
    """Preserve integer/decimal and timestamp boundaries without float rounding."""
    if isinstance(value, bool): raise ValueError('Boolean range boundary')
    try: return F(str(value))
    except (ValueError, TypeError):
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=timezone.utc)
        delta = stamp.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        seconds = F((delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds, 1000000)
        return seconds * (1000 if (entry or {}).get('time_unit') == 'epoch_milliseconds' else 1)


def split_items(text, delimiter=','):
    out, start, depth, quoted = [], 0, 0, None
    for i, c in enumerate(text):
        if quoted:
            if c == quoted and (i == 0 or text[i-1] != '\\'): quoted = None
        elif c in ('"', "'", '`'): quoted = c
        elif c in '([': depth += 1
        elif c in ')]': depth -= 1
        elif c == delimiter and depth == 0:
            out.append(text[start:i].strip()); start = i+1
    return [x for x in out + [text[start:].strip()] if x]


def clean(text):
    return text.replace('`', '').strip()


def ceil(x):
    x = F(x)
    return -(-x.numerator // x.denominator)


@lru_cache(maxsize=1024)
def query_context(cypher):
    from .rewrite_index_query import query_stages, tokens
    text = clean(cypher)
    labels = {}
    for m in re.finditer(r'\(\s*(' + NAME + r')\s*((?::\s*' + NAME + r'\s*)+)', text):
        labels.setdefault(m[1], set()).update(re.findall(r':\s*(' + NAME + ')', m[2]))
    aliases = {}
    try:
        for stage in query_stages(cypher):
            for item in stage['items']:
                alias = item.get('alias')
                if not alias: continue
                alias, expr = clean(alias), clean(item['expression'])
                if expr != alias: aliases[alias] = expr
                if expr in labels: labels[alias] = set(labels[expr])
    except (ValueError, KeyError):
        pass
    return labels, aliases


@lru_cache(maxsize=1024)
def recursive_patterns(cypher):
    pattern=r'\(\s*('+NAME+r')[^)]*\)\s*(<-|-)\s*\[([^\]]*\*[^\]]*)\]\s*(->|-)\s*\(\s*('+NAME+r')[^)]*\)'
    result=[]
    for a,left,body,right,b in re.findall(pattern,clean(cypher)):
        before,bounds=body.split('*',1)
        if 'SHORTEST' in bounds.upper():continue
        types=tuple(re.findall(r'[:|]\s*('+NAME+')',before))
        bound=re.fullmatch(r'\s*(?:(\d+)\s*)?(?:\.\.\s*(\d*)\s*)?',bounds)
        if not bound:continue
        low=int(bound[1] or 1)
        high=int(bound[2]) if bound[2] else (low if '..' not in bounds and bound[1] else None)
        result.append((a,b,left,right,types,low,high))
    return tuple(result)


@lru_cache(maxsize=1024)
def shortest_patterns(cypher):
    pattern=r'\(\s*('+NAME+r')[^)]*\)\s*(<-|-)\s*\[([^\]]*\*[^\]]*)\]\s*(->|-)\s*\(\s*('+NAME+r')[^)]*\)'
    result=[]
    for a,left,body,right,b in re.findall(pattern,clean(cypher)):
        before,bounds=body.split('*',1)
        if re.search(r'\b(?:WSHORTEST|SHORTEST)\b',bounds):
            result.append((a,b,left,right,tuple(re.findall(r'[:|]\s*('+NAME+')',before))))
    return tuple(result)


def estimate(plan, cypher, stats, candidate=None):
    if not plan.get('ok'): raise ValueError(plan.get('error', 'Missing logical plan'))
    labels, aliases = query_context(cypher)
    labels = {k:set(v) for k,v in labels.items()}
    if candidate:
        by_name = {n['binding']:set(n['labels']) for n in candidate['nodes']}
        for i,key in enumerate(candidate['keys']):
            labels[key] = labels['key_' + str(i)] = by_name[key]
    # Node aliases can also be exposed only by the bound output schema.
    for column in plan.get('columns', []):
        m = re.fullmatch(r'NODE\(LABELS\((.*?)\)\)', column.get('type',''))
        if m: labels[clean(column['name'])] = set(filter(None,m[1].split(',')))
    config = stats.selection_statistics
    props = config.get('properties', {})
    parameters = stats.parameter_values
    names = set(labels) | set(aliases)
    def normalized(text):
        text = clean(text)
        return re.sub(r'\b_\d+_(' + NAME + r')\b',
                      lambda m: m[1] if m[1] in names else m[0], text)
    domains = {k:sum(stats.vertices[x] for x in v) for k,v in labels.items() if v and v <= stats.vertices.keys()}
    corrections, counts, unknown, priors = [], {}, set(), set()
    relation_aliases = {}
    for key in stats.edges:
        relation,s,d=key
        for alias in (relation,relation+'_'+s+'_'+d):relation_aliases.setdefault(alias,set()).add(key)
    relations = sorted(relation_aliases, key=lambda x:-len(x))
    paths=recursive_patterns(cypher)
    shortest=shortest_patterns(cypher)
    # These inputs describe a proved equivalent query boundary, not arbitrary
    # projections with similar column names. Source-candidate estimates have
    # no query_id and never inherit request-specific cardinalities.
    stage_profiles = config.get('query_stage_cardinalities', {}).get(
        getattr(stats, 'query_id', None), [])
    stage_anchors = {}
    if stage_profiles and not candidate:
        from .index_stage_statistics import matching_stage_profiles
        matched, rejected = matching_stage_profiles(cypher, stats)
        unknown.update('stage_statistics:' + reason for reason in rejected)
        key_counts = {}
        def count_boundaries(node):
            if node['type'] in ('DISTINCT', 'AGGREGATE'):
                expression = normalized(node.get('expressions', ''))
                grouped = re.search(r'Group By \[(.*?)\]', expression)
                items = split_items(grouped[1]) if grouped else split_items(expression)
                key = node['type'], tuple(sorted(items))
                key_counts[key] = key_counts.get(key, 0) + 1
            for child in node.get('children', []):
                count_boundaries(child)
        count_boundaries(plan['operators'])
        for profile in matched:
            typ = profile['identity']['operator']
            items = profile['logical_keys'] if typ == 'AGGREGATE' else profile['keys']
            key = typ, tuple(sorted(items))
            if key_counts.get(key) == 1:
                mapped = dict(profile)
                if typ == 'AGGREGATE':
                    mapped['ndv'] = {expr: profile['ndv'][alias]
                                     for alias, expr in profile['identity']['group_keys']}
                stage_anchors[key] = mapped

    def binding_labels(name, state):
        return state.get('binding_labels',{}).get(name,labels.get(name,set()))

    def property_info(expression, state=None):
        m = re.fullmatch('(' + NAME + r')?\.(' + NAME + ')', expression)
        if not m: return None
        domains = binding_labels(m[1] or '',state or {})
        entries = [props.get(label,{}).get(m[2]) for label in domains]
        if not entries or any(x is None for x in entries): return None
        total = sum(x['count'] for x in entries)
        ndv = sum(x['ndv'] for x in entries)
        return {'count':total,'ndv':ndv,'entries':entries,'nulls':sum(x.get('nulls',0) for x in entries)}

    def ndv(expr, state):
        expr = clean(expr)
        if expr in state['ndv']: return state['ndv'][expr]
        if expr.endswith('._ID'): return ndv(expr[:-4],state)
        if expr in domains: return min(domains[expr], state['rows'])
        info = property_info(expr,state)
        if info:
            conditions = state['property_filters'].get(expr, ())
            null_group = bool(info['nulls'] and not conditions) or expr.split('.')[0] in state['null_extended']
            if conditions and all(op == 'IS_NULL' for op, _ in conditions): return min(1, state['rows'])
            binding_ndv = state['ndv'].get(expr.split('.')[0], state['rows'])
            return min(info['ndv'] + int(null_group), state['rows'], binding_ndv)
        if constant(expr).kind != 'unknown': return min(1,state['rows'])
        if expr in ('True','False','true','false') or re.fullmatch(r'-?\d+(\.\d+)?',expr): return 1
        if expr.startswith('$') and expr[1:] in parameters: return 1
        return None

    def dependencies(expr, state, seen=()):
        if expr in seen: return {expr}
        if constant(expr).kind != 'unknown':return set()
        if expr in state['fds']:
            return set().union(*(dependencies(x,state,(*seen,expr)) for x in state['fds'][expr]))
        if expr in aliases:
            value = aliases[expr]
            # Graph aliases preserve identity; scalar expressions depend on
            # their referenced values. Aggregate aliases are handled by AGGREGATE.
            if value in domains: return {value}
            if not re.search(r'\b(COUNT|SUM|AVG|MIN|MAX|COLLECT)\s*\(',value,re.I):
                refs = set(re.findall(NAME+r'\.'+NAME+'|'+NAME,value))
                refs = {x for x in refs if x in domains or x in aliases or x in state['fds'] or '.' in x}
                if refs: return set().union(*(dependencies(x,state,(*seen,expr)) for x in refs))
        if '.' in expr and expr.split('.')[0] in domains: return {expr.split('.')[0]}
        return {expr}

    def group_keys(keys, state):
        retained = list(keys)
        constants = {name for name in set(domains)|set(keys) if ndv(name,state) is not None and ndv(name,state)<=1}
        for key in keys:
            others = set(retained)-{key}
            if equivalent_names(key, state) & others:
                retained.remove(key)
                continue
            closure = others|constants
            for other in others:
                info=property_info(other,state)
                if (info and info['ndv']==info['count'] and not info['nulls']
                        and len(labels.get(other.split('.')[0],()))==1):
                    closure.add(other.split('.')[0])
            # Identity determines any scalar expression of that identity;
            # an arbitrary scalar property does not determine its graph key.
            deps = dependencies(key,state)
            if key in constants or (deps != {key} and deps <= closure): retained.remove(key)
        return retained

    def constant(expr, seen=()):
        expr = expr.strip()
        if expr in seen: return UNKNOWN
        if expr in aliases: return constant(aliases[expr], (*seen, expr))
        if expr.startswith('$'):
            return scalar(parameters[expr[1:]]) if expr[1:] in parameters else UNKNOWN
        if expr.upper() == 'NULL': return NULL
        if expr.lower() in ('true', 'false'): return scalar(expr.lower() == 'true')
        if len(expr) > 1 and expr[0] == expr[-1] and expr[0] in '\"\'':
            return scalar(expr[1:-1])
        if re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', expr):
            return Scalar('number', F(expr))
        cast = re.fullmatch(r'CAST\((.*)\)', expr)
        if cast:
            parts = split_items(cast[1])
            if len(parts) == 2:
                value = constant(parts[0], (*seen, expr))
                typ = parts[1].strip().upper()
                if value.kind == 'null': return NULL
                if value.kind != 'unknown':
                    try:
                        if typ.startswith(('INT', 'UINT', 'FLOAT', 'DOUBLE', 'DECIMAL')):
                            return Scalar('number', F(str(value.value)))
                        if typ == 'STRING':
                            return scalar(str(value.value))
                        if typ in ('BOOL', 'BOOLEAN'):
                            if value.kind == 'boolean': return value
                            if str(value.value).lower() in ('true', 'false'):
                                return scalar(str(value.value).lower() == 'true')
                            return UNKNOWN
                        if typ in ('DATE', 'TIMESTAMP', 'INTERVAL'): return value
                    except (ValueError, TypeError): return UNKNOWN
                # The bound printer omits quotes on date/timestamp literals.
                # Do not mistake CAST(p.x,STRING) or an absent parameter for a literal.
                if typ in ('DATE', 'TIMESTAMP') and re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:[ T].*)?', parts[0]):
                    try:
                        numeric(parts[0])
                        return scalar(parts[0])
                    except ValueError: pass
                return UNKNOWN
        # Bound logical expressions print strings without quotes. Only exact
        # request values are recognized; arbitrary identifiers stay unknown.
        for value in parameters.values():
            if isinstance(value, str) and expr == value: return scalar(value)
        return UNKNOWN

    range_ops = {'LESS_THAN', 'LESS_THAN_EQUALS', 'GREATER_THAN', 'GREATER_THAN_EQUALS'}
    compare_ops = range_ops | {'EQUALS', 'NOT_EQUALS'}

    def passes(value, conditions, entry):
        for op, other in conditions:
            if op == 'IS_NULL': return False
            if op == 'IS_NOT_NULL': continue
            if op in ('EQUALS', 'NOT_EQUALS'):
                same = value == other
                if (op == 'EQUALS') != same: return False
            else:
                a, b = numeric(value.value, entry), numeric(other.value, entry)
                if op == 'LESS_THAN' and not a < b: return False
                if op == 'LESS_THAN_EQUALS' and not a <= b: return False
                if op == 'GREATER_THAN' and not a > b: return False
                if op == 'GREATER_THAN_EQUALS' and not a >= b: return False
        return True

    def frequency_value(key, entry, conditions):
        typ = str(entry.get('type', '')).upper()
        if typ in ('BOOL', 'BOOLEAN'):
            if str(key).lower() not in ('true', 'false'): raise ValueError('Invalid boolean frequency')
            return scalar(str(key).lower() == 'true')
        if typ.startswith(('INT', 'UINT', 'FLOAT', 'DOUBLE', 'DECIMAL')):
            return Scalar('number', F(str(key)))
        if typ in ('STRING', 'DATE', 'TIMESTAMP'): return scalar(str(key))
        # Schema v1's untyped JSON frequency keys are decoded using a known
        # comparison operand. Typed dictionaries avoid this legacy ambiguity.
        kinds = {v.kind for op, v in conditions if op in compare_ops}
        if kinds == {'number'}: return Scalar('number', F(str(key)))
        if kinds == {'boolean'} and str(key).lower() in ('true', 'false'):
            return scalar(str(key).lower() == 'true')
        return scalar(str(key))

    def entry_mass(entry, conditions):
        total, nulls = entry['count'], entry.get('nulls', 0)
        nonnull = max(0, total - nulls)
        if not conditions: return F(total)
        if any(op == 'IS_NULL' for op, _ in conditions):
            return F(nulls) if all(op == 'IS_NULL' for op, _ in conditions) else F(0)
        if not nonnull: return F(0)
        if 'values' in entry and sum(entry['values'].values()) == nonnull:
            return sum((F(n) for key, n in entry['values'].items()
                        if passes(frequency_value(key, entry, conditions), conditions, entry)), F(0))
        # Complete frequencies and point distributions are exact. The remaining
        # shapes are explicit uniform/independence priors, never semantic proofs.
        equals = {value for op, value in conditions if op == 'EQUALS'}
        if len(equals) > 1: return F(0)
        excluded = {value for op, value in conditions if op == 'NOT_EQUALS'}
        ranges = [(op, value) for op, value in conditions if op in range_ops]
        has_bounds = 'min' in entry and 'max' in entry and entry['min'] is not None and entry['max'] is not None
        if has_bounds:
            lo, hi = numeric(entry['min'], entry), numeric(entry['max'], entry)
            if lo == hi:
                return F(nonnull) if passes(Scalar('number', lo), [
                    (op, Scalar('number', numeric(v.value, entry))) if op in compare_ops else (op, v)
                    for op, v in conditions], entry) else F(0)
        if equals:
            value, = equals
            if not passes(value, conditions, entry): return F(0)
            if has_bounds and not lo <= numeric(value.value, entry) <= hi: return F(0)
            return F(nonnull, max(1, entry['ndv']))
        mass = F(nonnull)
        if ranges:
            if not has_bounds: raise ValueError('Range distribution is unknown')
            lower, upper = lo, hi
            lower_closed = upper_closed = True
            for op, value in ranges:
                point = numeric(value.value, entry)
                inclusive = op.endswith('_EQUALS')
                if op.startswith('GREATER'):
                    if point > lower: lower, lower_closed = point, inclusive
                    elif point == lower: lower_closed &= inclusive
                else:
                    if point < upper: upper, upper_closed = point, inclusive
                    elif point == upper: upper_closed &= inclusive
            if upper < lower or (upper == lower and not (lower_closed and upper_closed)): return F(0)
            point_mass = F(nonnull, max(1, entry['ndv']))
            if upper == lower:
                # A finite NDV distribution can put mass on one surviving
                # value. An inclusive point interval is not an empty interval.
                mass = point_mass
            else:
                mass *= max(F(0), upper - lower) / (hi - lo)
                # min/max are observed values. Use the uniform NDV prior for
                # their atoms while retaining the continuous interior prior;
                # this is an estimate, not a claim of a known discrete support.
                excluded_endpoints = int(lower == lo and not lower_closed) + int(upper == hi and not upper_closed)
                included_endpoints = int(lower == lo and lower_closed) + int(upper == hi and upper_closed)
                mass = max(mass - excluded_endpoints * point_mass, included_endpoints * point_mass)
                mass = min(F(nonnull), mass)
        for value in excluded:
            if not passes(value, ranges, entry): continue
            if has_bounds and not lo <= numeric(value.value, entry) <= hi: continue
            mass -= F(nonnull, max(1, entry['ndv']))
        return max(F(0), mass)

    def property_mass(info, conditions):
        try: return sum((entry_mass(entry, conditions) for entry in info['entries']), F(0))
        except (ValueError, TypeError, KeyError, ZeroDivisionError): return None

    def condition_property(expr, condition, state):
        if expr.split('.')[0] in state['null_extended']:
            unknown.add('outer_join_null_distribution:' + expr)
            return None
        info = property_info(expr, state)
        if info is None: return None
        old = state['property_filters'].get(expr, ())
        new = (*old, condition) if condition not in old else old
        before, after = property_mass(info, old), property_mass(info, new)
        if before is None or after is None: return None
        state['property_filters'][expr] = new
        if all('values' in entry and sum(entry['values'].values()) == entry['count'] - entry.get('nulls', 0)
               for entry in info['entries']):
            support = {frequency_value(key, entry, new) for entry in info['entries']
                       for key, count in entry['values'].items()
                       if count and passes(frequency_value(key, entry, new), new, entry)}
            if info['nulls'] and all(op == 'IS_NULL' for op, _ in new): support.add(NULL)
            state['ndv'][expr] = len(support)
        if any('values' not in entry for entry in info['entries']) and condition[0] in compare_ops:
            prior = 'uniform_range:' if condition[0] in range_ops else 'uniform_ndv:'
            if any(entry.get('min') != entry.get('max') or 'min' not in entry for entry in info['entries']):
                priors.add(prior + expr)
        return F(0) if before == 0 else min(F(1), after / before)

    def equivalent_names(expr, state):
        result = {expr}
        for _ in range(len(state['equalities'])):
            previous = set(result)
            for pair in state['equalities']:
                if pair & result: result.update(pair)
            if result == previous: break
        return result

    def predicate_identity(predicate):
        match = re.fullmatch(r'(EQUALS|NOT_EQUALS)\((.*)\)', predicate)
        if match:
            args = split_items(match[2])
            if len(args) == 2: return match[1] + '(' + ','.join(sorted(args)) + ')'
        return predicate

    def filter_selectivity(expression, state):
        predicate = expression.split(' Cardinality:')[0].strip()
        if predicate_identity(predicate) in state['predicates']: return F(1), None
        m = re.fullmatch(r'([A-Z_]+)\((.*)\)', predicate)
        if not m:
            unknown.add('predicate:' + predicate)
            return F(1, 2), None
        args, op = split_items(m[2]), m[1]
        if len(args) == 1 and op in ('IS_NULL', 'IS_NOT_NULL'):
            result = condition_property(args[0], (op, NULL), state)
            if result is not None: return result, None
        if len(args) != 2:
            unknown.add('predicate:' + predicate)
            return F(1, 2), None
        left, right = args
        a, b = constant(left), constant(right)
        if op in compare_ops and ('null' in (a.kind, b.kind)): return F(0), None
        if op in compare_ops and a.kind not in ('unknown', 'null') and b.kind not in ('unknown', 'null'):
            try: return F(int(passes(a, [(op, b)], {}))), None
            except (TypeError, ValueError): pass
        info = property_info(left, state)
        if info is None and property_info(right, state):
            left, right, a, b = right, left, b, a
            info = property_info(left, state)
            op = {'LESS_THAN': 'GREATER_THAN', 'LESS_THAN_EQUALS': 'GREATER_THAN_EQUALS',
                  'GREATER_THAN': 'LESS_THAN', 'GREATER_THAN_EQUALS': 'LESS_THAN_EQUALS'}.get(op, op)
        if op in compare_ops and b.kind not in ('unknown', 'null') and info:
            result = condition_property(left, (op, b), state)
            if result is not None:
                for name in equivalent_names(left, state) - {left}:
                    old = state['property_filters'].get(name, ())
                    if (op, b) not in old: state['property_filters'][name] = (*old, (op, b))
                return result, left if op == 'EQUALS' else None
        if op in ('EQUALS', 'NOT_EQUALS') and a.kind == b.kind == 'unknown':
            pair = frozenset((left, right))
            if left == right:
                result = condition_property(left, ('IS_NOT_NULL', NULL), state)
                return (F(0) if op == 'NOT_EQUALS' else result if result is not None else F(1)), None
            if right in equivalent_names(left, state): return (F(1) if op == 'EQUALS' else F(0)), None
            # Constrain both operands to the non-NULL domain before applying
            # the symmetric uniform joint-domain prior.
            nonnull = F(1)
            for name in sorted(pair):
                ratio = condition_property(name, ('IS_NOT_NULL', NULL), state)
                if ratio is not None: nonnull *= ratio
            na, nb = ndv(left, state), ndv(right, state)
            known = [n for n in (na, nb) if n is not None]
            equality = F(1, max(1, *known)) if known else F(15, 100)
            priors.add('independent_column_equality:' + '='.join(sorted(pair)))
            if na is None or nb is None: unknown.add('comparison_operand:' + predicate)
            if op == 'EQUALS' and na is not None and nb is not None:
                state['equalities'].add(pair)
                members = equivalent_names(left, state)
                conditions = tuple(dict.fromkeys(condition for name in sorted(members)
                                                  for condition in state['property_filters'].get(name, ())))
                for name in members:
                    state['ndv'][name] = min(na, nb)
                    state['property_filters'][name] = conditions
            return nonnull * (1 - equality if op == 'NOT_EQUALS' else equality), None
        nonnull = condition_property(left, ('IS_NOT_NULL', NULL), state) if op in compare_ops else None
        unknown.add('predicate:' + predicate)
        return (nonnull if nonnull is not None else F(1)) * F(1, 2), None

    def conjuncts(expression):
        expression = expression.split(' Cardinality:')[0].strip()
        match = re.fullmatch(r'AND\((.*)\)', expression)
        if match:
            return [term for item in split_items(match[1]) for term in conjuncts(item)]
        return [expression]

    def apply_filter(expression, state):
        work = 0
        for term in conjuncts(expression):
            before = state['rows']
            sel, equal_key = filter_selectivity(term, state)
            state['rows'] = ceil(before * sel)
            state['predicates'].add(predicate_identity(term))
            if equal_key:
                for name in equivalent_names(equal_key, state):
                    state['ndv'][name] = min(state['rows'], 1)
                info = property_info(equal_key, state)
                if info and info['ndv'] == info['count'] and '.' in equal_key:
                    state['ndv'][equal_key.split('.')[0]] = min(state['rows'], 1)
            work += before
        return work

    def visit(node, outer=None, correlated_scan=False):
        typ, raw = node['type'], max(0,int(node['cardinality']))
        expr = normalized(node.get('expressions',''))
        children = node.get('children',[])
        if typ=='HASH_JOIN' and len(children)==2:
            kids=[visit(children[0],outer)]
            kids.append(visit(children[1],kids[0]))
        elif typ == 'INTERSECT' and children:
            kids = [visit(children[0], outer)]
            kids += [visit(c, kids[0], True) for c in children[1:]]
        else:kids=[visit(c,outer,correlated_scan) for c in children]
        inputs=sum(k['rows'] for k in kids)
        state={'rows':raw,'work':sum(k['work'] for k in kids),'ndv':{},'fds':{},'predicates':set(),
               'property_filters':{},'equalities':set(),'null_extended':set(),'binding_labels':{}}
        left_preserving = typ == 'HASH_JOIN' and any('Join Type: ' + kind in expr for kind in ('LEFT', 'MARK', 'SEMI', 'ANTI'))
        for i,k in enumerate(kids):
            if left_preserving and i == 1:
                if 'Join Type: LEFT' in expr:
                    # An unmatched left row survives even if the right branch
                    # filtered the same binding to one value. Its predicates,
                    # FDs and equality classes are not unconditional output facts.
                    right_only = {name for name in k['ndv']
                                  if name not in kids[0]['ndv'] and name.split('.')[0] not in kids[0]['ndv']}
                    for name in right_only: state['ndv'][name] = k['ndv'][name] + 1
                    state['null_extended'].update(name for name in right_only if '.' not in name)
                    state['binding_labels'].update({name: value for name, value in k['binding_labels'].items()
                                                    if name not in kids[0]['binding_labels']})
                continue
            state['fds'].update(k['fds']);state['predicates'].update(k['predicates'])
            state['property_filters'].update(k['property_filters'])
            state['equalities'].update(k['equalities'])
            state['null_extended'].update(k['null_extended'])
            state['binding_labels'].update(k['binding_labels'])
            for name,n in k['ndv'].items():state['ndv'][name]=min(n,state['ndv'].get(name,n))
        # Raw propagation is retained only for unsupported/opaque semantics.
        rows=F(raw)
        for child,k in zip(children,kids):
            if child['cardinality']:rows*=F(k['rows'],child['cardinality'])
        rows=ceil(rows);reasons=[];extra=0;special_work=None
        if typ=='SCAN_NODE_TABLE':
            match=re.match('('+NAME+r')\._ID\b',expr)
            if match:
                name=match[1]
                outer_name=name if outer is not None and name in outer['ndv'] else aliases.get(name)
                # A NodeIDScan in an ordinary hash-join branch scans the
                # independent table. Sharing a variable name with the left
                # branch does not turn it into a correlated key lookup.
                # Only INTERSECT explicitly skips these scans in execution;
                # regular correlated input is represented by EXPRESSIONS_SCAN.
                if correlated_scan and outer is not None and outer_name in outer['ndv']:
                    rows=outer['rows']
                    reasons.append('correlated_intersection_scan')
                elif name in domains:rows=min(raw,domains[name])
                state['ndv'][name]=min(rows, outer['ndv'][outer_name]) if correlated_scan and outer is not None and outer_name in outer['ndv'] else rows
                scan_rows = rows
                predicate = re.search(r'\bPredicates:\s*(.*?)\s+Cardinality:', expr)
                if predicate:
                    state['rows'] = rows
                    filter_work = apply_filter(predicate[1], state)
                    rows = state['rows']
                    special_work = scan_rows + filter_work
                    reasons.append('pushed_scan_predicates_with_full_scan_work')
        elif typ == 'EXPRESSIONS_SCAN':
            if outer is None: raise ValueError('Expression scan lacks a correlated input')
            rows = outer['rows']
            for key in ('ndv', 'fds', 'property_filters', 'binding_labels'):
                state[key].update(outer[key])
            state['predicates'].update(outer['predicates'])
            state['equalities'].update(outer['equalities'])
            state['null_extended'].update(outer['null_extended'])
            reasons.append('correlated_expression_input')
        elif typ=='EXTEND' and len(kids)==1:
            match=re.match('('+NAME+r')?(<-|-)(.*?)(->|-)('+NAME+r')?\s+Cardinality:',expr)
            if match:
                start,left,middle,right,end=match.groups()
                start,end=start or '',end or ''
                start_types=binding_labels(start,kids[0]);end_types=labels.get(end,set()) if end else set()
                types=set()
                for token in middle.split(','):
                    hit=next((r for r in relations if token.endswith(r)),None)
                    if hit:types.update(relation_aliases[hit])
                directions=['out','in'] if left=='<-' and right=='->' else ['in' if left=='<-' else 'out']
                edges=0;bound_labels=set();target_labels=set()
                for (relation,s,d),count in stats.edges.items():
                    if (relation,s,d) not in types:continue
                    for direction in directions:
                        a,b=(s,d) if direction=='out' else (d,s)
                        if start_types and a not in start_types:continue
                        if end_types and b not in end_types:continue
                        edges+=count;bound_labels.add(a);target_labels.add(b)
                denominator=sum(stats.vertices[x] for x in (start_types or bound_labels) if x in stats.vertices)
                if types and denominator:
                    rows=ceil(F(kids[0]['rows']*edges,denominator))
                    state['ndv'][end]=min(rows,sum(stats.vertices[x] for x in target_labels))
                    state['binding_labels'][end]=target_labels
                    reasons.append('typed_endpoint_degree')
                else:unknown.add('extend:'+expr)
            else:unknown.add('extend:'+expr)
        elif typ == 'GET_V' and len(kids) == 1:
            rows = kids[0]['rows']
            # The execution planner can push a destination predicate into
            # GET_V. It has the same selectivity as a separate FILTER, while
            # fetching vertices still visits the full incoming edge stream.
            # Greedy capture preserves nested CAST/AND parentheses.
            predicate = re.fullmatch(r'GET_V\((.*)\)(?:\s+Cardinality:.*)?', expr)
            if predicate and predicate[1].strip():
                state['rows'] = rows
                filter_work = apply_filter(predicate[1], state)
                rows = state['rows']
                special_work = inputs + filter_work + rows
                reasons.append('pushed_vertex_predicates_with_full_input_work')
        elif typ in ('PROJECTION','FLATTEN','MULTIPLICITY_REDUCER') and len(kids)==1:
            rows=kids[0]['rows']
        elif typ=='FILTER' and len(kids)==1:
            state['rows'] = kids[0]['rows']
            special_work = apply_filter(expr, state)
            rows = state['rows']
            reasons.append('property_statistics_or_explicit_selectivity_prior')
        elif typ=='HASH_JOIN' and len(kids)==2:
            found=re.search(r'Join Conditions:\s*(.*)',expr)
            if found:
                denominator=F(1);opaque=0;seen=set()
                conditions = re.sub(r',\s*PreQuery\s*$', '', found[1])
                for term in split_items(conditions):
                    sides=split_items(term,'=')
                    if len(sides)!=2:opaque+=1;continue
                    a,b=sides
                    na,nb=ndv(a,kids[0]),ndv(b,kids[1])
                    pair=(a,b)
                    if pair in seen:continue
                    seen.add(pair)
                    if na is not None and nb is not None:denominator*=max(1,na,nb)
                    elif (b in ('True','true') and a in kids[0]['predicates']) or (a in ('True','true') and b in kids[1]['predicates']):
                        pass
                    elif a in ('True','False') or b in ('True','False'):
                        # The Boolean equality is an extra ON predicate; it
                        # must not erase the ID-key selectivity of this join.
                        opaque+=1
                    else:opaque+=1
                rows=ceil(F(kids[0]['rows']*kids[1]['rows'],denominator)*F(15,100)**opaque)
                reasons.append('mixed_join_preserves_each_known_key_ndv')
            if 'Join Type: LEFT' in expr:rows=max(rows,kids[0]['rows'])
            elif any('Join Type: '+x in expr for x in ('MARK','SEMI','ANTI')):rows=kids[0]['rows']
        elif typ=='CROSS_PRODUCT':rows=math.prod(k['rows'] for k in kids)
        elif typ == 'INTERSECT' and len(kids) >= 2:
            match = re.match('(' + NAME + r')\._ID', expr)
            if not match or match[1] not in domains:
                raise ValueError('Intersection target domain is unknown: ' + expr)
            base = kids[0]['rows']
            expected = F(base)
            for branch in kids[1:]:
                expected *= F(branch['rows'], max(1, base))
            expected /= max(1, domains[match[1]]) ** (len(kids)-2)
            rows = ceil(expected)
            state['ndv'][match[1]] = min(rows, domains[match[1]])
            reasons.append('correlated_multiway_intersection_degree_prior')
        elif typ in ('AGGREGATE','DISTINCT') and kids:
            match=re.search(r'Group By \[(.*?)\]',expr) if typ=='AGGREGATE' else None
            keys=split_items(match[1]) if match else (split_items(expr) if typ=='DISTINCT' else None)
            if keys is not None:
                state['rows'] = inputs
                reduced=group_keys(keys,state)
                values=[ndv(k,state) for k in reduced]
                rows=1 if not keys else inputs
                if keys and all(n is not None for n in values):rows=min(rows,math.prod(values))
                agg=re.search(r'Aggregate \[(.*?)\]',expr)
                if agg:
                    for name in split_items(agg[1]):state['fds'][name]=set(reduced)
                reasons.append('group_key_ndv_and_aggregate_dependencies')
                if (typ, tuple(sorted(keys))) in stage_anchors:
                    anchor = stage_anchors[typ, tuple(sorted(keys))]
                    rows = anchor['rows']
                    # DISTINCT cannot emit more rows than it consumes. This
                    # lower bound repairs this operator's input work without
                    # inventing intermediate counts in its child operators.
                    inputs = max(inputs, rows)
                    state['ndv'].update(anchor['ndv'])
                    reasons.append('observed_equivalent_' + typ.lower() + '_boundary')
        elif typ in ('LIMIT','SKIP'):
            match=re.fullmatch(typ+r'\s+(\d+)',expr)
            if not match:raise ValueError('Cannot estimate nonliteral '+typ)
            rows=min(inputs,int(match[1])) if typ=='LIMIT' else max(0,inputs-int(match[1]))
        elif typ=='ORDER_BY':
            rows=inputs
            top = re.search(r'\bSKIP (\d+) LIMIT (\d+)\s*$', expr)
            if top:
                skip, limit = map(int, top.groups())
                rows = min(max(0, inputs-skip), limit)
                special_work = inputs * max(1, min(inputs, skip+limit).bit_length())
                reasons.append('fused_top_k_preserves_output_limit')
        elif typ=='RECURSIVE_EXTEND':
            match=re.search('bound=('+NAME+'), nbr=('+NAME+')',expr)
            def original(name):
                seen=set()
                while name in aliases and aliases[name] in labels and name not in seen:
                    seen.add(name);name=aliases[name]
                return name
            matches=[]
            shortest_matches=[]
            if match:
                start,end=match.groups()
                matches=[p for p in paths if {original(start),original(end)}=={original(p[0]),original(p[1])}]
                shortest_matches=[p for p in shortest if {original(start),original(end)}=={original(p[0]),original(p[1])}]
            if len(shortest_matches)==1 and kids:
                a,b,left,right,types=shortest_matches[0]
                keys=set().union(*(relation_aliases.get(t,set()) for t in types))
                vertex_labels=set().union(*({s,d} for _,s,d in keys)) if keys else set()
                vertices=sum(stats.vertices[x] for x in vertex_labels)
                edges=sum(stats.edges[k] for k in keys)
                both=(left=='-' and right=='-') or (left=='<-' and right=='->')
                terminal=binding_labels(end,state) or vertex_labels
                destinations=sum(stats.vertices[x] for x in terminal)
                if not vertices:raise ValueError('Shortest-path typed graph domain is unknown')
                rows=min(rows,inputs*destinations)
                special_work=inputs*(vertices+(2 if both else 1)*edges)*max(1,vertices.bit_length())
                state['ndv'][end]=min(rows,destinations)
                state['binding_labels'][end]=terminal
                reasons.append('typed_shortest_path_heap_work_not_walk_enumeration')
            elif len(matches)==1 and kids:
                a,b,left,right,types,low,high=matches[0]
                direction='in' if left=='<-' else 'out'
                if original(start)!=original(a):direction='out' if direction=='in' else 'in'
                both=(left=='-' and right=='-') or (left=='<-' and right=='->')
                keys=set().union(*(relation_aliases.get(t,set()) for t in types))
                initial=labels.get(start,set());terminal=labels.get(end,set())
                total=sum(stats.vertices.get(x,0) for x in initial)
                if keys and total and terminal:
                    mass={x:F(inputs*stats.vertices[x],total) for x in initial}
                    visits=F(0);expanded=F(0);emitted=F(0)
                    # A convergent typed branching prior terminates on <1e-9
                    # mass. Nonconvergent unbounded graphs retain raw estimates.
                    converged=False
                    for depth in range(min(high+1,4096) if high is not None else 4096):
                        visits+=sum(mass.values())
                        if depth>=low:emitted+=sum(n for label,n in mass.items() if label in terminal)
                        if high is not None and depth==high:converged=True;break
                        nxt={}
                        for key in keys:
                            _,s,d=key
                            for orient in (('out','in') if both else (direction,)):
                                u,v=(s,d) if orient=='out' else (d,s)
                                n=mass.get(u,0)*F(stats.edges[key],max(1,stats.vertices[u]))
                                nxt[v]=nxt.get(v,F(0))+n
                        expanded+=sum(nxt.values());mass=nxt
                        if sum(mass.values())<F(1,10**9):converged=True;break
                        if sum(mass.values())>10**18:break
                    if converged:
                        rows=ceil(emitted)
                        # Per frontier item: visit, queue append and ordinal
                        # propagation; emitted vertices also copy an offset.
                        extra=ceil(visits+2*expanded+emitted)
                        state['ndv'][end]=min(rows,sum(stats.vertices[x] for x in terminal))
                        reasons.append('typed_recursive_frontier_work_including_intermediate_vertices')
                    else:unknown.add('nonconvergent_recursive_prior')
                else:unknown.add('recursive_labels_or_types_unresolved')
            else:unknown.add('recursive_pattern_unresolved')
        state['rows']=max(0,int(rows))
        for key in state['ndv']:state['ndv'][key]=min(state['ndv'][key],state['rows'])
        if special_work is not None:own=special_work
        elif typ in ('SCAN_NODE_TABLE','DUMMY_SCAN','EXPRESSIONS_SCAN'):own=state['rows']
        elif typ in ('EXTEND','GET_V','RECURSIVE_EXTEND','HASH_JOIN','CROSS_PRODUCT','INTERSECT','AGGREGATE','DISTINCT'):own=inputs+state['rows']+extra
        elif typ=='ORDER_BY':own=inputs*max(1,inputs.bit_length())
        elif typ in ('PROJECTION','FILTER','FLATTEN','LIMIT','SKIP','UNWIND','MULTIPLICITY_REDUCER','NODE_LABEL_FILTER'):own=inputs
        else:raise ValueError('Unsupported logical operator: '+typ)
        state['work']+=own;counts[typ]=counts.get(typ,0)+1
        if raw!=state['rows'] or reasons:corrections.append({'operator':typ,'expressions':expr,'raw_rows':raw,'estimated_rows':state['rows'],'reason':reasons})
        return state
    result=visit(plan['operators'])
    return {'work':result['work'],'rows':result['rows'],'raw_planner_cost':plan['cost'],
            'raw_planner_rows':plan['cardinality'],'operator_counts':counts,'cardinality_corrections':corrections,
            'weighted_shortest_proxy':bool(shortest),'confidence':'typed_statistics_with_explicit_priors',
            'unknown_statistics':sorted(unknown),'statistical_priors':sorted(priors),
            'cost_model':COST_MODEL_VERSION,'model_version':COST_MODEL_VERSION,'cost_unit':COST_UNIT}
