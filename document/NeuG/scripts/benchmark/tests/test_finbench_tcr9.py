"""Check independent TCR9 aggregates, empty groups, and automatic rewrites."""

from pathlib import Path

import pytest

pytest.importorskip("neug", reason="needs the NeuG Python binding (PathFold/tools/python_bind)")
from neug.database import Database  # noqa: E402

ROOT = Path(__file__).resolve().parents[4]


def statements(connection, text):
    from run_workload import split_cypher_statements

    for statement in split_cypher_statements(text):
        list(connection.execute(statement))


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE", raising=False)
    monkeypatch.delenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS", raising=False)
    db = Database(str(tmp_path / "graph"), mode="w", max_thread_num=1)
    c = db.connect()
    statements(c, """
        CREATE NODE TABLE Account(id INT64, PRIMARY KEY(id));
        CREATE NODE TABLE Loan(id INT64, PRIMARY KEY(id));
        CREATE REL TABLE LoanDepositAccount(FROM Loan TO Account, amount DOUBLE, timestamp TIMESTAMP);
        CREATE REL TABLE AccountRepayLoan(FROM Account TO Loan, amount DOUBLE, timestamp TIMESTAMP);
        CREATE REL TABLE AccountTransferAccount(FROM Account TO Account, amount DOUBLE, timestamp TIMESTAMP);
    """)
    for i in range(1, 9):
        list(c.execute(f"CREATE (:Account {{id:{i}}})"))
    for i in (1, 2):
        list(c.execute(f"CREATE (:Loan {{id:{i}}})"))
    edges = [
        ("Loan", 1, "LoanDepositAccount", "Account", 1, 100, "2022-01-01"),
        ("Loan", 2, "LoanDepositAccount", "Account", 1, 300, "2022-01-01"),
        ("Account", 1, "AccountRepayLoan", "Loan", 1, 50, "2022-01-01"),
        ("Account", 1, "AccountRepayLoan", "Loan", 2, 100, "2022-01-01"),
        ("Account", 2, "AccountTransferAccount", "Account", 1, 20, "2022-01-01"),
        ("Account", 3, "AccountTransferAccount", "Account", 1, 40, "2022-01-01"),
        ("Account", 1, "AccountTransferAccount", "Account", 4, 10, "2022-01-01"),
        ("Account", 1, "AccountTransferAccount", "Account", 5, 20, "2022-01-01"),
        ("Account", 1, "AccountTransferAccount", "Account", 6, 30, "2022-01-01"),
        ("Account", 2, "AccountTransferAccount", "Account", 1, 999, "2021-07-23 06:10:16.747"),
        ("Account", 1, "AccountTransferAccount", "Account", 6, 999, "2022-11-29 02:52:22.640"),
        ("Account", 1, "AccountTransferAccount", "Account", 6, 0, "2022-01-01"),
        ("Loan", 1, "LoanDepositAccount", "Account", 7, 500, "2022-01-01"),
        ("Account", 7, "AccountRepayLoan", "Loan", 1, 250, "2022-01-01"),
    ]
    for a, ai, rel, b, bi, amount, stamp in edges:
        list(c.execute(
            f"MATCH (a:{a} {{id:{ai}}}), (b:{b} {{id:{bi}}}) "
            f"CREATE (a)-[:{rel} {{amount:{amount}.0,timestamp:TIMESTAMP('{stamp}')}}]->(b)"
        ))
    yield db, c
    c.close()
    db.close()


def test_tcr9_independent_fields_and_rewrite(graph, monkeypatch, capfd):
    db, c = graph
    setup = (ROOT / "NeuG/queries/index/finbench/tcr9/index.cypher").read_text()
    baseline = (ROOT / "NeuG/queries/baseline/finbench/tcr-9.cypher").read_text()
    optimized = (ROOT / "NeuG/queries/optimized/finbench/tcr-9.cypher").read_text()
    for key, value in {
        "$threshold": "0.0", "$lowerbound": "0.0", "$upperbound": "1000000000.0",
        "$start_time": "TIMESTAMP('2021-07-23 06:10:16.747')",
        "$end_time": "TIMESTAMP('2022-11-29 02:52:22.640')",
    }.items():
        baseline = baseline.replace(key, value)
    expected = {i: list(c.execute(baseline.replace("$id", str(i)))) for i in (1, 2, 4, 7, 8, 99)}
    assert expected[1] == [[2.667, 10.0, 1.5]]
    assert all(expected[i] == [[None, None, None]] for i in (2, 4, 7, 8, 99))
    # A nonexistent primary key still has the existing NeuG optimized-query
    # behavior (zero rows); the formal SF10 manifest only contains existing keys.
    expected[99] = []
    statements(c, setup)
    fields = "tcr9DepositAmount,tcr9RepayAmount,tcr9LoanPairCount,tcr9TransferInAmount,tcr9TransferInCount,tcr9TransferOutAmount,tcr9TransferOutCount".split(",")
    projection = ",".join("a." + field for field in fields)
    assert list(c.execute(f"MATCH (a:Account {{id:1}}) RETURN {projection}")) == [[400.0, 150.0, 2, 60.0, 2, 60.0, 3]]
    assert list(c.execute(f"MATCH (a:Account {{id:7}}) RETURN {projection}")) == [[500.0, 250.0, 1, 0.0, 0, 0.0, 0]]
    for i, rows in expected.items():
        text = optimized.replace("$id", str(i))
        monkeypatch.setenv("NEUG_DISABLE_INDEX_REWRITE", "1")
        assert list(c.execute("// disabled\n" + text)) == rows, i
        monkeypatch.delenv("NEUG_DISABLE_INDEX_REWRITE")
        capfd.readouterr()
        assert list(c.execute("// enabled\n" + text)) == rows
        log = capfd.readouterr().err
        if i == 1:
            assert log.count("Successfully applied") >= 3, log
    list(c.execute("CHECKPOINT"))
    path = db._db_path
    c.close()
    db.close()
    reopened = Database(path, mode="r", max_thread_num=1, checkpoint_on_close=False)
    rc = reopened.connect()
    try:
        assert list(rc.execute(optimized.replace("$id", "1"))) == expected[1]
    finally:
        rc.close()
        reopened.close()
