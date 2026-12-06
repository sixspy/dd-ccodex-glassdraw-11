"""gd_f11_pre_jia · 失败测甲（口径甲：章未落 → 同一数据库事务拒掉应力预填）。

主链路：编号 glassdraw-11，「合格章未盖前应力栏禁预填」。
甲写法要求：
  1. 先复现夹具：批次 P-11 章未盖，正式应力栏已是 12.0 MPa（事故现场）；
  2. 未盖章时任何应力预填都在事务边界被拒，正式应力栏零改、stress_checked 不被置位；
  3. 已落库的章前预填（污染）必须从正式应力栏清除，并在编年审计里留痕（含填写人）；
  4. 正式应力只由「盖合格章」这一笔在同一事务里原子写入，盖章后预填不得改写；
  5. 填写人来自身份鉴权会话（op01=1 / qc02=2），审计可追溯。

注意：旧代码在 record_stress_check 里已有一个调用空桩的粗拦截，
表面上 /stress 会 400（单点假绿），但它跨连接、非事务、不清污染、不留痕、
不贯通填写人，且盖章链路会被同一个桩反向自锁。本文件的强断言在旧代码上必须见红。
"""
from __future__ import annotations

import pytest

from gd_f11_support import CUT_ID, F11_MPA, P11_CODE


def test_jia_01_reproduce_fixture_p11_unstamped_with_12mpa_in_stress_column(f11):
    """复现章前预填夹具：P-11 章未盖，应力栏已是十二兆帕。"""
    pid = f11.create_p11(contaminated=True)

    lot = f11.lot_row(pid)
    assert lot["lot_code"] == P11_CODE
    assert int(lot["stamp_applied"]) == 0, "夹具前提：合格章未盖"
    assert int(lot["stress_checked"]) == 1, "旧路径把章前预填置成了已检"

    rows = f11.stress_rows(pid)
    assert len(rows) == 1
    assert float(rows[0]["stress_mpa"]) == F11_MPA, "夹具前提：应力栏已是 12.0 MPa"
    assert rows[0]["stamper_id"] is None, "此时不应有盖章人"


def test_jia_02_prefill_while_unstamped_is_rejected_and_official_column_unchanged(f11):
    """干净 P-11：章未落时预填 12MPa 被拒，正式应力栏零改。"""
    pid = f11.create_p11(contaminated=False)
    before_lot = f11.lot_row(pid)
    before_rows = f11.stress_rows(pid)

    r = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=f11.headers,
        json={"stress_mpa": F11_MPA},
    )
    assert r.status_code == 400, r.text
    detail = str(r.json().get("detail"))
    assert "合格章未盖" in detail

    after_lot = f11.lot_row(pid)
    assert int(after_lot["stamp_applied"]) == 0
    assert int(after_lot["stress_checked"]) == int(before_lot["stress_checked"]) == 0
    assert f11.stress_rows(pid) == before_rows, "甲口径：未盖章则正式应力栏零改"


def test_jia_03_contaminated_prefill_is_purged_from_official_column_and_traced(f11):
    """事故夹具上再次触发预填：同一事务拒掉新预填，并把库里残留的 12MPa
    清出正式应力栏、移入编年留痕——页面清数字而库里留预填不算修复。"""
    pid = f11.create_p11(contaminated=True)

    r = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=f11.headers,
        json={"stress_mpa": F11_MPA},
    )
    assert r.status_code == 400, r.text
    assert "合格章未盖" in str(r.json().get("detail"))

    # 正式应力栏不得再保留章前预填的 12MPa
    assert f11.stress_rows(pid) == []
    lot = f11.lot_row(pid)
    assert int(lot["stamp_applied"]) == 0
    assert int(lot["stress_checked"]) == 0

    # 编年审计：拒绝留痕 + 污染清除留痕，且带编号与数值
    events = f11.chronicle(pid)
    assert events is not None, "缺少编年审计服务 audit_chronicle"
    types = [e["event_type"] for e in events]
    assert "stress_prefill_rejected" in types
    assert "stress_prefill_quarantined" in types

    rejected = [e for e in events if e["event_type"] == "stress_prefill_rejected"][-1]
    assert float(rejected["stress_mpa"]) == F11_MPA
    assert int(rejected["filler_id"]) == 1  # op01
    assert CUT_ID in (rejected["detail"] or "")

    quarantined = [e for e in events if e["event_type"] == "stress_prefill_quarantined"][-1]
    assert float(quarantined["stress_mpa"]) == F11_MPA


def test_jia_04_service_gate_carries_filler_identity_from_auth(f11):
    """服务层直调也必须接收身份鉴权给出的填写人（旧签名没有 filler）。"""
    from backend.shipping import service as ship_svc

    pid = f11.create_p11(contaminated=False)
    res = ship_svc.record_stress_check(
        pid, F11_MPA, filler_id=2, filler_name="质检乙班"
    )
    assert res.get("ok") is False
    assert "合格章未盖" in str(res.get("reason"))
    assert f11.stress_rows(pid) == []
    assert int(f11.lot_row(pid)["stress_checked"]) == 0

    events = f11.chronicle(pid)
    assert events is not None
    rejected = [e for e in events if e["event_type"] == "stress_prefill_rejected"]
    assert rejected and int(rejected[-1]["filler_id"]) == 2
    assert "质检乙班" in (rejected[-1]["filler_name"] or "")


def test_jia_05_stamp_is_the_only_official_writer_and_commits_stress_with_stamp(f11):
    """合法链路：测厚联检快测时间已登记 + 样已回 → 盖章成功，
    应力 12MPa 与章在同一笔落库，stamper 来自会话；盖章后预填不得改写。"""
    pid = f11.create_p11(contaminated=False)
    f11.return_all_samples()

    qr = f11.client.post(
        "/api/v1/gauges/quick-test", headers=f11.headers, json={"lot_id": pid}
    )
    assert qr.status_code == 200, qr.text
    quick_at = qr.json()["quick_test_at"]
    assert quick_at

    sr = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stamp",
        headers=f11.headers,
        json={"stress_mpa": F11_MPA},
    )
    assert sr.status_code == 200, sr.text

    lot = f11.lot_row(pid)
    assert int(lot["stamp_applied"]) == 1
    assert int(lot["stress_checked"]) == 1
    assert lot["ship_status"] == "stamped"
    assert lot["quick_test_at"] == quick_at  # 快测时间不被盖章覆盖

    rows = f11.stress_rows(pid)
    assert len(rows) == 1, "一个批次只能有一条正式应力记录（不得栏里+草稿两份）"
    assert float(rows[0]["stress_mpa"]) == F11_MPA
    assert int(rows[0]["prefill_blocked"]) == 0
    assert int(rows[0]["stamper_id"]) == 1
    assert rows[0]["stamped_at"]

    events = f11.chronicle(pid)
    stamped = [e for e in events if e["event_type"] == "stress_stamped"]
    assert len(stamped) == 1
    assert float(stamped[0]["stress_mpa"]) == F11_MPA
    assert int(stamped[0]["filler_id"]) == 1

    # 盖章完成后再走预填入口：拒绝，且正式应力仍是原实测值
    late = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=f11.headers,
        json={"stress_mpa": 99.0},
    )
    assert late.status_code == 400
    rows2 = f11.stress_rows(pid)
    assert len(rows2) == 1
    assert float(rows2[0]["stress_mpa"]) == F11_MPA


@pytest.mark.parametrize("copied_from_previous_batch", [12.0])
def test_jia_06_copied_value_from_previous_batch_cannot_land_first(f11, copied_from_previous_batch):
    """十二兆帕若是上一批抄来的，更不能先落进 P-11 这一批。"""
    pid = f11.create_p11(contaminated=True, mpa=copied_from_previous_batch)
    r = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=f11.headers,
        json={"stress_mpa": copied_from_previous_batch},
    )
    assert r.status_code == 400
    # 下一班打开 /shipping/lots 看到的 P-11 正式应力投影必须为空
    lots = f11.client.get("/api/v1/shipping/lots", headers=f11.headers).json()["items"]
    p11 = [l for l in lots if l["lot_code"] == P11_CODE][0]
    assert p11["stamp_applied"] == 0
    assert p11.get("stress_mpa") is None
    assert f11.stress_rows(pid) == []


def test_jia_07_startup_reconcile_quarantines_orphan_prefill_without_api_trigger(f11):
    """旧库残留的章前预填即使没人点「登记应力」，启动对账也必须清出正式栏并留痕，
    否则下一班打开页面仍会把 12MPa 当成已测。"""
    from backend.shipping import service as ship_svc

    pid = f11.create_p11(contaminated=True)  # 只造污染，不触发任何 API
    assert len(f11.stress_rows(pid)) == 1

    result = ship_svc.reconcile_unstamped_prefills()
    assert result["ok"] is True and result["quarantined"] == 1

    assert f11.stress_rows(pid) == []
    assert int(f11.lot_row(pid)["stress_checked"]) == 0
    events = f11.chronicle(pid)
    types = [e["event_type"] for e in events]
    assert "stress_prefill_quarantined" in types
    q = [e for e in events if e["event_type"] == "stress_prefill_quarantined"][-1]
    assert float(q["stress_mpa"]) == F11_MPA
    assert "startup_reconcile" in (q["detail"] or "")

    # 对账幂等：再次执行不再清除、不重复留痕
    again = ship_svc.reconcile_unstamped_prefills()
    assert again["quarantined"] == 0
    assert len([e for e in f11.chronicle(pid) if e["event_type"] == "stress_prefill_quarantined"]) == 1
