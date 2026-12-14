import pytest

from src import db, projects


def test_a_transaction_rolls_back_every_statement():
    with pytest.raises(RuntimeError), db.transaction() as conn:
        conn.execute("INSERT INTO projects (id, name) VALUES ('p1', 'a')")
        raise RuntimeError

    assert projects.get_project("p1") is None


def test_only_idle_connections_are_tested_before_use(monkeypatch):
    checked = []
    monkeypatch.setattr(db.ConnectionPool, "check_connection", checked.append)
    with db.connect() as conn:
        pass

    db._mark_returned(conn)
    db._check_if_idle(conn)
    assert checked == []

    db._returned[conn] -= db.TRUST_SECONDS + 1
    db._check_if_idle(conn)
    assert checked == [conn]
