"""编年审计服务（glassdraw-11 预填留痕）。

所有章前应力相关动作都在这里落一条 audit_chronicle：
  - stress_prefill_rejected    章未盖时的应力预填被事务拒绝（含尝试值与填写人）
  - stress_prefill_quarantined 旧路径残留的章前预填被清出正式应力栏（数值留痕）
  - quick_test_recorded        测厚联检登记应力快测时间
  - stress_stamped             盖合格章与正式应力同笔原子写入

写入函数可接收外部事务连接，保证「业务决策 + 留痕」在同一事务里。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from backend.db.connection import UTC_FMT, fetch_all, get_connection

CUT_ID = "glassdraw-11"

EVENT_PREFILL_REJECTED = "stress_prefill_rejected"
EVENT_PREFILL_QUARANTINED = "stress_prefill_quarantined"
EVENT_QUICK_TEST_RECORDED = "quick_test_recorded"
EVENT_STRESS_STAMPED = "stress_stamped"


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime(UTC_FMT)


def user_label(conn: sqlite3.Connection, user_id: int | None, fallback: str | None = None) -> str | None:
    if not user_id:
        return fallback
    row = conn.execute(
        "SELECT display_name, username FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if not row:
        return fallback
    return row["display_name"] or row["username"] or fallback


def record_event(
    event_type: str,
    *,
    lot_id: int | None = None,
    lot_code: str | None = None,
    stress_mpa: float | None = None,
    filler_id: int | None = None,
    filler_name: str | None = None,
    detail: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
    commit: bool = False,
) -> dict[str, Any]:
    """写一条编年。传入 conn 时复用调用方事务（默认不自行 commit）。"""
    payload = dict(detail or {})
    payload.setdefault("cut", CUT_ID)
    row = {
        "cut_id": CUT_ID,
        "event_type": event_type,
        "lot_id": lot_id,
        "lot_code": lot_code,
        "stress_mpa": stress_mpa,
        "filler_id": filler_id,
        "filler_name": filler_name,
        "detail": json.dumps(payload, ensure_ascii=False),
        "created_at": _now(),
    }
    own_conn = conn is None
    active = conn or get_connection()
    try:
        if filler_name is None and filler_id is not None:
            row["filler_name"] = user_label(active, filler_id)
        cur = active.execute(
            "INSERT INTO audit_chronicle (cut_id, event_type, lot_id, lot_code, stress_mpa,"
            " filler_id, filler_name, detail, created_at)"
            " VALUES (:cut_id, :event_type, :lot_id, :lot_code, :stress_mpa,"
            " :filler_id, :filler_name, :detail, :created_at)",
            row,
        )
        row["id"] = int(cur.lastrowid)
        if own_conn and commit:
            active.commit()
        return row
    finally:
        if own_conn:
            active.close()


def list_events(
    lot_id: int | None = None,
    event_type: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        sql = "SELECT * FROM audit_chronicle WHERE 1=1"
        params: list[Any] = []
        if lot_id is not None:
            sql += " AND lot_id = ?"
            params.append(lot_id)
        if event_type:
            sql += " AND event_type = ?"
            params.append(event_type)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        return fetch_all(conn, sql, tuple(params))
    finally:
        conn.close()
