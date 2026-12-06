"""gd_f11_mpa_yi · 失败测乙：出窑合格页不得把章前预填的 12MPa 显示成已测定。

页对照两条主页面：
  - 出窑合格（frontend/js/views/shipping.js）：应力栏只认盖章同笔落库的正式
    stress_mpa；P-11 章未盖、库里残留 12 时，页面应力栏必须空白（占位 —），
    不得再用 stress_checked 把预填标成「已检」。
  - 测厚联检（frontend/js/views/gauges.js）：必须有「快测时间」，快测时间为空
    即说明还没测，应力栏不该有数；快测时间、登记人经 /gauges/quick-tests 下发。
并核对编年审计 API 的预填留痕与填写人（op01 / qc02）。

旧代码上本文件应见红：/audit/chronicle 与 /gauges/quick-tests 不存在（404），
/lots 不投影 stress_mpa，shipping.js 仍用 stress_checked ? "已检" 渲染，
gauges.js 没有快测时间列。
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SHIPPING_JS = ROOT / "frontend" / "js" / "views" / "shipping.js"
GAUGES_JS = ROOT / "frontend" / "js" / "views" / "gauges.js"
FIVE_PAGES = [
    ("dashboard", "总览看板"),
    ("furnace-wizard", "炉温开次向导"),
    ("gauges", "测厚联检"),
    ("shipping", "出窑合格"),
    ("slots", "窑位占用"),
]


def test_yi_01_shipping_lots_payload_projects_official_stress_only(f11):
    """页面数据源：章未盖的 P-11 即便有残留 12MPa，正式应力投影也是 None。"""
    pid = f11.create_p11(contaminated=True)

    r = f11.client.get("/api/v1/shipping/lots", headers=f11.headers)
    assert r.status_code == 200
    p11 = [l for l in r.json()["items"] if l["lot_code"] == "P-11"]
    assert len(p11) == 1
    p11 = p11[0]
    assert int(p11["stamp_applied"]) == 0
    assert "stress_mpa" in p11, "/lots 必须显式投影正式应力字段"
    assert p11["stress_mpa"] is None, "章未盖时预填 12 不得作为已测定应力下发"
    assert p11.get("quick_test_at") is None


def test_yi_02_shipping_page_source_keeps_stress_column_blank_before_stamp(f11):
    """出窑合格页脚本：应力栏绑定正式 stress_mpa，空值空白占位；
    不再把 stress_checked（可被预填置位）当成「已检」。"""
    text = SHIPPING_JS.read_text(encoding="utf-8")
    served = f11.client.get("/assets/js/views/shipping.js")
    assert served.status_code == 200
    assert served.text == text or "stress_mpa" in served.text  # 静态挂载原样下发

    assert "stress_mpa" in text
    assert "quick_test_at" in text
    # 旧渲染 `l.stress_checked ? "已检" : "未检"` 必须消失
    assert "已检" not in text, "应力栏不得再用 stress_checked 显示「已检」"
    # 空值要有空白/占位表达，而不是把数字 12 直接画出来
    assert '?"—"' in text.replace(" ", "") or "? \"—\"" in text or "—" in text


def test_yi_03_gauges_page_exposes_quick_test_time_and_empty_means_no_value(f11):
    """测厚联检：快测时间接口 + 页面列；P-11 未快测时时间为空、正式应力为空。"""
    pid = f11.create_p11(contaminated=True)

    r = f11.client.get("/api/v1/gauges/quick-tests", headers=f11.headers)
    assert r.status_code == 200, r.text
    rows = r.json()["items"]
    p11 = [x for x in rows if x["lot_code"] == "P-11"]
    assert len(p11) == 1
    assert p11[0]["quick_test_at"] is None, "快测时间空着就说明还没测"
    assert p11[0]["official_stress_mpa"] is None, "没测就栏里不该有数"

    text = GAUGES_JS.read_text(encoding="utf-8")
    assert "快测时间" in text
    assert "quick_test_at" in text
    served = f11.client.get("/assets/js/views/gauges.js")
    assert served.status_code == 200
    assert "快测时间" in served.text
    assert "quick_test_at" in served.text


def test_yi_04_empty_quick_test_time_blocks_stamp_and_keeps_column_empty(f11):
    """快测时间为空 + 残留预填：预填被拒、污染清除；盖章同样被快测联检挡下。"""
    pid = f11.create_p11(contaminated=True)

    rp = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=f11.headers,
        json={"stress_mpa": 12.0},
    )
    assert rp.status_code == 400
    assert "合格章未盖" in str(rp.json()["detail"])

    f11.return_all_samples()
    rs = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stamp",
        headers=f11.headers,
        json={"stress_mpa": 12.0},
    )
    assert rs.status_code == 400
    detail = str(rs.json().get("detail"))
    assert "快测" in detail, f"缺快测时间必须被联检挡住，实际：{detail}"

    lot = f11.lot_row(pid)
    assert int(lot["stamp_applied"]) == 0
    assert f11.stress_rows(pid) == []


def test_yi_05_chronicle_api_traces_prefill_with_filler_identity(f11):
    """编年审计服务：预填留痕可经 API 读取，填写人来自身份鉴权会话。"""
    pid = f11.create_p11(code="P-11-YI")
    qc_headers, _ = f11.login("qc02", "qc02")

    r = f11.client.post(
        f"/api/v1/shipping/lots/{pid}/stress",
        headers=qc_headers,
        json={"stress_mpa": 12.0},
    )
    assert r.status_code == 400

    c = f11.client.get(f"/api/v1/audit/chronicle?lot_id={pid}", headers=f11.headers)
    assert c.status_code == 200, c.text
    events = c.json()["items"]
    rejected = [e for e in events if e["event_type"] == "stress_prefill_rejected"]
    assert len(rejected) == 1
    ev = rejected[0]
    assert float(ev["stress_mpa"]) == 12.0
    assert int(ev["filler_id"]) == 2  # qc02
    assert ev["filler_name"] and ("质检" in ev["filler_name"] or "qc02" in ev["filler_name"])
    assert ev["cut_id"] == "glassdraw-11"

    # 未盖章批次绝不能出现「应力已定 / 已盖章」类正式事件
    assert not [e for e in events if e["event_type"] in ("stress_stamped", "stress_determined")]


def test_yi_06_five_pages_assets_are_served_and_syntax_fixtures_present(f11):
    """五页清单回归：出窑合格应力栏、测厚联检快测时间、总览看板、
    炉温开次向导、窑位占用 的脚本与首页均由同一服务挂载。"""
    idx = f11.client.get("/")
    assert idx.status_code == 200
    assert "玻璃拉管退火台" in idx.text

    for view, title in FIVE_PAGES:
        resp = f11.client.get(f"/assets/js/views/{view}.js")
        assert resp.status_code == 200, view
        assert len(resp.text) > 500
        if view in ("shipping", "gauges"):
            continue
        # 其余三页保持各自页面标题文案
        assert title in resp.text or view in resp.text


def test_yi_07_chronicle_requires_session(f11):
    """编年留痕属于鉴权数据：无令牌不得读取。"""
    r = f11.client.get("/api/v1/audit/chronicle")
    assert r.status_code == 401
