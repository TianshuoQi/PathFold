#!/usr/bin/env python3
"""Generate the native G-View catalogs (queries/index/<workload>/views.json) for the non-BI Exp-1
workloads, and the Hetionet G-View queries (queries/optimized/hetionet/*.cypher).

Every view holds the content of one Exp-1 Neo4j+ index (Neo4j/queries/index/<workload>/...)
of this checkout, evaluated over the raw base graph:

* record views: G-View CREATE VIEW text (G-View's grammar) plus the partitioned Cypher that
  evaluates it (ParallelRecords). Integer tuples only: element ids and counts. A string-valued
  Neo4j+ index (a pushed-down name) becomes the id of the node that holds the name.
* table views (Part2TableViews): one Cypher query whose numeric rows (Long ids/counts,
  Double or Long sums, as the Neo4j+ property) are kept as-is. Used where the Neo4j+ index stores a floating-point sum,
  which G-View's integer records cannot hold (as Part2WeightedViews does for BI15/19/20).
* dynamic views: per-parameter Neo4j+ indexes (TPC-H parameter.cypher); rebuilt before each
  parameter group outside timing, as Neo4j+ rebuilds its parameter indexes.

usage: gen_catalog.py            (writes under G-View/queries)
"""
from __future__ import annotations

import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
NEO4J = ROOT / 'Neo4j/queries'


def name_anonymous(create):
    # G-View's grammar has no anonymous labelled node ("(:Post)"); name each one. Only the
    # CREATE text changes, the partition/audit queries that evaluate it stay as written.
    counter = iter(range(1, 1000))
    return re.sub(r'\(:(\w+)\)', lambda m: f'(anon{next(counter)}:{m.group(1)})', create)


def record(name, create, label, columns, partition, audit, batch=1000):
    assert create.startswith(f'CREATE VIEW AS {name} '), name
    create = name_anonymous(create)
    return {'kind': 'record', 'create': create,
            'spec': {'label': label, 'columns': columns, 'batch_size': batch,
                     'partition_query': partition, 'audit_query': audit}}


def table(query):
    return {'kind': 'table', 'query': query}


def one_line(text):
    return re.sub(r'\s+', ' ', text).strip()


# ----------------------------------------------------------------------------------- Hetionet
def hetionet():
    views, query_views, equivalence, queries = {}, {}, {}, {}
    prop_view = {}
    for index in sorted((NEO4J / 'index/hetionet').glob('*/index.cypher')):
        text = index.read_text()
        statements = [s.strip() for s in re.sub(r'(?m)^\s*//.*$', '', text).split(';') if s.strip()]
        build = [s for s in statements if 'count(*) AS prefixCount' in s]
        assert len(build) == 1, index
        body = build[0]
        key = re.search(r'WITH (\w+), count\(\*\) AS prefixCount', body).group(1)
        prop = re.search(r'SET \w+\.(\w+) = prefixCount', body).group(1)
        pattern = body.split('WITH ')[0].strip()
        label = re.search(r'\(' + key + r':(\w+)\)', pattern).group(1)
        if prop in prop_view:
            # 3-12, 3-16 and 4-01 reuse the index of 3-11, 3-15 and 3-03 (identical files; the
            # manifest builds it once), so they read the same view.
            continue
        name = 'VH_' + index.parent.name.split('-')[0] + '_' + index.parent.name.split('-')[1]
        # The key node is bound by the partition, so its MATCH keeps every other hop.
        bound = pattern.replace(f'({key}:{label})', f'({key})')
        views[name] = record(
            name,
            one_line(f'CREATE VIEW AS {name} {pattern} WITH {key},COUNT(*) AS prefixCount RETURN {key},prefixCount'),
            label, f'{key},prefixCount',
            one_line(f'UNWIND $ids AS nid MATCH ({key}:{label}) WHERE id({key})=nid {bound} '
                     f'RETURN id({key}) AS {key},count(*) AS prefixCount'),
            one_line(f'{pattern} RETURN id({key}) AS {key},count(*) AS prefixCount'))
        equivalence[name] = f'{label}.{prop} (Neo4j/queries/index/hetionet/{index.parent.name}/index.cypher)'
        prop_view[prop] = name
    for path in sorted((NEO4J / 'optimized/hetionet').glob('*.cypher')):
        text = path.read_text()
        lines = [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith('//')]
        first = re.match(r'MATCH \((\w+):(\w+)\)(.*)$', lines[0])
        key, label, rest = first.groups()
        where = re.match(r'WHERE (\w+)\.(\w+) > 0$', lines[1].strip())
        assert where and where.group(1) == key, path
        prop = where.group(2)
        view = prop_view[prop]
        tail = lines[2:]
        assert tail[-1].strip() == f'RETURN coalesce(sum({key}.{prop}), 0) AS count', path
        assert all(prop not in l for l in tail[:-1]), path
        name = path.stem
        body = [f'// {name} = Neo4j+ optimized/hetionet/{name}.cypher; {label}.{prop} -> {view} [{key}, prefixCount].',
                '// G-View reads its records natively (UNWIND, as upstream processUseViewRecord): each record',
                '// seeks its key node by id, the remaining baseline hops are matched as in Neo4j+, and the',
                '// stored count replaces the property read. Records exist only for keys with count > 0.',
                f'UNWIND ${view} AS row',
                f'MATCH ({key}:{label}) WHERE id({key}) = row[0]',
                f'MATCH ({key}){rest}', *tail[:-1],
                'RETURN coalesce(sum(row[1]), 0) AS count', '']
        queries[name] = '\n'.join(body)
        query_views[name] = [view]
    return {'workload': 'hetionet', 'raw_checks': [
        f'MATCH (n) WHERE n.{p} IS NOT NULL RETURN count(n) AS n' for p in sorted(prop_view)][:3],
        'views': views, 'dynamic': {}, 'query_views': query_views,
        'index_equivalence': equivalence}, queries


# --------------------------------------------------------------------------------------- LSQB
def lsqb():
    v = {}
    q1 = ('(forum:Forum)-[:CONTAINER_OF]->(:Post)<-[:REPLY_OF]-(:Comment)'
          '-[:HAS_TAG]->(:Tag)-[:HAS_TYPE]->(:TagClass)')
    v['VQ1'] = record('VQ1', f'CREATE VIEW AS VQ1 MATCH {q1} WITH forum,COUNT(*) AS pathCount RETURN forum,pathCount',
                      'Forum', 'forum,pathCount',
                      'UNWIND $ids AS nid MATCH (forum:Forum) WHERE id(forum)=nid MATCH ' + q1.replace('(forum:Forum)', '(forum)') +
                      ' RETURN id(forum) AS forum,count(*) AS pathCount',
                      f'MATCH {q1} RETURN id(forum) AS forum,count(*) AS pathCount')
    fwd = ('(replyAuthor:Person)-[knows:KNOWS]->(postAuthor:Person),'
           '(replyAuthor)<-[:HAS_CREATOR]-(comment:Comment)-[:REPLY_OF]->(:Post)-[:HAS_CREATOR]->(postAuthor)')
    rev = ('(person1:Person)-[knows:KNOWS]->(person2:Person),'
           '(person2)<-[:HAS_CREATOR]-(comment:Comment)-[:REPLY_OF]->(:Post)-[:HAS_CREATOR]->(person1)')
    for name, pattern, start in (('VQ2F', fwd, 'replyAuthor'), ('VQ2R', rev, 'person1')):
        v[name] = record(name, f'CREATE VIEW AS {name} MATCH {pattern} WITH knows,COUNT(comment) AS replyCount RETURN knows,replyCount',
                         'Person', 'knows,replyCount',
                         f'UNWIND $ids AS nid MATCH ({start}:Person) WHERE id({start})=nid MATCH ' +
                         pattern.replace(f'({start}:Person)', f'({start})', 1) +
                         ' RETURN id(knows) AS knows,count(comment) AS replyCount',
                         f'MATCH {pattern} RETURN id(knows) AS knows,count(comment) AS replyCount')
    # Each person's country, as the Country node id (country ids are unique), as TPC-H VQ7 holds
    # an order's nation. Neo4j+ stores country.id in Person.lsqb_q3_country_id.
    q3 = '(person:Person)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country:Country)'
    v['VQ3'] = record('VQ3', f'CREATE VIEW AS VQ3 MATCH {q3} RETURN person,country',
                      'Person', 'person,country',
                      'UNWIND $ids AS nid MATCH (person:Person) WHERE id(person)=nid MATCH ' +
                      q3.replace('(person:Person)', '(person)') + ' RETURN id(person) AS person,id(country) AS country',
                      f'MATCH {q3} RETURN id(person) AS person,id(country) AS country')
    v['VQ4'] = record('VQ4', 'CREATE VIEW AS VQ4 MATCH (message:Message)<-[:LIKES]-(:Person),(message)<-[:REPLY_OF]-(:Comment) '
                      'WITH message,COUNT(*) AS cnt RETURN message,cnt',
                      'Message', 'message,cnt',
                      'UNWIND $ids AS nid MATCH (message:Message) WHERE id(message)=nid '
                      'MATCH (message)<-[:LIKES]-(:Person),(message)<-[:REPLY_OF]-(:Comment) RETURN id(message) AS message,count(*) AS cnt',
                      'MATCH (message:Message)<-[:LIKES]-(:Person),(message)<-[:REPLY_OF]-(:Comment) RETURN id(message) AS message,count(*) AS cnt',
                      batch=10000)
    v['VQ5'] = record('VQ5', 'CREATE VIEW AS VQ5 MATCH (message:Message)<-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag) '
                      'WITH message,tag2,COUNT(*) AS pathCount RETURN message,tag2,pathCount',
                      'Message', 'message,tag2,pathCount',
                      'UNWIND $ids AS nid MATCH (message:Message) WHERE id(message)=nid '
                      'MATCH (message)<-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag) RETURN id(message) AS message,id(tag2) AS tag2,count(*) AS pathCount',
                      'MATCH (message:Message)<-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag) RETURN id(message) AS message,id(tag2) AS tag2,count(*) AS pathCount',
                      batch=10000)
    # Every person, as the Neo4j+ index (count {} is 0 for persons without such neighbours).
    v['VQ6'] = record('VQ6', 'CREATE VIEW AS VQ6 MATCH (person:Person) OPTIONAL MATCH (person)-[:KNOWS]-(neighbor:Person)-[:HAS_INTEREST]->(tag:Tag) '
                      'WITH person,COUNT(tag) AS neighborInterestCount RETURN person,neighborInterestCount',
                      'Person', 'person,neighborInterestCount',
                      'UNWIND $ids AS nid MATCH (person:Person) WHERE id(person)=nid '
                      'RETURN id(person) AS person,count { MATCH (person)-[:KNOWS]-(neighbor:Person)-[:HAS_INTEREST]->(:Tag) } AS neighborInterestCount',
                      'MATCH (person:Person) RETURN id(person) AS person,count { MATCH (person)-[:KNOWS]-(neighbor:Person)-[:HAS_INTEREST]->(:Tag) } AS neighborInterestCount')
    # Every message, both counts of the Neo4j+ index in one record (as BI5's VBI5).
    v['VQ7'] = record('VQ7', 'CREATE VIEW AS VQ7 MATCH (message:Message) OPTIONAL MATCH (message)<-[like:LIKES]-(liker:Person) '
                      'WITH message,COUNT(like) AS likeCount OPTIONAL MATCH (message)<-[reply:REPLY_OF]-(replier:Comment) '
                      'WITH message,likeCount,COUNT(reply) AS replyCount RETURN message,likeCount,replyCount',
                      'Message', 'message,likeCount,replyCount',
                      'UNWIND $ids AS nid MATCH (message:Message) WHERE id(message)=nid '
                      'RETURN id(message) AS message,count { MATCH (message)<-[:LIKES]-(:Person) } AS likeCount,'
                      'count { MATCH (message)<-[:REPLY_OF]-(:Comment) } AS replyCount',
                      'MATCH (message:Message) RETURN id(message) AS message,count { MATCH (message)<-[:LIKES]-(:Person) } AS likeCount,'
                      'count { MATCH (message)<-[:REPLY_OF]-(:Comment) } AS replyCount',
                      batch=10000)
    q8 = ('MATCH (tag1:Tag)<-[:HAS_TAG]-(message:Message)<-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag) '
          'WHERE NOT EXISTS { MATCH (comment)-[:HAS_TAG]->(tag1) } AND tag1 <> tag2')
    v['VQ8'] = record('VQ8', 'CREATE VIEW AS VQ8 MATCH (tag1:Tag)<-[:HAS_TAG]-(message:Message)<-[:REPLY_OF]-(comment:Comment)-[:HAS_TAG]->(tag2:Tag) '
                      'WITH tag1,tag2,COUNT(*) AS pathCount RETURN tag1,tag2,pathCount',
                      'Tag', 'tag1,tag2,pathCount',
                      'UNWIND $ids AS nid MATCH (tag1:Tag) WHERE id(tag1)=nid ' + q8.replace('MATCH (tag1:Tag)', 'MATCH (tag1)', 1) +
                      ' RETURN id(tag1) AS tag1,id(tag2) AS tag2,count(*) AS pathCount',
                      q8 + ' RETURN id(tag1) AS tag1,id(tag2) AS tag2,count(*) AS pathCount', batch=10)
    return {'workload': 'lsqb', 'raw_checks': [
        'MATCH (f:Forum) WHERE f.lsqb_q1_path_count IS NOT NULL RETURN count(f) AS n',
        'MATCH ()-[r:LSQB_Q5_TAG2|LSQB_Q8_TAG_PAIR]->() RETURN count(r) AS n',
        'MATCH (m:Message) WHERE m.q4_msg_cnt IS NOT NULL OR m.q7_like_cnt IS NOT NULL RETURN count(m) AS n',
        'MATCH (p:Person) WHERE p.lsqb_q3_country_id IS NOT NULL RETURN count(p) AS n'],
        'views': v, 'dynamic': {},
        'query_views': {'Q1': ['VQ1'], 'Q2': ['VQ2F', 'VQ2R'], 'Q3': ['VQ3'], 'Q4': ['VQ4'], 'Q5': ['VQ5'], 'Q6': ['VQ6'],
                        'Q7': ['VQ7'], 'Q8': ['VQ8']},
        'index_equivalence': {
            'VQ1': 'Forum.lsqb_q1_path_count (lsqb/q1/index.cypher)',
            'VQ2F': 'KNOWS.q2_cnt_fwd (lsqb/q2/index.cypher), keyed by the KNOWS id',
            'VQ2R': 'KNOWS.q2_cnt_rev (lsqb/q2/index.cypher), keyed by the KNOWS id',
            'VQ3': 'Person.lsqb_q3_country_id (lsqb/q3/index.cypher) as the Country node id (country ids are unique)',
            'VQ4': 'Message.q4_msg_cnt (lsqb/q4/index.cypher)',
            'VQ5': 'LSQB_Q5_TAG2 {pathCount} (lsqb/q5/index.cypher) as (message, tag2) records',
            'VQ6': 'Person.lsqb_q6_neighbor_interest_count (lsqb/q6/index.cypher), every person',
            'VQ7': 'Message.q7_like_cnt, Message.q7_reply_count (lsqb/q7/index.cypher), every message',
            'VQ8': 'LSQB_Q8_TAG_PAIR {pathCount} (lsqb/q8/index.cypher) as (tag1, tag2) records'}}


# ----------------------------------------------------------------------------------- FinBench
WINDOW = '1627020616747 < {e}.timestamp AND {e}.timestamp < 1669690342640'


def finbench():
    w = lambda e: WINDOW.format(e=e)
    v = {}
    invest = f'(person:Person)-[edge:invest]->(company:Company)'
    v['VTCR10_COUNT'] = record(
        'VTCR10_COUNT', f'CREATE VIEW AS VTCR10_COUNT MATCH {invest} WHERE {w("edge")} '
        'WITH person,COUNT(DISTINCT(company)) AS companyCount RETURN person,companyCount',
        'Person', 'person,companyCount',
        f'UNWIND $ids AS nid MATCH (person:Person) WHERE id(person)=nid MATCH (person)-[edge:invest]->(company:Company) '
        f'WHERE {w("edge")} RETURN id(person) AS person,count(DISTINCT company) AS companyCount',
        f'MATCH {invest} WHERE {w("edge")} RETURN id(person) AS person,count(DISTINCT company) AS companyCount')
    pair = '(person1:Person)-[edge1:invest]->(company:Company)<-[edge2:invest]-(person2:Person)'
    v['VTCR10_PAIR'] = record(
        'VTCR10_PAIR', f'CREATE VIEW AS VTCR10_PAIR MATCH {pair} WHERE {w("edge1")} AND {w("edge2")} '
        'WITH person1,person2,COUNT(DISTINCT(company)) AS sharedCompanyCount RETURN person1,person2,sharedCompanyCount',
        'Person', 'person1,person2,sharedCompanyCount',
        'UNWIND $ids AS nid MATCH (person1:Person) WHERE id(person1)=nid '
        'MATCH (person1)-[edge1:invest]->(company:Company)<-[edge2:invest]-(person2:Person) '
        f'WHERE {w("edge1")} AND {w("edge2")} '
        'RETURN id(person1) AS person1,id(person2) AS person2,count(DISTINCT company) AS sharedCompanyCount',
        f'MATCH {pair} WHERE {w("edge1")} AND {w("edge2")} '
        'RETURN id(person1) AS person1,id(person2) AS person2,count(DISTINCT company) AS sharedCompanyCount')
    v['VTCR11'] = table(one_line(f'''
        MATCH (source:Person)
        CALL (source) {{
          MATCH path = (source)-[:guarantee*1..5]->(person:Person)
          WHERE all(edge IN relationships(path) WHERE {w("edge")})
          WITH DISTINCT source, person
          MATCH (person)-[:apply]->(loan:Loan)
          WITH DISTINCT source, loan
          RETURN sum(loan.loanAmount) AS loanAmount, count(loan) AS loanCount
        }}
        WITH source, loanAmount, loanCount WHERE loanCount > 0
        RETURN id(source) AS source, loanAmount AS loanAmount, loanCount'''))
    v['VTCR13'] = table(one_line(f'''
        MATCH (source:Account)-[edge:transfer]->(destination:Account)<-[:own]-(company:Company)
        USING SCAN edge:transfer
        USING JOIN ON destination
        WHERE {w("edge")}
        WITH source, destination, sum(edge.amount) AS transferAmount
        RETURN id(source) AS source, id(destination) AS destination, transferAmount AS transferAmount'''))
    v['VTCR6'] = table(one_line(f'''
        MATCH (:Account)-[incoming:transfer]->(mid:Account)
        WHERE {w("incoming")} AND incoming.amount > 0.0
        WITH mid, count(incoming) AS inCount, sum(incoming.amount) AS inSum
        RETURN id(mid) AS mid, inCount, inSum AS inSum'''))
    for name, pattern, key in (('VTCR7_IN', '(:Account)-[edge:transfer|withdraw]->(account:Account)', 'account'),
                               ('VTCR7_OUT', '(account:Account)-[edge:transfer|withdraw]->(:Account)', 'account'),
                               ('VTCR9_OUT', '(account:Account)-[edge:transfer]->(:Account)', 'account'),
                               ('VTCR9_IN', '(:Account)-[edge:transfer]->(account:Account)', 'account')):
        v[name] = table(one_line(f'''
            MATCH {pattern}
            WHERE {w("edge")} AND edge.amount > 0.0
            WITH {key}, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
            RETURN id({key}) AS {key}, edgeCount, edgeAmount AS edgeAmount'''))
    v['VTCR9_LOAN'] = table(one_line(f'''
        MATCH (loan:Loan)-[deposit:deposit]->(account:Account)-[repay:repay]->(loan)
        WHERE {w("deposit")} AND deposit.amount > 0.0 AND {w("repay")} AND repay.amount > 0.0
          AND 0.0 * repay.amount < deposit.amount AND deposit.amount < 1000000000.0 * repay.amount
        WITH account, count(*) AS pairCount, sum(deposit.amount) AS depositAmount, sum(repay.amount) AS repayAmount
        RETURN id(account) AS account, pairCount, depositAmount AS depositAmount, repayAmount AS repayAmount'''))
    return {'workload': 'finbench', 'raw_checks': [
        'MATCH (p:Person) WHERE p.tcr10InvestCompanyCount IS NOT NULL OR p.tcr11LoanCount IS NOT NULL RETURN count(p) AS n',
        'MATCH (a:Account) WHERE a.tcr6TransferInCount IS NOT NULL OR a.tcr7InCount IS NOT NULL OR a.tcr9LoanPairCount IS NOT NULL RETURN count(a) AS n',
        'MATCH ()-[r:FINBENCH_TCR10_INTERSECTION|FINBENCH_TCR13_TRANSFER_AGG]->() RETURN count(r) AS n'],
        'views': v, 'dynamic': {},
        'query_views': {'TCR6': ['VTCR6'], 'TCR7': ['VTCR7_IN', 'VTCR7_OUT'],
                        'TCR9': ['VTCR9_LOAN', 'VTCR9_IN', 'VTCR9_OUT'],
                        'TCR10': ['VTCR10_COUNT', 'VTCR10_PAIR'], 'TCR11': ['VTCR11'], 'TCR13': ['VTCR13']},
        'index_equivalence': {
            'VTCR6': 'Account.tcr6TransferInCount/tcr6TransferInSum (finbench/tcr6/index.cypher); accounts with incoming transfers',
            'VTCR7_IN': 'Account.tcr7InCount/tcr7InAmount (finbench/tcr7/index.cypher)',
            'VTCR7_OUT': 'Account.tcr7OutCount/tcr7OutAmount (finbench/tcr7/index.cypher)',
            'VTCR9_IN': 'Account.tcr9TransferInCount/Amount (finbench/tcr9/index.cypher)',
            'VTCR9_OUT': 'Account.tcr9TransferOutCount/Amount (finbench/tcr9/index.cypher)',
            'VTCR9_LOAN': 'Account.tcr9LoanPairCount/DepositAmount/RepayAmount (finbench/tcr9/index.cypher)',
            'VTCR10_COUNT': 'Person.tcr10InvestCompanyCount (finbench/tcr10/index.cypher); persons with invests',
            'VTCR10_PAIR': 'FINBENCH_TCR10_INTERSECTION {sharedCompanyCount} (finbench/tcr10/index.cypher)',
            'VTCR11': 'Person.tcr11LoanAmount/tcr11LoanCount (finbench/tcr11/index.cypher); sources with loans',
            'VTCR13': 'FINBENCH_TCR13_TRANSFER_AGG {transferAmount} (finbench/tcr13/index.cypher)'},
        'defaults': 'Neo4j+ sets 0 / 0.0 on every key the index does not reach; the queries apply the same default.'}


def write(catalog, queries=None):
    out = ROOT / 'G-View/queries/index' / catalog['workload']
    out.mkdir(parents=True, exist_ok=True)
    catalog['source'] = 'Exp-1 Neo4j+ index set of this checkout (Neo4j/queries/index/%s)' % catalog['workload']
    (out / 'views.json').write_text(json.dumps(catalog, indent=1) + '\n')
    if queries:
        (ROOT / 'G-View/queries/optimized' / catalog['workload']).mkdir(parents=True, exist_ok=True)
        for name, text in queries.items():
            (ROOT / 'G-View/queries/optimized' / catalog['workload'] / f'{name}.cypher').write_text(text)


if __name__ == '__main__':
    het, het_queries = hetionet()
    write(het, het_queries)
    write(lsqb())
    write(finbench())
    tpch = HERE / 'tpch_catalog.py'
    if tpch.exists():
        import importlib.util
        spec = importlib.util.spec_from_file_location('tpch_catalog', tpch)
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        write(module.catalog())
    print('ok')
