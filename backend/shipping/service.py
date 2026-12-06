from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from backend.audit import (
    EVENT_PREFILL_QUARANTINED,
    EVENT_PREFILL_REJECTED,
    EVENT_STRESS_STAMPED,
    record_event,
    user_label,
)
from backend.db.connection import UTC_FMT, fetch_all, fetch_one, get_connection
from backend.stubs.registry import run_cut_checks, run_named_cuts

# glassdraw-11 主链路口径（只取写法甲，不与影子草稿混用）：
# 合格章未盖前，正式应力栏零写入；应力数值只在盖合格章的同一事务里原子落库。
PREFILL_BLOCKED_REASON = "合格章未盖前应力栏禁预填"
STAMPED_LOCKED_REASON = "批次已盖合格章，正式应力栏已定稿；合格章未盖前应力栏禁预填"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def list_lots(status: str | None = None) -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        # stress_mpa 只投影「已盖章批次」的正式应力行；章未盖时一律 NULL，
        # 即使 stress_stamps 里残留了旧路径预填的数字也不会下发给页面。
        sql = """
        SELECT l.*, s.slot_code, r.run_code, ss.stress_mpa AS stress_mpa
        FROM ship_lots l
        LEFT JOIN kiln_slots s ON s.id = l.slot_id
        LEFT JOIN furnace_runs r ON r.id = l.run_id
        LEFT JOIN stress_stamps ss ON ss.lot_id = l.id AND l.stamp_applied = 1
        """
        if status:
            return fetch_all(conn, sql + " WHERE l.ship_status = ? ORDER BY l.id DESC", (status,))
        return fetch_all(conn, sql + " ORDER BY l.id DESC LIMIT 200")
    finally:
        conn.close()


def list_slots() -> list[dict[str, Any]]:
    conn = get_connection()
    try:
        return fetch_all(conn, "SELECT * FROM kiln_slots ORDER BY slot_code")
    finally:
        conn.close()


def occupy_slot(slot_id: int, delta: int) -> dict[str, Any]:
    conn = get_connection()
    try:
        row = fetch_one(conn, "SELECT * FROM kiln_slots WHERE id = ?", (slot_id,))
        if not row:
            return {"ok": False, "reason": "窑位不存在"}
        new_count = int(row["occupied_count"]) + delta
        if new_count < 0 or new_count > int(row["capacity_tubes"]):
            return {"ok": False, "reason": "占用超出容量"}
        conn.execute("UPDATE kiln_slots SET occupied_count = ? WHERE id = ?", (new_count, slot_id))
        conn.commit()
        return {"ok": True, "occupied_count": new_count}
    finally:
        conn.close()


def create_ship_lot(payload: dict[str, Any]) -> dict[str, Any]:
    conn = get_connection()
    try:
        code = payload.get("lot_code") or _next_lot_code(conn)
        conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                code,
                payload.get("run_id"),
                payload.get("slot_id"),
                int(payload["in_tube_count"]),
                payload.get("out_tube_count"),
                0,
                0,
                int(payload.get("trial_batch", 0)),
                payload.get("retail_tag", "hold"),
                "in_kiln",
                _utc_now(),
            ),
        )
        conn.commit()
        return {"ok": True, "lot": fetch_one(conn, "SELECT * FROM ship_lots WHERE lot_code = ?", (code,))}
    finally:
        conn.close()


def align_out_count(lot_id: int, out_count: int) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    ctx = {"count_mismatch": 1 if int(lot["in_tube_count"]) != out_count else 0}
    cuts = run_cut_checks("ship_lot", {**ctx, "wrong_ship_flag": lot.get("wrong_ship_flag", 0)})
    if any(c.get("block") for c in cuts if c.get("cut") == "入窑支数与出窑支数须同笔对齐"):
        return {"ok": False, "reason": "入窑支数与出窑支数须同笔对齐", "cuts": cuts}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET out_tube_count = ?, updated_at = ? WHERE id = ?",
            (out_count, _utc_now(), lot_id),
        )
        conn.commit()
        return {"ok": True, "lot": _get_lot(lot_id)}
    finally:
        conn.close()


def apply_pass_stamp(
    lot_id: int,
    stress_mpa: float,
    stamper_id: int,
    stamper_name: str | None = None,
) -> dict[str, Any]:
    """盖出窑合格章 —— 正式应力的唯一写入点。

    整段在一个 BEGIN IMMEDIATE 事务里：锁批次 → 门禁（壁厚样回样、应力快测
    时间）→ 写 stress_stamps → 置 stamp_applied=1 → 写编年，一次 commit。
    因此并发预填无论先到还是后到，都不可能让应力先于章落进正式栏。
    """
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    try:
        mpa = float(stress_mpa)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "应力值无效"}
    if not (0 < mpa <= 200):
        return {"ok": False, "reason": "应力值须在 0～200 MPa 之间"}

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # 事务内重读，拿到写锁后的最新章态（争用安全）。
        lot = fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}
        if int(lot["stamp_applied"]) == 1:
            conn.rollback()
            return {"ok": False, "reason": "批次已盖合格章，请勿重复盖章"}

        # 门禁 1：壁厚样未回禁盖出窑合格章（切口 2，保留桩判定）。
        gauge_pending = fetch_one(
            conn, "SELECT COUNT(*) AS c FROM wall_gauges WHERE sample_returned = 0"
        )
        pending_count = int(gauge_pending["c"]) if gauge_pending else 0
        sample_cuts = run_named_cuts(
            ["壁厚样未回禁盖出窑合格章"],
            {"sample_returned": 0 if pending_count else 1},
        )
        if any(c.get("block") for c in sample_cuts):
            conn.rollback()
            return {
                "ok": False,
                "reason": "壁厚样未回禁盖出窑合格章",
                "cuts": sample_cuts,
            }

        # 门禁 2：出窑缺应力快测联检（切口 9 的真实证据 = 测厚联检登记的快测时间）。
        quick_test_at = lot.get("quick_test_at")
        stress_cuts = run_named_cuts(
            ["出窑缺应力快测联检"],
            {"stress_checked": 1 if quick_test_at else 0},
        )
        if not quick_test_at or any(c.get("block") for c in stress_cuts):
            conn.rollback()
            return {
                "ok": False,
                "reason": "测厚联检快测时间为空：应力快测未完成，禁止盖出窑合格章",
                "cuts": stress_cuts,
            }

        label = stamper_name or user_label(conn, stamper_id)
        now = _utc_now()

        # 正式应力栏：每批一条（ux_stress_stamps_lot），与章同笔写入。
        conn.execute(
            "INSERT INTO stress_stamps (lot_id, stress_mpa, prefill_blocked, stamped_at, stamper_id)"
            " VALUES (?, ?, 0, ?, ?)"
            " ON CONFLICT(lot_id) DO UPDATE SET stress_mpa = excluded.stress_mpa,"
            " prefill_blocked = 0, stamped_at = excluded.stamped_at, stamper_id = excluded.stamper_id",
            (lot_id, mpa, now, stamper_id),
        )
        conn.execute(
            "UPDATE ship_lots SET stamp_applied = 1, stress_checked = 1,"
            " ship_status = 'stamped', updated_at = ? WHERE id = ?",
            (now, lot_id),
        )
        record_event(
            EVENT_STRESS_STAMPED,
            lot_id=lot_id,
            lot_code=lot["lot_code"],
            stress_mpa=mpa,
            filler_id=stamper_id,
            filler_name=label,
            detail={
                "stamper_id": stamper_id,
                "quick_test_at": quick_test_at,
                "atomic": "stress_mpa + stamp_applied committed in one transaction",
            },
            conn=conn,
        )
        conn.commit()
        return {"ok": True, "lot_id": lot_id, "stress_mpa": mpa, "stamped_at": now}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def record_stress_check(
    lot_id: int,
    stress_mpa: float,
    filler_id: int | None = None,
    filler_name: str | None = None,
) -> dict[str, Any]:
    """应力登记入口（章前即「预填」）。

    甲写法：章未落时在同一个 BEGIN IMMEDIATE 事务里判定并拒绝，
    绝不 INSERT/UPDATE 正式应力栏、绝不把 stress_checked 置 1；
    拒绝动作与留痕同事务提交。若发现旧路径残留的章前预填（事故夹具），
    把数值转入编年审计后清出正式栏，防止下一班把它当成已测。
    """
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    try:
        mpa = float(stress_mpa)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "应力值无效"}
    if not (0 < mpa <= 200):
        return {"ok": False, "reason": "应力值须在 0～200 MPa 之间"}

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        lot = fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
        if not lot:
            conn.rollback()
            return {"ok": False, "reason": "批次不存在"}

        label = filler_name or user_label(conn, filler_id)
        already_stamped = int(lot["stamp_applied"]) == 1

        # 无论章态如何，这个入口都不是正式应力写入点；留痕记录本次尝试与填写人。
        record_event(
            EVENT_PREFILL_REJECTED,
            lot_id=lot_id,
            lot_code=lot["lot_code"],
            stress_mpa=mpa,
            filler_id=filler_id,
            filler_name=label,
            detail={
                "reason": PREFILL_BLOCKED_REASON,
                "attempted_mpa": mpa,
                "stage": "after_stamp" if already_stamped else "pre_stamp",
                "via": "shipping.stress",
            },
            conn=conn,
        )

        quarantined = 0
        if not already_stamped:
            # 清理事故残留：章未盖却已在正式应力栏的旧预填（可能是上一批抄来的 12）。
            stale_rows = fetch_all(conn, "SELECT * FROM stress_stamps WHERE lot_id = ?", (lot_id,))
            for row in stale_rows:
                record_event(
                    EVENT_PREFILL_QUARANTINED,
                    lot_id=lot_id,
                    lot_code=lot["lot_code"],
                    stress_mpa=row.get("stress_mpa"),
                    filler_id=filler_id,
                    filler_name=label,
                    detail={
                        "removed_stress_stamp_id": row["id"],
                        "prefill_blocked": row.get("prefill_blocked"),
                        "origin_stamped_at": row.get("stamped_at"),
                        "reason": "章未盖而正式应力栏已有数值，按 glassdraw-11 清出正式栏并留痕",
                    },
                    conn=conn,
                )
                conn.execute("DELETE FROM stress_stamps WHERE id = ?", (row["id"],))
                quarantined += 1
            if quarantined or int(lot.get("stress_checked") or 0) != 0:
                conn.execute(
                    "UPDATE ship_lots SET stress_checked = 0, updated_at = ? WHERE id = ?",
                    (_utc_now(), lot_id),
                )

        # 留痕/清除与拒绝决策同事务提交；预填数值本身从未写入正式栏。
        conn.commit()
        if already_stamped:
            return {
                "ok": False,
                "reason": STAMPED_LOCKED_REASON,
                "code": "STAMPED_LOCKED",
                "quarantined": quarantined,
            }
        return {
            "ok": False,
            "reason": PREFILL_BLOCKED_REASON,
            "code": "PRE_STAMP_PREFILL_BLOCKED",
            "quarantined": quarantined,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def reconcile_unstamped_prefills() -> dict[str, int]:
    """启动对账（glassdraw-11）：章未盖却已存在于正式应力栏的行，
    都是旧路径/事故留下的非法预填（可能是上一批抄来的数值）。

    把数值逐条转入编年审计后清出 stress_stamps，并复位 stress_checked。
    新口径下正式应力只与 stamp_applied=1 同事务提交，因此不存在合法孤儿行。
    """
    conn = get_connection()
    removed = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        orphans = fetch_all(
            conn,
            """
            SELECT ss.id AS stress_id, ss.lot_id, ss.stress_mpa, ss.prefill_blocked,
                   ss.stamped_at AS stress_stamped_at, l.lot_code
            FROM stress_stamps ss
            JOIN ship_lots l ON l.id = ss.lot_id
            WHERE l.stamp_applied = 0
            """,
        )
        for row in orphans:
            record_event(
                EVENT_PREFILL_QUARANTINED,
                lot_id=row["lot_id"],
                lot_code=row.get("lot_code"),
                stress_mpa=row.get("stress_mpa"),
                filler_id=None,
                filler_name="系统启动对账",
                detail={
                    "removed_stress_stamp_id": row["stress_id"],
                    "prefill_blocked": row.get("prefill_blocked"),
                    "origin_stamped_at": row.get("stress_stamped_at"),
                    "source": "startup_reconcile",
                    "reason": "旧库章前预填残留，按 glassdraw-11 清出正式栏并留痕",
                },
                conn=conn,
            )
            conn.execute("DELETE FROM stress_stamps WHERE id = ?", (row["stress_id"],))
            conn.execute(
                "UPDATE ship_lots SET stress_checked = 0, updated_at = ? WHERE id = ?",
                (_utc_now(), row["lot_id"]),
            )
            removed += 1
        conn.commit()
        if removed:
            return {"ok": True, "quarantined": removed}
        return {"ok": True, "quarantined": 0}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def wrong_ship_disposition(lot_id: int, mode: str) -> dict[str, Any]:
    if mode not in ("return_truck", "shadow_hold"):
        return {"ok": False, "reason": "须整车退回或影子扣留择一"}
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE ship_lots SET wrong_ship_flag = 1, disposition = ?, ship_status = ?, updated_at = ?"
            " WHERE id = ?",
            (mode, "returned" if mode == "return_truck" else "shadow", _utc_now(), lot_id),
        )
        conn.commit()
        if mode == "shadow_hold":
            conn.execute(
                "INSERT INTO shadow_holds (lot_id, hold_reason, qty_tubes, active, created_at)"
                " VALUES (?,?,?,?,?)",
                (lot_id, "错发管影子扣留", lot.get("out_tube_count") or lot["in_tube_count"], 1, _utc_now()),
            )
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def set_retail_tag(lot_id: int, tag: str) -> dict[str, Any]:
    lot = _get_lot(lot_id)
    if not lot:
        return {"ok": False, "reason": "批次不存在"}
    trial = int(lot.get("trial_batch", 0))
    if trial and tag == "retail":
        cuts = run_cut_checks("ship_lot", {"trial_retail_mismatch": 1})
        if any(c.get("block") for c in cuts):
            return {"ok": False, "reason": "试拉批次被库页标成量产可售"}
    conn = get_connection()
    try:
        conn.execute("UPDATE ship_lots SET retail_tag = ?, updated_at = ? WHERE id = ?", (tag, _utc_now(), lot_id))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def shipping_dashboard() -> dict[str, Any]:
    conn = get_connection()
    try:
        stamped = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE stamp_applied = 1")
        in_kiln = fetch_one(conn, "SELECT COUNT(*) AS c FROM ship_lots WHERE ship_status = 'in_kiln'")
        slots = fetch_all(conn, "SELECT slot_code, occupied_count, capacity_tubes FROM kiln_slots")
        return {
            "stamped_lots": stamped["c"] if stamped else 0,
            "in_kiln_lots": in_kiln["c"] if in_kiln else 0,
            "slots": slots,
        }
    finally:
        conn.close()


def _get_lot(lot_id: int) -> dict[str, Any] | None:
    conn = get_connection()
    try:
        return fetch_one(conn, "SELECT * FROM ship_lots WHERE id = ?", (lot_id,))
    finally:
        conn.close()


def _next_lot_code(conn) -> str:
    cur = conn.execute("SELECT COUNT(*) AS c FROM ship_lots")
    n = int(cur.fetchone()["c"]) + 1
    return f"LOT-{datetime.now().strftime('%Y%m%d')}-{n:04d}"
