from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.audit import EVENT_QUICK_TEST_RECORDED, record_event
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_gauges(kiln_slot: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        if kiln_slot:
            return fetch_all(
                conn,
                "SELECT * FROM wall_gauges WHERE kiln_slot_code = ? ORDER BY id DESC",
                (kiln_slot,),
            )
        return fetch_all(conn, "SELECT * FROM wall_gauges ORDER BY id DESC LIMIT 200")
    finally:
        conn.close()


def record_gauge_reading(
    sample_tube_no: str,
    kiln_slot_code: str,
    measured_mm: float | None,
    gauge_ok: bool,
    inspector_id: int,
) -> dict[str, Any]:
    ctx = {
        "gauge_reading_ok": 1 if gauge_ok else 0,
        "kiln_mismatch": 0,
    }
    if not gauge_ok and measured_mm is not None:
        return {"ok": False, "reason": "测厚仪空读禁用估算壁厚顶替"}
    cuts = run_cut_checks("gauge_read", ctx)
    if any(c.get("block") for c in cuts):
        return {"ok": False, "cuts": cuts}
    conn = get_connection()
    try:
        slot = fetch_one(conn, "SELECT slot_code FROM kiln_slots WHERE slot_code = ?", (kiln_slot_code,))
        if not slot:
            ctx["kiln_mismatch"] = 1
            cuts2 = run_cut_checks("gauge_read", ctx)
            if any(c.get("block") for c in cuts2):
                return {"ok": False, "reason": "样管号跨窑错挂致错源检定"}
    finally:
        conn.close()
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO wall_gauges (sample_tube_no, kiln_slot_code, measured_mm, gauge_reading_ok,"
            " sample_returned, inspected_at, inspector_id, remark) VALUES (?,?,?,?,?,?,?,?)",
            (
                sample_tube_no,
                kiln_slot_code,
                measured_mm,
                1 if gauge_ok else 0,
                0,
                _utc_now(),
                inspector_id,
                "",
            ),
        )
        conn.commit()
        row = fetch_one(conn, "SELECT * FROM wall_gauges WHERE id = last_insert_rowid()")
        return {"ok": True, "gauge": row}
    finally:
        conn.close()


def mark_sample_returned(gauge_id: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        conn.execute("UPDATE wall_gauges SET sample_returned = 1 WHERE id = ?", (gauge_id,))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def record_stress_quick_test(lot_id: int, inspector_id: int) -> dict[str, Any]:
    """测厚联检：登记应力快测时间（快测确实发生的证据）。

    只记时间与登记人，不写应力数值 —— glassdraw-11 口径下正式应力数值
    只在盖合格章的事务里落正式栏，避免栏里有数又在别处存一份。
    快测时间一旦登记不被重复操作覆盖（保留真实首测时间）。
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        lot = fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}

        existing = lot.get("quick_test_at")
        if existing:
            conn.rollback()
            return {
                "ok": True,
                "quick_test_at": existing,
                "inspector_id": lot.get("quick_test_inspector_id"),
                "renewed": False,
            }

        at = _utc_now()
        conn.execute(
            "UPDATE ship_lots SET quick_test_at = ?, quick_test_inspector_id = ? WHERE id = ?",
            (at, inspector_id, lot_id),
        )
        record_event(
            EVENT_QUICK_TEST_RECORDED,
            lot_id=lot_id,
            lot_code=lot["lot_code"],
            filler_id=inspector_id,
            detail={"via": "gauges.joint_inspection", "quick_test_at": at},
            conn=conn,
        )
        conn.commit()
        return {"ok": True, "quick_test_at": at, "inspector_id": inspector_id, "renewed": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_stress_quick_tests() -> list[dict[str, Any]]:
    """测厚联检页「快测时间」数据源：每批的快测时间/登记人/章态/正式应力投影。"""
    conn = get_connection()
    try:
        return fetch_all(
            conn,
            """
            SELECT l.id AS lot_id, l.lot_code, l.quick_test_at,
                   l.quick_test_inspector_id, u.display_name AS inspector_name,
                   l.stamp_applied, l.stress_checked,
                   ss.stress_mpa AS official_stress_mpa
            FROM ship_lots l
            LEFT JOIN users u ON u.id = l.quick_test_inspector_id
            LEFT JOIN stress_stamps ss ON ss.lot_id = l.id AND l.stamp_applied = 1
            ORDER BY l.id DESC LIMIT 200
            """,
        )
    finally:
        conn.close()


def joint_inspection_summary() -> dict[str, Any]:
    conn = get_connection()
    try:
        pending = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0")
        bad = fetch_one(conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE gauge_reading_ok = 0")
        avg = fetch_one(
            conn,
            "SELECT AVG(measured_mm) AS a FROM wall_gauges WHERE measured_mm IS NOT NULL",
        )
        return {
            "pending_samples": pending["c"] if pending else 0,
            "bad_reads": bad["c"] if bad else 0,
            "avg_wall_mm": round(avg["a"], 3) if avg and avg["a"] else None,
        }
    finally:
        conn.close()


def gauge_table_enriched() -> list[dict[str, Any]]:
    rows = list_gauges()
    for row in rows:
        row["status_label"] = _status_label(row)
    return rows


def _status_label(row: dict[str, Any]) -> str:
    if not row.get("gauge_reading_ok"):
        return "空读待复测"
    if not row.get("sample_returned"):
        return "样未回"
    if row.get("measured_mm") is None:
        return "缺壁厚"
    mm = float(row["measured_mm"])
    if mm < 0.8 or mm > 2.2:
        return "超差"
    return "联检合格"
