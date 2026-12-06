"""gd_f11_pre_race · 争用失败测：预填应力与盖合格章并发双请求。

用 threading.Barrier 让两个 HTTP 请求同时发出，多轮重复。核心争用不变量：
  「应力先于章落进栏内」绝不允许 —— 正式应力行与 stamp_applied=1 必须由
  盖章事务同笔提交；预填请求在章未落时一律被事务拒绝。

旧代码上本文件见红：盖章链路被 cut-11 空桩以 stamp_applied=0 反向自锁
（/stamp 返回 400），且检查/写入跨连接、无事务级串行化。
独立可执行并发脚本见仓库根目录 race_gd_f11_pre.py。
"""
from __future__ import annotations

import threading

from gd_f11_support import F11_MPA

ROUNDS = 6


def _run_one_round(f11, round_no: int) -> tuple[int, dict, dict, list[dict]]:
    code = f"P-RACE-{round_no:02d}"
    pid = f11.create_p11(code=code, contaminated=False)
    f11.return_all_samples()
    # 快测时间作为盖章前置先就位（真实快测已完成）；旧 schema 无此列时返回 False。
    f11.set_quick_test(pid, at=f"2026-12-06T09:{round_no:02d}:00Z")

    outcomes: dict[str, tuple[int, object]] = {}
    barrier = threading.Barrier(2)

    def prefill_worker() -> None:
        barrier.wait(timeout=15)
        r = f11.client.post(
            f"/api/v1/shipping/lots/{pid}/stress",
            headers=f11.headers,
            json={"stress_mpa": F11_MPA},
        )
        outcomes["prefill"] = (r.status_code, r.json())

    def stamp_worker() -> None:
        barrier.wait(timeout=15)
        r = f11.client.post(
            f"/api/v1/shipping/lots/{pid}/stamp",
            headers=f11.headers,
            json={"stress_mpa": F11_MPA},
        )
        outcomes["stamp"] = (r.status_code, r.json())

    t_pre = threading.Thread(target=prefill_worker, name=f"prefill-{round_no}")
    t_stamp = threading.Thread(target=stamp_worker, name=f"stamp-{round_no}")
    t_pre.start()
    t_stamp.start()
    t_pre.join(timeout=30)
    t_stamp.join(timeout=30)
    assert not t_pre.is_alive(), "预填请求线程超时"
    assert not t_stamp.is_alive(), "盖章请求线程超时"

    lot = f11.lot_row(pid)
    rows = f11.stress_rows(pid)
    return pid, outcomes, lot, rows


def test_race_prefill_and_stamp_never_let_stress_land_before_stamp(f11):
    for i in range(1, ROUNDS + 1):
        pid, outcomes, lot, rows = _run_one_round(f11, i)

        # 争用不变量（对任意交错顺序都成立）：栏里一旦有正式应力，章必已盖。
        for row in rows:
            assert int(lot["stamp_applied"]) == 1, (
                f"第 {i} 轮：应力 {row.get('stress_mpa')} 先于合格章落入批次 {pid}"
            )

        pre_status, pre_body = outcomes["prefill"]
        stamp_status, stamp_body = outcomes["stamp"]

        # 甲口径的确定结局：预填被拒（400，章未盖原因）；盖章成功（200）。
        assert pre_status == 400, f"第 {i} 轮预填应被拒，实际 {pre_status}: {pre_body}"
        assert "合格章未盖" in str(pre_body.get("detail")), f"第 {i} 轮预填拒绝原因错误：{pre_body}"

        assert stamp_status == 200, f"第 {i} 轮盖章应成功，实际 {stamp_status}: {stamp_body}"

        assert int(lot["stamp_applied"]) == 1
        assert len(rows) == 1, f"第 {i} 轮正式应力应只有一条同笔记录，实际 {rows}"
        assert float(rows[0]["stress_mpa"]) == F11_MPA
        assert int(rows[0]["stamper_id"]) == 1


def test_race_repeated_rounds_leave_no_orphan_prefill(f11):
    """多轮并发后全库扫描：不存在「有应力行但章未盖」的孤儿预填。"""
    for i in range(ROUNDS):
        _run_one_round(f11, i + 100)

    conn = f11.db()
    try:
        orphans = conn.execute(
            "SELECT ss.lot_id, ss.stress_mpa FROM stress_stamps ss "
            "JOIN ship_lots l ON l.id = ss.lot_id WHERE l.stamp_applied = 0"
        ).fetchall()
        assert [dict(r) for r in orphans] == [], "存在应力先于章的孤儿记录"
    finally:
        conn.close()
