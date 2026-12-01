#!/usr/bin/env python3
"""Render parameter-specific BI2/BI8/BI15/BI16/BI19/BI20 indexes and NeuG query SQL.

For a fresh build, execute the rendered setup.cypher. For rebuilding, call
apply_setup(connection, render(workload, parameters), split_cypher_statements),
using split_cypher_statements from the adjacent run_workload.py module. The helper
unregisters only the affected FILL definitions and preserves existing columns.
Other indexes are untouched. Run setup on an idle connection without concurrent
queries or updates. These materializations use a fixed parameter set; changing
an indexed tag/date/window requires rebuilding. BI15 also requires rebuilding
after base updates. Its online weighted query is automatically rewritten to
the parameter-specific windowInteractionSum. The node-count queries also use
automatic rewriting.
BI8/BI16 normalization assumes the LDBC unique TAG.name invariant.
"""
import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
from string import Template

DOCS = Path(__file__).resolve().parents[3]

def timestamp(value):
    value = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if value.tzinfo is not None:
        value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value

def sql_literal(value):
    if isinstance(value, dt.datetime):
        return "TIMESTAMP('" + value.isoformat(sep=' ', timespec='microseconds') + "')"
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace('\\', '\\\\').replace("'", "\\'").replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t') + "'"
    raise TypeError(f'Unsupported parameter type: {type(value).__name__}')

# BI15's online-weight form binds these names inside pattern_agg, so they must stay
# in the emitted SQL; only the window and endpoint arguments are literals here.
PATTERN_AGG_NAMES = ('s', 't', 'arg0', 'arg1')

def pattern_agg_literals(literals):
    return {**{name: '$' + name for name in PATTERN_AGG_NAMES}, **literals}

def render(workload, parameters):
    p = dict(parameters)
    if workload == 'bi2':
        start = timestamp(p['date'])
        p.update(windowStart=start, windowMid=start+dt.timedelta(days=100), windowEnd=start+dt.timedelta(days=200))
    elif workload == 'bi8':
        p.update(startDate=timestamp(p['startDate']), endDate=timestamp(p['endDate']))
        if p['startDate'] >= p['endDate']:
            raise ValueError('BI8 requires startDate < endDate')
    elif workload == 'bi15':
        p.update(startDate=timestamp(p['startDate']), endDate=timestamp(p['endDate']))
        if p['startDate'] > p['endDate']:
            raise ValueError('BI15 requires startDate <= endDate')
        for key in ['person1Id', 'person2Id']:
            if type(p[key]) is not int:
                raise TypeError(key + ' must be an integer')
    elif workload == 'bi19':
        for key in ['city1Id', 'city2Id']:
            if type(p[key]) is not int:
                raise TypeError(key + ' must be an integer')
    elif workload == 'bi20':
        if type(p['person2Id']) is not int:
            raise TypeError('person2Id must be an integer')
        if not isinstance(p['company'], str):
            raise TypeError('company must be a string')
    elif workload == 'bi16':
        if type(p['maxKnowsLimit']) is not int:
            raise TypeError('maxKnowsLimit must be an integer')
        for letter in ['A', 'B']:
            day = dt.date.fromisoformat(str(p['date'+letter]))
            start = dt.datetime.combine(day, dt.time())
            p['date'+letter+'Start'] = start
            p['date'+letter+'End'] = start + dt.timedelta(days=1)
    else:
        raise ValueError('Expected bi2, bi8, bi15, bi16, bi19 or bi20')
    literals = {k:sql_literal(v) for k,v in p.items()}
    folder = DOCS/'NeuG/queries/index/ldbc-bi'/workload
    if workload == 'bi15':
        manifest = json.loads((DOCS/'experiments/exp-1/manifest.json').read_text())
        entry = next(q for q in manifest['queries']
                     if q['workload'] == 'bi' and q['query'] == 'BI15')['engines']['neug']
        setup = Template((DOCS/entry['parameter_setup']['path']).read_text()).substitute(literals)
        query = Template((DOCS/entry['optimized']['path']).read_text()).substitute(pattern_agg_literals(literals))
    elif workload == 'bi19':
        # BI19 consumes the shared BI14 reply counts. A private weight FILL
        # would duplicate their ownership and is not part of the online query.
        setup = ''
        query = (DOCS/'NeuG/queries/optimized/ldbc-bi/bi-19.cypher').read_text()
        query = query.replace('{}', str(p['city2Id']), 1).replace('{}', str(p['city1Id']), 1)
    elif workload == 'bi20':
        setup = (folder/'index.cypher').read_text()
        query = (DOCS/'NeuG/queries/optimized/ldbc-bi/bi-20.cypher').read_text()
        query = query.replace("'{}'", sql_literal(p['company']), 1)
        query = query.replace('{}', str(p['person2Id']))
    else:
        setup = (folder/'index.cypher').read_text() + Template((folder/'parameter.cypher').read_text()).substitute(literals)
        query = Template((DOCS/'NeuG/queries/baseline/ldbc-bi'/f'bi-{int(workload[2:])}.cypher').read_text()).substitute(literals)
    result = {'workload':workload, 'parameters':parameters, 'setup':setup, 'query':query,
              'setup_sha256':hashlib.sha256(setup.encode()).hexdigest(),
              'requires_unique_tag_names':workload in ['bi8','bi16']}
    if workload == 'bi15':
        result['baseline'] = Template((DOCS/entry['baseline']['path']).read_text()).substitute(pattern_agg_literals(literals))
        result['baseline_sha256'] = hashlib.sha256(result['baseline'].encode()).hexdigest()
        result['index_parameters'] = {
            key: p[key].isoformat(sep=' ', timespec='microseconds')
            for key in ('startDate', 'endDate')
        }
        result['requires_shared_setup'] = ['NeuG/queries/index/ldbc-bi/bi3/index.cypher']
    elif workload == 'bi19':
        result['requires_shared_setup'] = ['NeuG/queries/index/ldbc-bi/bi14/index.cypher']
    return result

def apply_setup(connection, rendered, split_statements):
    """Build/rebuild only this workload's point indexes on an idle connection.

    Unregister the old FILL definitions before replacing them. Keep columns in
    place so other FILL property IDs remain stable. Do not run concurrently with
    queries or updates while changing an index's parameter set.
    """
    if rendered['workload'] == 'bi19':
        columns = set()
        for owner, name, kind, properties in connection.execute('CALL SHOW_INDEXES() RETURN *'):
            if str(owner).upper() == 'KNOWS':
                columns.update(prop.strip() for prop in properties.strip('[]').split(','))
        required = {'bi14_case1_fwd', 'bi14_case1_rev'}
        if not required <= columns:
            raise ValueError('BI19 requires the canonical shared BI14 reply-count indexes before execution')
        return
    targets = {
        'bi2': ('TAG', {'bi2Window1MessageCount', 'bi2Window2MessageCount'}),
        'bi8': ('PERSON', {'bi8MessageCount'}),
        'bi15': ('KNOWS', {'windowInteractionSum'}),
        'bi20': ('KNOWS', {'bi20_weight'}),
        'bi16': ('PERSON', {'bi16MessageCountA', 'bi16MessageCountB'}),
    }
    table, columns = targets[rendered['workload']]
    matching = []
    for owner, name, kind, properties in connection.execute('CALL SHOW_INDEXES() RETURN *'):
        # SHOW_INDEXES can expose compiler-generated aggregate maintenance
        # columns after reopening a checkpoint. They belong to this FILL, not
        # to another public index definition.
        props = {prop.strip() for prop in properties.strip('[]').split(',')
                 if prop.strip() and not prop.strip().startswith('__neug_fill_state_')}
        if owner == table and props & columns:
            if not props <= columns:
                raise ValueError('Refusing to replace an index shared with unrelated properties: '+name)
            matching.append(name)
    for name in matching:
        list(connection.execute('CALL DROP_INDEX('+sql_literal(table)+','+sql_literal(name)+') RETURN *'))
    for statement in split_statements(rendered['setup']):
        list(connection.execute(statement))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workload', choices=['bi2','bi8','bi15','bi16','bi19','bi20'])
    parser.add_argument('--parameters', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args=parser.parse_args()
    result=render(args.workload,json.loads(args.parameters.read_text()))
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'setup.cypher').write_text(result['setup'])
    (args.output/'query.cypher').write_text(result['query'])
    if 'baseline' in result:
        (args.output/'baseline.cypher').write_text(result['baseline'])
    (args.output/'parameters.json').write_text(json.dumps({k:v for k,v in result.items() if k not in ['setup','query','baseline']},ensure_ascii=False,indent=2)+'\n')

if __name__=='__main__':
    main()
