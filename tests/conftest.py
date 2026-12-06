"""pytest 共享 fixture：glassdraw-11 隔离环境。"""
from __future__ import annotations

import pytest

from gd_f11_support import F11Env


@pytest.fixture()
def f11(tmp_path, monkeypatch) -> F11Env:
    """每个用例一个临时 SQLite + 全新 TestClient + op01 登录态。"""
    db_path = tmp_path / "gd_f11.db"

    # get_connection() 在 backend.db.connection 模块全局里读取 DB_PATH，
    # 直接 patch 该模块全局即可让所有服务层连接落到临时库。
    from backend.db import connection as dbconn
    import backend.config as config

    monkeypatch.setattr(dbconn, "DB_PATH", str(db_path))
    monkeypatch.setattr(config, "DB_PATH", str(db_path))

    from backend.db.connection import init_database
    from backend.main import app
    from fastapi.testclient import TestClient

    init_database(force_seed=True)
    client = TestClient(app)
    r = client.post("/api/v1/auth/login", json={"username": "op01", "password": "op01"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    return F11Env(db_path, client, token, headers)
