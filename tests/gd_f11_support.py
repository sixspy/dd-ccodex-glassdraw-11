"""glassdraw-11（编号 glassdraw-11）测试共享夹具与助手。

主链路口径（只取一条，不与影子草稿混用）：
「合格章未盖前应力栏禁预填」——写法甲：章未落时在同一数据库事务内拒掉
应力预填，正式应力栏（stress_stamps / 页面应力栏）零改；正式应力只在
盖合格章的同一事务里原子写入。

每个用例使用 tmp_path 下的独立 SQLite，monkeypatch 掉
backend.db.connection.DB_PATH，绝不触碰 data/glassdraw.db。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 后端模块导入前给定一个确定的默认库；用例 fixture 还会逐例 monkeypatch。
os.environ.setdefault("GLASSDRAW_DB", str(ROOT / "data" / "test_glassdraw.db"))

from fastapi.testclient import TestClient  # noqa: E402

from backend.db import connection as dbconn  # noqa: E402
from backend.db.connection import init_database  # noqa: E402
from backend.main import app  # noqa: E402

CUT_ID = "glassdraw-11"
P11_CODE = "P-11"
F11_MPA = 12.0


class F11Env:
    """隔离库 + 已登录 TestClient + P-11 章前预填夹具助手。"""

    def __init__(self, db_path: Path, client: TestClient, token: str, headers: dict[str, str]):
        self.db_path = db_path
        self.client = client
        self.token = token
        self.headers = headers

    # ---- 身份 ----
    def login(self, username: str = "op01", password: str = "op01") -> tuple[dict[str, str], str]:
        r = self.client.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        )
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        return {"Authorization": f"Bearer {token}"}, token

    # ---- 裸库访问（断言落库事实，绕过任何服务投影）----
    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def table_columns(self, table: str) -> set[str]:
        conn = self.db()
        try:
            return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        finally:
            conn.close()

    # ---- 夹具：复现「批次 P-11 章未盖，应力栏已是十二兆帕」----
    def create_p11(
        self,
        *,
        contaminated: bool = False,
        code: str = P11_CODE,
        mpa: float = F11_MPA,
        in_tube_count: int = 12,
    ) -> int:
        """建一个未盖章批次。contaminated=True 时直接把 12MPa 塞进正式应力栏，
        复现事故现场（旧路径预填 / 从上一批抄来的数字）。"""
        conn = self.db()
        try:
            cur = conn.execute(
                "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
                " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
                " VALUES (?, 1, 1, ?, NULL, ?, 0, 0, 'hold', 'in_kiln', '2026-12-06T08:00:00Z')",
                (code, in_tube_count, 1 if contaminated else 0),
            )
            lot_id = int(cur.lastrowid)
            if contaminated:
                conn.execute(
                    "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
                    " VALUES (?, ?, 1, '2026-12-06T08:05:00Z', NULL)",
                    (lot_id, mpa),
                )
            conn.commit()
            return lot_id
        finally:
            conn.close()

    def return_all_samples(self) -> None:
        """把测厚样全部标记已回（解除切口 2 的前置，聚焦 f11）。"""
        conn = self.db()
        try:
            conn.execute("UPDATE wall_gauges SET sample_returned = 1")
            conn.commit()
        finally:
            conn.close()

    def set_quick_test(
        self, lot_id: int, at: str = "2026-12-06T07:50:00Z", inspector_id: int = 2
    ) -> bool:
        """直接写快测时间（争用脚本/用例的前置）。旧 schema 无列时返回 False。"""
        cols = self.table_columns("ship_lots")
        if "quick_test_at" not in cols:
            return False
        conn = self.db()
        try:
            if "quick_test_inspector_id" in cols:
                conn.execute(
                    "UPDATE ship_lots SET quick_test_at = ?, quick_test_inspector_id = ? WHERE id = ?",
                    (at, inspector_id, lot_id),
                )
            else:
                conn.execute("UPDATE ship_lots SET quick_test_at = ? WHERE id = ?", (at, lot_id))
            conn.commit()
            return True
        finally:
            conn.close()

    def lot_row(self, lot_id: int) -> dict[str, Any]:
        conn = self.db()
        try:
            return dict(conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone())
        finally:
            conn.close()

    def stress_rows(self, lot_id: int) -> list[dict[str, Any]]:
        conn = self.db()
        try:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM stress_stamps WHERE lot_id = ? ORDER BY id", (lot_id,)
                ).fetchall()
            ]
        finally:
            conn.close()

    def chronicle(self, lot_id: int | None = None) -> list[dict[str, Any]] | None:
        """编年审计留痕；表不存在（见红阶段的旧代码）返回 None。"""
        conn = self.db()
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if "audit_chronicle" not in tables:
                return None
            if lot_id is None:
                rows = conn.execute("SELECT * FROM audit_chronicle ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_chronicle WHERE lot_id = ? ORDER BY id", (lot_id,)
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
