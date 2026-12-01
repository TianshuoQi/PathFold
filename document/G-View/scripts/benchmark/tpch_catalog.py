"""TPC-H native G-View catalog (imported by gen_catalog.py).

Content = Neo4j/queries/index/tpch (the Neo4j+ index set of tpch_manual_setup.neo4j_file_plan):
static q2, q4, q5, q7, q8, q10, q11, q18; per parameter group q3, q12, q13, q14, q15, q19, q20.

* Integer contents (counts, and the pushed-down nation/region names, held as the id of the
  Nation/Region node: TPC-H names are unique) are G-View record views, except where G-View
  cannot evaluate the view: a date literal or a regular expression, which its grammar lacks
  (q12, q13), or the relationship type L_ORDER, whose "ORDER" its view executor mistakes for
  ORDER BY (q4). Those are table views of the same integer rows.
* Floating-point sums (revenues, quantities, stock values) are table views.
* Neo4j+ clears every per-parameter property to 0.0 before refilling it; a key without a record
  is that 0.0, and every query filters it out (> 0) or applies it (q13).
"""
from gen_catalog import record, table, one_line  # noqa: F401  (gen_catalog is the importer)


def catalog():
    v = {}
    v['VQ2'] = record('VQ2', 'CREATE VIEW AS VQ2 MATCH (s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region) RETURN s,n,r',
                      'Supplier', 's,n,r',
                      'UNWIND $ids AS nid MATCH (s:Supplier) WHERE id(s)=nid MATCH (s)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region) '
                      'RETURN id(s) AS s,id(n) AS n,id(r) AS r',
                      'MATCH (s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region) RETURN id(s) AS s,id(n) AS n,id(r) AS r',
                      batch=10000)
    # Table view of integer rows: G-View's view executor (Main.processMainView) splits the view
    # text on the substring "ORDER" to find an ORDER BY, and the relationship type L_ORDER
    # contains it (ArrayIndexOutOfBoundsException), so VQ4 cannot go through CREATE VIEW.
    v['VQ4'] = table(one_line('''
        MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
        WHERE l.commitdate < l.receiptdate
        WITH o, count(*) AS value0
        RETURN id(o) AS o, value0 AS lateCount'''))
    v['VQ7'] = record('VQ7', 'CREATE VIEW AS VQ7 MATCH (o:Orders)-[:O_CUST]->(c:Customer)-[:C_NATION]->(n:Nation) RETURN o,n',
                      'Orders', 'o,n',
                      'UNWIND $ids AS nid MATCH (o:Orders) WHERE id(o)=nid MATCH (o)-[:O_CUST]->(:Customer)-[:C_NATION]->(n:Nation) '
                      'RETURN id(o) AS o,id(n) AS n',
                      'MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(n:Nation) RETURN id(o) AS o,id(n) AS n',
                      batch=10000)
    v['VQ8'] = record('VQ8', 'CREATE VIEW AS VQ8 MATCH (o:Orders)-[:O_CUST]->(c:Customer)-[:C_NATION]->(n:Nation)-[:N_REGION]->(r:Region) RETURN o,r',
                      'Orders', 'o,r',
                      'UNWIND $ids AS nid MATCH (o:Orders) WHERE id(o)=nid MATCH (o)-[:O_CUST]->(:Customer)-[:C_NATION]->(:Nation)-[:N_REGION]->(r:Region) '
                      'RETURN id(o) AS o,id(r) AS r',
                      'MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(:Nation)-[:N_REGION]->(r:Region) RETURN id(o) AS o,id(r) AS r',
                      batch=10000)
    v['VQ5'] = table(one_line('''
        MATCH (o:Orders)
        MATCH (o)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
        WITH o, n, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
        RETURN id(o) AS o, id(n) AS n, revenue'''))
    v['VQ10'] = table(one_line('''
        MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
        WHERE l.returnflag = 'R'
        WITH o, sum(l.extendedprice * (1.0 - l.discount)) AS value0, count(*) AS value1
        RETURN id(o) AS o, value0 AS returnRevenue, value1 AS returnCount'''))
    v['VQ11'] = table(one_line('''
        MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
        WITH n, sum(ps.supplycost * ps.availqty) AS value0
        RETURN id(n) AS n, value0 AS stockValue'''))
    v['VQ18'] = table(one_line('''
        MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
        WITH o, sum(l.quantity) AS value0
        RETURN id(o) AS o, value0 AS quantitySum'''))
    # Per-parameter views: templates use the same {key} placeholders as Neo4j/queries/index/tpch/q*/parameter.cypher.
    dyn = {
        'Q3': [{'name': 'VQ3', 'kind': 'table', 'template': one_line('''
            MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
            WHERE l.shipdate > date('{date}')
            WITH o, sum(l.extendedprice * (1.0 - l.discount)) AS value0
            RETURN id(o) AS o, value0 AS revenue''')}],
        'Q12': [{'name': name, 'kind': 'table', 'template': one_line(f'''
            MATCH (l:Lineitem)-[:L_ORDER]->(o:Orders)
            WHERE l.shipmode = '{{{mode}}}' AND l.commitdate < l.receiptdate AND l.shipdate < l.commitdate
              AND l.receiptdate >= date('{{date}}') AND l.receiptdate < date('{{dateEnd}}')
            WITH o, count(*) AS value0
            RETURN id(o) AS o, value0 AS lineCount''')} for name, mode in (('VQ12A', 'shipmode1'), ('VQ12B', 'shipmode2'))],
        'Q13': [{'name': 'VQ13', 'kind': 'table', 'template': one_line('''
            MATCH (o:Orders)-[:O_CUST]->(c:Customer)
            WHERE NOT (o.comment =~ '.*{commentCore}.*')
            WITH c, count(*) AS value0
            RETURN id(c) AS c, value0 AS orderCount''')}],
        'Q14': [{'name': 'VQ14', 'kind': 'table', 'template': one_line('''
            MATCH (l:Lineitem)-[:L_PART]->(p:Part)
            WHERE l.shipdate >= date('{date}') AND l.shipdate < date('{dateEnd}')
            WITH p, sum(l.extendedprice * (1.0 - l.discount)) AS value0
            RETURN id(p) AS p, value0 AS revenue''')}],
        'Q15': [{'name': 'VQ15', 'kind': 'table', 'template': one_line('''
            MATCH (l:Lineitem)-[:L_SUPP]->(s:Supplier)
            WHERE l.shipdate >= date('{date}') AND l.shipdate < date('{dateEnd}')
            WITH s, sum(l.extendedprice * (1.0 - l.discount)) AS value0
            RETURN id(s) AS s, value0 AS revenue''')}],
        'Q19': [{'name': 'VQ19', 'kind': 'table', 'template': one_line('''
            MATCH (l:Lineitem)-[:L_PART]->(p:Part)
            WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'
            WITH p,
                 sum(CASE WHEN l.quantity >= toFloat({quantity1}) AND l.quantity <= toFloat({quantity1}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue1,
                 sum(CASE WHEN l.quantity >= toFloat({quantity2}) AND l.quantity <= toFloat({quantity2}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue2,
                 sum(CASE WHEN l.quantity >= toFloat({quantity3}) AND l.quantity <= toFloat({quantity3}) + 10.0 THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END) AS revenue3
            RETURN id(p) AS p, revenue1, revenue2, revenue3''')}],
        'Q20': [{'name': 'VQ20', 'kind': 'table', 'template': one_line('''
            MATCH (l:Lineitem)-[:L_PS]->(ps:PartSupp)
            WHERE l.shipdate >= date('{date}') AND l.shipdate < date('{dateEnd}')
            WITH ps, sum(l.quantity) AS value0
            RETURN id(ps) AS ps, value0 AS shippedQuantity''')}],
    }
    for definitions in dyn.values():
        for d in definitions:
            v[d['name']] = {'kind': 'table', 'query': None, 'dynamic': True}
    return {'workload': 'tpch', 'raw_checks': [
        'MATCH (o:Orders) WHERE o.tpchLateCnt IS NOT NULL OR o.tpchCustNation IS NOT NULL OR o.tpchQtySum IS NOT NULL RETURN count(o) AS n',
        'MATCH (s:Supplier) WHERE s.tpchRegion IS NOT NULL OR s.tpchQuarterRev IS NOT NULL RETURN count(s) AS n',
        'MATCH ()-[r:TPCH_Q5_LOCAL_REV]->() RETURN count(r) AS n'],
        'views': v, 'dynamic': dyn,
        'query_views': {'Q2': ['VQ2'], 'Q3': ['VQ3'], 'Q4': ['VQ4'], 'Q5': ['VQ5'], 'Q7': ['VQ7'], 'Q8': ['VQ8'],
                        'Q10': ['VQ10'], 'Q11': ['VQ11'], 'Q12': ['VQ12A', 'VQ12B'], 'Q13': ['VQ13'],
                        'Q14': ['VQ14'], 'Q15': ['VQ15'], 'Q18': ['VQ18'], 'Q19': ['VQ19'], 'Q20': ['VQ20']},
        'index_equivalence': {
            'VQ2': 'Supplier.tpchNationR, Supplier.tpchRegion (tpch/q2/index.cypher) as Nation/Region node ids',
            'VQ3': 'Orders.tpchRevShippedAfter (tpch/q3/cico-parameter.cypher)',
            'VQ4': 'Orders.tpchLateCnt (tpch/q4/index.cypher)',
            'VQ5': 'TPCH_Q5_LOCAL_REV {revenue} (tpch/q5/index.cypher) as (order, nation) rows',
            'VQ7': 'Orders.tpchCustNation (tpch/q7/index.cypher) as Nation node id',
            'VQ8': 'Orders.tpchCustRegion (tpch/q8/index.cypher) as Region node id',
            'VQ10': 'Orders.tpchRetRevenue, Orders.tpchRetCnt (tpch/q10/cico.cypher)',
            'VQ11': 'Nation.tpchStockValue (tpch/q11/cico.cypher)',
            'VQ12A': 'Orders.tpchQ12Mode1 (tpch/q12/parameter.cypher)',
            'VQ12B': 'Orders.tpchQ12Mode2 (tpch/q12/parameter.cypher)',
            'VQ13': 'Customer.tpchOrderCntFiltered (tpch/q13/parameter.cypher); customers without a row are 0.0',
            'VQ14': 'Part.tpchMonthRev (tpch/q14/cico-parameter.cypher)',
            'VQ15': 'Supplier.tpchQuarterRev (tpch/q15/parameter.cypher)',
            'VQ18': 'Orders.tpchQtySum (tpch/q18/index.cypher)',
            'VQ19': 'Part.tpchQ19Rev1/2/3 (tpch/q19/parameter.cypher)',
            'VQ20': 'PartSupp.tpchShipQty (tpch/q20/cico-parameter.cypher)'}}
