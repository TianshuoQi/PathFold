"""End-to-end BI automatic-rewrite regressions with duplicates and empty groups.

Run with the same NeuG native runtime used by run_workload.py.
"""
from pathlib import Path
import pytest

Database = pytest.importorskip("neug.database").Database

ROOT = Path(__file__).resolve().parents[4]
PARAMS = {"country": "India", "endDate": "2012-12-17", "tag": "tag", "tagClass": "class", "date": "2011-01-01"}


def read(area, name, filename):
    folder = ROOT / "NeuG/queries" / area / "ldbc-bi"
    path = folder / name / filename if area == "index" else folder / f"bi-{int(name[2:])}.cypher"
    return path.read_text()


def fill(query, name, params=PARAMS):
    from run_workload import fill_bi_template
    return fill_bi_template(f"bi-{int(name[2:])}.cypher", query, params)


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "bi"), mode="w", max_thread_num=1)
    c = db.connect()
    import run_workload as rw
    def run(q, parameters=None): return list(c.execute(q, parameters=parameters or {}))
    def setup(q):
     for x in rw.split_cypher_statements(q): run(x)
    setup('''CREATE NODE TABLE PERSON(id INT64, firstName STRING, lastName STRING, creationDate TIMESTAMP, PRIMARY KEY(id));
    CREATE NODE TABLE PLACE(id INT64, name STRING, type STRING, PRIMARY KEY(id));
    CREATE NODE TABLE POST(id INT64, creationDate TIMESTAMP, PRIMARY KEY(id));
    CREATE NODE TABLE COMMENT(id INT64, creationDate TIMESTAMP, PRIMARY KEY(id));
    CREATE NODE TABLE TAG(id INT64, name STRING, PRIMARY KEY(id));
    CREATE NODE TABLE TAGCLASS(id INT64, name STRING, PRIMARY KEY(id));
    CREATE NODE TABLE FORUM(id INT64, title STRING, creationDate TIMESTAMP, PRIMARY KEY(id));
    CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE);
    CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE);
    CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO PERSON);
    CREATE REL TABLE LIKES(FROM PERSON TO POST, FROM PERSON TO COMMENT);
    CREATE REL TABLE REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT);
    CREATE REL TABLE HASTAG(FROM POST TO TAG, FROM COMMENT TO TAG);
    CREATE REL TABLE HASTYPE(FROM TAG TO TAGCLASS);
    CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST);
    CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON);
    CREATE REL TABLE HASMODERATOR(FROM FORUM TO PERSON);
    CREATE (:PLACE {id:100,name:'India',type:'Country'}),(:PLACE {id:101,name:'China',type:'Country'}),(:PLACE {id:1,name:'CityI',type:'City'}),(:PLACE {id:2,name:'CityC',type:'City'});
    CREATE (:TAG {id:1,name:'tag'}),(:TAGCLASS {id:1,name:'class'});
    MATCH (t:TAG),(tc:TAGCLASS) CREATE (t)-[:HASTYPE]->(tc);
    MATCH (a:PLACE {id:1}),(b:PLACE {id:100}) CREATE (a)-[:ISPARTOF]->(b);
    MATCH (a:PLACE {id:2}),(b:PLACE {id:101}) CREATE (a)-[:ISPARTOF]->(b);
    ''')
    for p in range(1,7):
     run(f"CREATE (:PERSON {{id:{p},firstName:'P{p}',lastName:'L',creationDate:TIMESTAMP('2012-01-01 00:00:00')}})")
     run(f"MATCH (p:PERSON {{id:{p}}}),(city:PLACE {{id:{2 if p==3 else 1}}}) CREATE (p)-[:ISLOCATEDIN]->(city)")
    for label,mid,owner,date in [('POST',10,1,'2012-01-02'),('COMMENT',11,1,'2012-12-01'),('POST',20,2,'2012-01-03'),('COMMENT',21,2,'2012-12-17'),('POST',30,3,'2012-12-18'),('POST',40,4,'2012-01-02')]:
     run(f"CREATE (:{label} {{id:{mid},creationDate:TIMESTAMP('{date} 00:00:00')}})")
     run(f"MATCH (m:{label} {{id:{mid}}}),(p:PERSON {{id:{owner}}}) CREATE (m)-[:HASCREATOR]->(p)")
     run(f"MATCH (m:{label} {{id:{mid}}}),(t:TAG) CREATE (m)-[:HASTAG]->(t)")
    for p,label,m in [(2,'POST',10),(2,'COMMENT',11),(3,'POST',10),(1,'POST',20),(3,'POST',20),(4,'POST',30)]:
     run(f"MATCH (p:PERSON {{id:{p}}}),(m:{label} {{id:{m}}}) CREATE (p)-[:LIKES]->(m)")
    setup('''MATCH (a:COMMENT {id:11}),(b:POST {id:10}) CREATE (a)-[:REPLYOF]->(b);
    MATCH (a:COMMENT {id:21}),(b:POST {id:10}) CREATE (a)-[:REPLYOF]->(b);
    CREATE (:FORUM {id:1,title:'F',creationDate:TIMESTAMP('2012-01-01 00:00:00')});
    MATCH (f:FORUM),(p:POST) CREATE (f)-[:CONTAINEROF]->(p);
    MATCH (f:FORUM),(p:PERSON {id:1}) CREATE (f)-[:HASMODERATOR]->(p);
    MATCH (f:FORUM),(p:PERSON) WHERE p.id <> 2 CREATE (f)-[:HASMEMBER]->(p);
    ''')
    try:
        yield run, setup
    finally:
        c.close()
        db.close()


@pytest.mark.parametrize("name,baseline_file,opt_file", [
    ("bi3", "query.cypher", "query.cypher"),
    ("bi4", "baseline.cypher", "pathfold.cypher"),
    ("bi6", "baseline.cypher", "pathfold.cypher"),
])
def test_graph_queries_rewrite_without_changing_results(graph, monkeypatch, capfd, name, baseline_file, opt_file):
    run, setup = graph
    baseline = fill(read("baseline", name, baseline_file), name)
    optimized = fill(read("optimized", name, opt_file), name)
    expected = run(baseline)
    assert run(optimized) == expected
    if name in ("bi3", "bi4"):
        setup(read("index", "bi3", "index.cypher"))
    if name == "bi6":
        setup(read("index", "bi5", "index.cypher"))
        monkeypatch.setenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", "PERSON.likeCount")
        setup(read("index", "bi6", "index.cypher"))
    capfd.readouterr()
    monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
    assert run(optimized + "\n// automatic") == expected
    log = capfd.readouterr().err
    assert "Successfully applied index rewrite" in log
    assert {"bi3":"ROOT_POST", "bi4":"ROOT_POST", "bi6":"likeCount"}[name] in log
    if name == "bi6":
        assert expected == [[2, 4], [1, 3], [3, 0], [4, 0]]


def test_bi13_parameter_replacement_and_country_stays_online(graph, monkeypatch, capfd):
    from run_workload import fill_bi_template
    run, setup = graph
    setup(read("index", "bi3", "index.cypher"))
    setup(read("index", "bi13", "index.cypher"))
    initial = run("CALL show_indexes() RETURN *")
    for iteration, date in enumerate(["2012-12-17", "2012-12-18", "2012-01-02", "2012-12-17"]):
        params = dict(PARAMS, endDate=date)
        monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
        baseline = fill(read("baseline", "bi13", "query.cypher"), "bi13", params)
        expected = run(baseline + "\n// ground truth " + date)
        for table, index, *_ in run("CALL show_indexes() RETURN *"):
            if index.startswith("fill_PERSON_bi13MessageCount_"):
                run(f"CALL drop_index('{table}', '{index}') RETURN *")
        setup(fill_bi_template("bi13/parameter.cypher", read("index", "bi13", "parameter.cypher"), params))
        counts = run("MATCH (p:PERSON) RETURN p.id,p.bi13MessageCount ORDER BY p.id")
        assert counts[-2:] == [[5, 0], [6, 0]]
        if date == "2012-12-17":
            assert counts == [[1, 2], [2, 1], [3, 0], [4, 1], [5, 0], [6, 0]]
        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        monkeypatch.setenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", " PERSON.bi13MessageCount ")
        capfd.readouterr()
        optimized = fill(read("optimized", "bi13", "query.cypher"), "bi13", params)
        assert run(optimized + "\n// automatic " + str(iteration)) == expected
        log = capfd.readouterr().err
        assert "Successfully applied index rewrite with index: fill_PERSON_bi13MessageCount_" in log, (iteration, date, run("CALL show_indexes() RETURN *"), log)
        assert "Successfully applied index rewrite with index: fill_PERSON_countryName_" not in log
        catalog = run("CALL show_indexes() RETURN *")
        assert len(catalog) == len(initial) + 1
        assert all(row in catalog for row in initial)


@pytest.mark.parametrize("mode", ["cost", "connected", "split"])
@pytest.mark.parametrize("tag_class", ["class", "missing"])
def test_bi3_anchor_candidates_preserve_distinct_and_parameters(graph, monkeypatch, capfd, mode, tag_class):
    run, setup = graph
    # Two tags of the same class introduce duplicate paths to each message.
    setup("""CREATE (:TAG {id:2,name:'second'});
    MATCH (t:TAG {id:2}),(tc:TAGCLASS) CREATE (t)-[:HASTYPE]->(tc);
    MATCH (m:POST),(t:TAG {id:2}) CREATE (m)-[:HASTAG]->(t);
    MATCH (m:COMMENT),(t:TAG {id:2}) CREATE (m)-[:HASTAG]->(t);
    """)
    query = read("baseline", "bi3", "query.cypher")
    query = query.replace("'{}'", "$country", 1).replace("'{}'", "$tagClass", 1)
    parameters = {"country": "India", "tagClass": tag_class}
    expected = run(query, parameters)
    setup(read("index", "bi3", "index.cypher"))
    monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
    monkeypatch.setenv("NEUG_VARIADIC_ANCHOR_PLAN", mode)
    capfd.readouterr()
    assert run(query + "\n// candidate " + mode, parameters) == expected
    log = capfd.readouterr().err
    assert "Successfully applied index rewrite" in log and "ROOT_POST" in log
    assert expected == ([] if tag_class == "missing" else [[1, "F", expected[0][2], 1, 6]])


def test_bi3_anchor_split_rejects_duplicate_sensitive_aggregate(graph, monkeypatch):
    run, setup = graph
    setup("""CREATE (:TAG {id:2,name:'second'});
    MATCH (t:TAG {id:2}),(tc:TAGCLASS) CREATE (t)-[:HASTYPE]->(tc);
    MATCH (m:POST),(t:TAG {id:2}) CREATE (m)-[:HASTAG]->(t);
    MATCH (m:COMMENT),(t:TAG {id:2}) CREATE (m)-[:HASTAG]->(t);
    """)
    query = fill(read("baseline", "bi3", "query.cypher"), "bi3")
    query = query.replace(" AS messageCount", " AS messageCount, count(*) AS paths")
    expected = run(query)
    assert expected[0][-2:] == [6, 12]
    setup(read("index", "bi3", "index.cypher"))
    monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
    monkeypatch.setenv("NEUG_VARIADIC_ANCHOR_PLAN", "split")
    assert run(query + "\n// keep multiplicity") == expected
