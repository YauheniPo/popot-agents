"""Coverage for PostgreSQL session store schema and run-detail paths."""
from contextlib import contextmanager

from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore


class Cursor:
    def __init__(self, row=None, rows=None):
        self.row = row
        self.rows = rows or []

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, details=None):
        self.details = details if details is not None else {}
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if 'SELECT details' in sql and 'FOR UPDATE' in sql:
            return Cursor(row=(self.details,))
        if 'SELECT details' in sql:
            return Cursor(row=(self.details,))
        return Cursor()


def install_connection(monkeypatch, connection):
    @contextmanager
    def connect():
        yield connection

    monkeypatch.setattr(PostgresSessionStore, '_connect', staticmethod(connect))


def test_postgres_store_initialization_executes_all_schema_statements(monkeypatch):
    connection = Connection()
    install_connection(monkeypatch, connection)
    PostgresSessionStore()
    assert len(connection.statements) == 4


def test_postgres_store_workflow_children_and_run_details(monkeypatch):
    connection = Connection()
    install_connection(monkeypatch, connection)
    store = PostgresSessionStore()
    assert store.workflow_children('root', 'run') == []

    connection.details = {'value': 1}
    assert store.run_details('session', 'run') == {'value': 1}

    def update(details):
        details['updated'] = True

    result = store.run_details('session', 'run', update=update)
    assert result == {'value': 1, 'updated': True}
