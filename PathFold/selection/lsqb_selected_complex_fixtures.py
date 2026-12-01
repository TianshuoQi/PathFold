"""Check selected explicit LSQB Q4-Q9 plans on contract-valid small bags.

This post-selection development check uses an independent graph oracle and
executes exact generated DDL/FILL and query texts with implicit rewriting off.
Broader bags are exercised only for plans whose reviewed prerequisites hold.
"""
import argparse
from collections import Counter
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess


REPOSITORY = Path(__file__).resolve().parents[1]
DEFAULT_ORACLE = REPOSITORY / 'selection/tests/fixtures/lsqb_complex_bags.json'
EDGE_TYPES = [('Person_knows_Person','Person','Person'), ('Person_hasInterest_Tag','Person','Tag'),
    ('Post_hasTag_Tag','Post','Tag'), ('Comment_hasTag_Tag','Comment','Tag'),
    ('Comment_replyOf_Post','Comment','Post'), ('Comment_replyOf_Comment','Comment','Comment'),
    ('Post_hasCreator_Person','Post','Person'), ('Comment_hasCreator_Person','Comment','Person'),
    ('Person_likes_Post','Person','Post'), ('Person_likes_Comment','Person','Comment')]
QIDS = {'q4','q5','q6','q7','q8','q9'}


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(value,indent=2,sort_keys=True)+'\n')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def setup(nodes, edges):
    commands = [f'CREATE NODE TABLE {label}({label}Id INT64 PRIMARY KEY)' for label in nodes]
    commands += [f'CREATE REL TABLE {name}(FROM {src} TO {dst})' for name,src,dst in EDGE_TYPES]
    commands += ['CREATE ' + ','.join(f'(:{label} {{{label}Id:{value}}})' for value in values)
                 for label,values in nodes.items() if values]
    for name,src,dst in EDGE_TYPES:
        commands += [f'MATCH (a:{src} {{{src}Id:{a}}}), (b:{dst} {{{dst}Id:{b}}}) '
                     f'CREATE (a)-[:{name}]->(b)' for a,b in edges[name]]
    return commands


def oracle(nodes, edges):
    knows = Counter()
    for a,b in edges['Person_knows_Person']:
        knows[a,b] += 1
        knows[b,a] += 1
    interests = Counter(a for a,_ in edges['Person_hasInterest_Tag'])
    q6, paths = 0, Counter()
    for a in nodes['Person']:
        for b in nodes['Person']:
            for c in nodes['Person']:
                if a == c:
                    continue
                count = knows[a,b] * knows[b,c]
                q6 += count * interests[c]
                if not knows[a,c]:
                    paths[c] += count
    q9 = sum(paths[p] * interests[p] for p in nodes['Person'])
    tags, creators, likes, replies = {}, Counter(), Counter(), Counter()
    for label in ('Post','Comment'):
        for message in nodes[label]:
            tags[label,message] = Counter(t for m,t in edges[label+'_hasTag_Tag'] if m == message)
            creators[label,message] = sum(m == message for m,_ in edges[label+'_hasCreator_Person'])
            likes[label,message] = sum(m == message for _,m in edges['Person_likes_'+label])
            replies[label,message] = sum(m == message for _,m in edges['Comment_replyOf_'+label])
    q5, q8 = 0, 0
    for label in ('Post','Comment'):
        for comment,message in edges['Comment_replyOf_'+label]:
            for t1,n1 in tags[label,message].items():
                for t2,n2 in tags['Comment',comment].items():
                    if t1 != t2:
                        q5 += n1*n2
                        if not tags['Comment',comment][t1]:
                            q8 += n1*n2
    q4 = sum(sum(ts.values()) * creators[m] * likes[m] * replies[m] for m,ts in tags.items())
    q7 = sum(sum(ts.values()) * creators[m] * max(1,likes[m]) * max(1,replies[m]) for m,ts in tags.items())
    return dict(q4=q4,q5=q5,q6=q6,q7=q7,q8=q8,q9=q9)


def contract_violations(edges, contracts):
    """Check row functionality across the declared complete type union."""
    labels = {name:(source,destination) for name,source,destination in EDGE_TYPES}
    violations = []
    for contract in contracts:
        pairs = []
        for name in contract['types']:
            for source,destination in edges.get(name, []):
                src_label,dst_label = labels[name]
                pairs.append(((src_label,source),(dst_label,destination)))
        checks = [('unique_endpoints', Counter(pairs)),
                  ('at_most_one_outgoing', Counter(source for source,_ in pairs)),
                  ('at_most_one_incoming', Counter(destination for _,destination in pairs))]
        for field, counts in checks:
            if contract.get(field) is True and any(count > 1 for count in counts.values()):
                violations.append(dict(types=contract['types'], contract=field,
                    violations=[dict(binding=key,rows=count) for key,count in counts.items() if count>1]))
    return violations


def contract_graph(edges, contracts):
    """Build a deterministic fixture satisfying the archived prerequisites.

    This transforms only the synthetic test graph. It neither changes benchmark
    data nor weakens declarations, and preserves parallel edges on unrestricted
    relationships. Every discarded synthetic row is recorded.
    """
    result = {name:[] for name in edges}
    removed = []
    for name,_,_ in EDGE_TYPES:
        for occurrence, edge in enumerate(edges[name]):
            result[name].append(edge)
            violated = contract_violations(result, contracts)
            if violated:
                result[name].pop()
                removed.append(dict(relationship=name, occurrence=occurrence, edge=edge,
                                    violated_contracts=violated))
    if contract_violations(result, contracts):
        raise ValueError('Constructed small graph violates declared source contracts')
    return result, removed


def overlapping_typed_ids(nodes, edges):
    """Rename IDs independently per type, creating cross-type collisions."""
    mappings = {label:{value:index for index,value in enumerate(values)} for label,values in nodes.items()}
    result_nodes = {label:list(mapping.values()) for label,mapping in mappings.items()}
    result_edges = {name:[[mappings[source][left],mappings[destination][right]] for left,right in edges[name]]
        for name,source,destination in EDGE_TYPES}
    return result_nodes,result_edges


def run(root, *, oracle_path=DEFAULT_ORACLE, contract_reviews=None):
    root,oracle_path = Path(root).resolve(),Path(oracle_path).resolve()
    source = Path(read(root/'manifest.json')['source'])
    output = root/'validation/selected-generated-plans/complex-fixtures'
    if output.exists():
        raise ValueError('Keep prior fixture evidence immutable; use a fresh validation output')
    output.mkdir(parents=True)
    fixture = read(oracle_path)
    nodes, wider_edges = fixture['nodes'],fixture['edge_bags']
    contracts = read(source/'prepare/job.json')['constraints'].get('relationships',[])
    scoped_edges,removed = contract_graph(wider_edges,contracts)
    save(output/'fixture-construction.json',dict(source_oracle=str(oracle_path),
        source_oracle_sha256=sha(oracle_path), declared_contracts=contracts,
        original_bag_contract_violations=contract_violations(wider_edges,contracts),
        discarded_synthetic_rows=removed, fixture_data_only=True,
        contract_valid_expected=oracle(nodes,scoped_edges), wider_bag_expected=oracle(nodes,wider_edges)))
    builds = read(source/'plans/native-builds.json')
    prepared = read(source/'plans/prepared.json')
    plans = {plan['id']:plan for plan in prepared['pending_plans']}
    jobs = {job['id']:job for job in prepared['jobs']}
    selection_proofs_path = root/'validation/selected-generated-plans/summary.json'
    selected = {row['plan_id']:plans[row['plan_id']] for row in read(selection_proofs_path)['rows']
                if row['query_id'] in QIDS}
    originals = {q['id']:q['cypher'] for q in read(source/'plans/native-enumeration.json')['input']['queries']
                 if q['id'] in QIDS}
    reviewed = read(contract_reviews)['plans'] if contract_reviews else {}
    broader,eligibility = {},{}
    for identifier,plan in selected.items():
        review = reviewed.get(identifier,{})
        cypher = jobs[plan['evidence']['components'][0]['job_id']]['cypher']
        if review:
            if review.get('generated_query_sha256') != hashlib.sha256(cypher.encode()).hexdigest():
                raise ValueError('Contract review is for a different generated query: '+identifier)
            if review.get('requires') != plan['requires']:
                raise ValueError('Contract review is for different materializations: '+identifier)
        known = review.get('actual_dependencies_reviewed') is True
        actual = review.get('relationship_contracts',[])
        invalid = contract_violations(wider_edges,actual) if known else []
        if known and not invalid:
            broader[identifier] = plan
        eligibility[identifier] = dict(actual_dependencies_reviewed=known, reviewed_dependencies=review,
            broader_bag_eligible=known and not invalid, broader_bag_violations=invalid)
    save(output/'plan-contract-scope.json',eligibility)
    runner = (root/'engine/validation-binaries/index_rewrite_fixture_runner').resolve()
    env = {**os.environ,'LD_LIBRARY_PATH':str((root/'engine').resolve()),'NEUG_DISABLE_INDEX_REWRITE':'1'}
    env.pop('NEUG_INDEX_REWRITE_ALLOW_TARGETS',None)

    def execute(mode, fixture_nodes, edges, chosen):
        folder = output/mode
        folder.mkdir()
        expected = oracle(fixture_nodes,edges)
        required = sorted({cid for plan in chosen.values() for cid in plan['requires']})
        queries = [dict(id='original:'+qid,cypher=cypher) for qid,cypher in sorted(originals.items())]
        owners = {row['id']:row['id'].split(':')[1] for row in queries}
        for identifier,plan in sorted(chosen.items()):
            owners[identifier] = plan['query_id']
            queries.append(dict(id=identifier,cypher=jobs[plan['evidence']['components'][0]['job_id']]['cypher']))
        commands = setup(fixture_nodes,edges)+[command for cid in required for command in builds[cid]['commands']]
        save(folder/'input.json',dict(commands=commands,queries=queries))
        with (folder/'runner.log').open('w') as log:
            process = subprocess.run([str(runner),str(folder/'input.json'),str(folder/'output.json')],
                env=env,stdout=log,stderr=subprocess.STDOUT,timeout=180)
        raw = read(folder/'output.json') if (folder/'output.json').exists() else {}
        observed = {row['id']:row for row in raw.get('queries',[])}
        passed = process.returncode==0 and set(observed)==set(owners)
        rows = []
        for query in queries:
            actual = observed.get(query['id'],{})
            wanted = [[expected[owners[query['id']]]]]
            ok = bool(actual.get('ok') and actual.get('rows')==wanted and
                actual.get('columns')==['count'] and actual.get('types')==['int64_array'])
            passed &= ok
            rows.append(dict(id=query['id'],query_id=owners[query['id']],passed=ok,
                expected=wanted,observed=actual.get('rows'),error=actual.get('error')))
        save(folder/'oracle.json',dict(nodes=fixture_nodes,edge_bags=edges,expected=expected))
        return dict(mode=mode,passed=passed,returncode=process.returncode,queries=rows,
            exact_generated_plan_ids=sorted(chosen), required_candidates=required,
            evidence_sha256={name:sha(folder/name) for name in ('input.json','output.json','oracle.json')
                             if (folder/name).exists()})

    collision_nodes,collision_edges = overlapping_typed_ids(nodes,scoped_edges)
    if contract_violations(collision_edges,contracts) or oracle(collision_nodes,collision_edges)!=oracle(nodes,scoped_edges):
        raise ValueError('Typed ID renaming changed graph semantics or source contracts')
    results = [execute('contract-bags',nodes,scoped_edges,selected),
               execute('empty',nodes,{name:[] for name in wider_edges},selected),
               execute('empty-vertices',{label:[] for label in nodes},{name:[] for name in wider_edges},selected),
               execute('typed-id-collisions',collision_nodes,collision_edges,selected)]
    if broader:
        results.append(execute('broader-bags',nodes,wider_edges,broader))
    paths = [Path(__file__),oracle_path,source/'plans/native-builds.json',source/'plans/prepared.json',
        source/'prepare/job.json',selection_proofs_path,root/'manifest.json',runner,root/'engine/libneug.so']
    if contract_reviews:
        paths.append(Path(contract_reviews))
    passed = all(row['passed'] for row in results)
    summary = dict(status='passed' if passed else 'failed',generated_plan_count=len(selected),
        contract_valid_generated_cases=4*len(selected),broader_bag_generated_cases=len(broader),
        total_query_cases=sum(len(row['queries']) for row in results),
        all_actual_dependencies_reviewed=all(row['actual_dependencies_reviewed'] for row in eligibility.values()),
        implicit_rewrite_enabled=False,exact_generated_query_texts=True,exact_generated_ddl_fill=True,
        used_for_selection=False,scope='selected Q4-Q9 witnesses on independent finite graphs; not a universal proof',
        rows=results,evidence_sha256={str(path):sha(path) for path in paths})
    save(output/'summary.json',summary)
    print(json.dumps({key:value for key,value in summary.items() if key not in ('rows','evidence_sha256')}))
    if not passed:
        raise ValueError('Some selected generated query failed its independent finite graph oracle')
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--oracle',type=Path,default=DEFAULT_ORACLE)
    parser.add_argument('--contract-reviews',type=Path)
    args = parser.parse_args(argv)
    run(args.root,oracle_path=args.oracle,contract_reviews=args.contract_reviews)


if __name__=='__main__':
    main()
