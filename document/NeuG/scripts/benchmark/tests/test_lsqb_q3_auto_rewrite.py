"""Q3 Person.countryId index must reproduce the baseline count."""
from pathlib import Path

import pytest

Database = pytest.importorskip("neug.database").Database
ROOT = Path(__file__).resolve().parents[4]


def test_q3_country_id_attribute_matches_baseline(tmp_path, monkeypatch):
    from run_workload import split_cypher_statements

    monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "q3"), mode="w", max_thread_num=1)
    conn = db.connect()

    def run(sql):
        return list(conn.execute(sql))

    try:
        schema = """
        CREATE NODE TABLE Person(PersonId INT64, PRIMARY KEY(PersonId));
        CREATE NODE TABLE City(CityId INT64, PRIMARY KEY(CityId));
        CREATE NODE TABLE Country(CountryId INT64, PRIMARY KEY(CountryId));
        CREATE REL TABLE Person_knows_Person(FROM Person TO Person);
        CREATE REL TABLE Person_isLocatedIn_City(FROM Person TO City);
        CREATE REL TABLE City_isPartOf_Country(FROM City TO Country);
        CREATE (:Person {PersonId:1}), (:Person {PersonId:2}),
               (:Person {PersonId:3}), (:City {CityId:10}),
               (:Country {CountryId:100});
        MATCH (city:City), (country:Country)
        CREATE (city)-[:City_isPartOf_Country]->(country);
        """
        for statement in split_cypher_statements(schema):
            run(statement)
        for source, target in [(1, 2), (2, 3), (3, 1)]:
            run(f"MATCH (a:Person {{PersonId:{source}}}), "
                f"(b:Person {{PersonId:{target}}}) "
                "CREATE (a)-[:Person_knows_Person]->(b)")
        for person in (1, 2, 3):
            run(f"MATCH (p:Person {{PersonId:{person}}}), (city:City) "
                "CREATE (p)-[:Person_isLocatedIn_City]->(city)")

        baseline = run((ROOT / "NeuG/queries/baseline/lsqb/q3.cypher").read_text())
        assert baseline and baseline != [[0]]

        setup = (ROOT / "NeuG/queries/index/lsqb/q3/index.cypher").read_text()
        for statement in split_cypher_statements(setup):
            run(statement)
        assert run(
            "MATCH (p:Person) RETURN p.countryId ORDER BY p.PersonId"
        ) == [[100], [100], [100]]

        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        optimized = run(
            (ROOT / "NeuG/queries/optimized/lsqb/q3.cypher").read_text() + "\n")
        assert optimized == baseline
    finally:
        conn.close()
        db.close()
