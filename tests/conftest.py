import pytest

from shipflow import db, seed


@pytest.fixture
def erp_path(tmp_path):
    path = tmp_path / "erp.db"
    db.create(path)
    conn = db.connect(path)
    seed.load_erp(conn)
    conn.close()
    return path


@pytest.fixture
def erp(erp_path):
    conn = db.connect(erp_path)
    yield conn
    conn.close()


@pytest.fixture
def agent_conn(erp_path):
    conn = db.connect_agent(erp_path)
    yield conn
    conn.close()
