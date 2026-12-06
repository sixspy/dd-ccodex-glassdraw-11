#!/usr/bin/env python3
"""race_gd_f11_pre.py — glassdraw-11 争用复现/验收脚本。

并发双请求，一边预填应力 12MPa（POST /api/v1/shipping/lots/{id}/stress），
一边盖出窑合格章（POST /api/v1/shipping/lots/{id}/stamp）。

口径（只取写法甲，不与影子草稿混用）：
  * 章没盖上之前，正式应力栏保持空白，12MPa 不能先写进去；
  * 正式应力只能与 stamp_applied=1 在盖章事务里同笔提交；
  * 预填请求必须被拒并留下编年审计痕迹。

脚本会自己起一个真实 uvicorn 子进程（临时库），跑完多轮后打印报告；
退出码 0 表示争用口径成立，非 0 表示见红（应力先于章 / 盖章链路断裂 / 留痕缺失）。

用法：
    .venv/bin/python race_gd_f11_pre.py                # 默认 10 轮、端口 13419
    RACE_ROUNDS=20 RACE_PORT=13420 .venv/bin/python race_gd_f11_pre.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MPA = 12.0
PORT = int(os.environ.get("RACE_PORT", "13419"))
ROUNDS = int(os.environ.get("RACE_ROUNDS", "10"))
BASE = f"http://127.0.0.1:{PORT}"

DB_DIR = Path(tempfile.mkdtemp(prefix="gd_f11_race_"))
DB_PATH = DB_DIR / "race_gd_f11.db"
os.environ["GLASSDRAW_DB"] = str(DB_PATH)
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from backend.db.connection import init_database  # noqa: E402


def log(msg: str) -> None:
    print(f"[race-f11] {msg}", flush=True)


def raw_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def prepare_database() -> None:
    """建库播种，并把测厚样置为已回（解除切口 2）。"""
    init_database(force_seed=True)
    conn = raw_conn()
    try:
        conn.execute("UPDATE wall_gauges SET sample_returned = 1")
        conn.commit()
    finally:
        conn.close()


def start_server() -> subprocess.Popen:
    env = dict(os.environ)
    env["GLASSDRAW_DB"] = str(DB_PATH)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "backend.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(PORT),
            "--log-level",
            "warning",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 40
    with httpx.Client(base_url=BASE, timeout=5) as client:
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"uvicorn 提前退出:\n{out}")
            try:
                if client.get("/api/health").status_code == 200:
                    log(f"uvicorn 已就绪 {BASE}（临时库 {DB_PATH}）")
                    return proc
            except Exception:
                time.sleep(0.25)
    proc.terminate()
    raise RuntimeError("uvicorn 启动超时")


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def login(client: httpx.Client, username: str, password: str) -> str:
    r = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    r.raise_for_status()
    return r.json()["token"]


def create_race_lot(round_no: int) -> int:
    """直接建 P-RACE-xx 未盖章批次，并在新 schema 下写入快测时间前置。"""
    code = f"P-RACE-{round_no:02d}"
    conn = raw_conn()
    try:
        cur = conn.execute(
            "INSERT INTO ship_lots (lot_code, run_id, slot_id, in_tube_count, out_tube_count,"
            " stress_checked, stamp_applied, trial_batch, retail_tag, ship_status, updated_at)"
            " VALUES (?, 1, 1, 12, NULL, 0, 0, 0, 'hold', 'in_kiln', ?)",
            (code, f"2026-12-06T09:{round_no:02d}:00Z"),
        )
        lot_id = int(cur.lastrowid)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(ship_lots)").fetchall()}
        if "quick_test_at" in cols:
            conn.execute(
                "UPDATE ship_lots SET quick_test_at = ?, quick_test_inspector_id = 2 WHERE id = ?",
                (f"2026-12-06T09:{round_no:02d}:00Z", lot_id),
            )
        conn.commit()
        return lot_id
    finally:
        conn.close()


def db_snapshot(lot_id: int) -> tuple[dict, list[dict], list[dict] | None]:
    conn = raw_conn()
    try:
        lot = dict(
            conn.execute("SELECT * FROM ship_lots WHERE id = ?", (lot_id,)).fetchone()
        )
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM stress_stamps WHERE lot_id = ? ORDER BY id", (lot_id,)
            ).fetchall()
        ]
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        chron = None
        if "audit_chronicle" in tables:
            chron = [
                dict(r)
                for r in conn.execute(
                    "SELECT event_type, stress_mpa, filler_id FROM audit_chronicle WHERE lot_id = ? ORDER BY id",
                    (lot_id,),
                ).fetchall()
            ]
        return lot, rows, chron
    finally:
        conn.close()


def run_round(client: httpx.Client, headers: dict, round_no: int) -> dict:
    lot_id = create_race_lot(round_no)
    barrier = threading.Barrier(2)
    outcomes: dict[str, tuple[int, object]] = {}

    def prefill() -> None:
        barrier.wait(timeout=20)
        r = client.post(
            f"/api/v1/shipping/lots/{lot_id}/stress",
            headers=headers,
            json={"stress_mpa": MPA},
        )
        try:
            body = r.json()
        except Exception:
            body = r.text
        outcomes["prefill"] = (r.status_code, body)

    def stamp() -> None:
        barrier.wait(timeout=20)
        r = client.post(
            f"/api/v1/shipping/lots/{lot_id}/stamp",
            headers=headers,
            json={"stress_mpa": MPA},
        )
        try:
            body = r.json()
        except Exception:
            body = r.text
        outcomes["stamp"] = (r.status_code, body)

    t1 = threading.Thread(target=prefill, name=f"pre-{round_no}")
    t2 = threading.Thread(target=stamp, name=f"stamp-{round_no}")
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    lot, rows, chron = db_snapshot(lot_id)
    return {
        "round": round_no,
        "lot_id": lot_id,
        "code": f"P-RACE-{round_no:02d}",
        "outcomes": outcomes,
        "lot": lot,
        "stress_rows": rows,
        "chronicle": chron,
    }


def evaluate(rounds: list[dict]) -> list[str]:
    failures: list[str] = []
    for rd in rounds:
        i = rd["round"]
        pre_status, pre_body = rd["outcomes"].get("prefill", (None, None))
        stamp_status, stamp_body = rd["outcomes"].get("stamp", (None, None))
        lot = rd["lot"]
        rows = rd["stress_rows"]

        # 1) 争用不变量：有应力行则章必已盖
        for row in rows:
            if int(lot["stamp_applied"]) != 1:
                failures.append(
                    f"R{i}: 应力 {row.get('stress_mpa')} 先于章落入 {rd['code']}（stress_stamps id={row.get('id')}）"
                )

        # 2) 甲口径结局：预填 400 且原因正确
        if pre_status != 400:
            failures.append(f"R{i}: 预填期望 400，实际 {pre_status} {pre_body}")
        elif "合格章未盖" not in json.dumps(pre_body, ensure_ascii=False):
            failures.append(f"R{i}: 预填拒绝原因未指向合格章未盖：{pre_body}")

        # 3) 盖章成功且应力同笔
        if stamp_status != 200:
            failures.append(f"R{i}: 盖章期望 200，实际 {stamp_status} {stamp_body}")
        elif int(lot["stamp_applied"]) != 1 or len(rows) != 1:
            failures.append(
                f"R{i}: 盖章返回成功但落库不一致 stamp={lot['stamp_applied']} rows={rows}"
            )
        elif float(rows[0]["stress_mpa"]) != MPA:
            failures.append(f"R{i}: 正式应力值错误：{rows[0]['stress_mpa']}")

        # 4) 编年留痕
        chron = rd["chronicle"]
        if chron is None:
            failures.append(f"R{i}: 缺少 audit_chronicle 编年留痕表")
        else:
            types = {e["event_type"] for e in chron}
            if "stress_prefill_rejected" not in types:
                failures.append(f"R{i}: 编年缺少 stress_prefill_rejected 留痕：{types}")
            if stamp_status == 200 and "stress_stamped" not in types:
                failures.append(f"R{i}: 编年缺少 stress_stamped 同笔留痕：{types}")

        log(
            f"R{i:02d} {rd['code']} pre={pre_status} stamp={stamp_status} "
            f"stamp_applied={lot['stamp_applied']} stress_rows={len(rows)} "
            f"chronicle={None if chron is None else sorted({e['event_type'] for e in chron})}"
        )
        if pre_status != 400 or stamp_status != 200 or failures and failures[-1].startswith(f"R{i}:"):
            log(f"     pre_body={pre_body}")
            log(f"     stamp_body={stamp_body}")
    return failures


def main() -> int:
    log(f"glassdraw-11 争用脚本：{ROUNDS} 轮并发双请求，端口 {PORT}")
    prepare_database()
    proc = start_server()
    try:
        with httpx.Client(base_url=BASE, timeout=30) as client:
            token = login(client, "op01", "op01")
            headers = {"Authorization": f"Bearer {token}"}
            rounds = [run_round(client, headers, i) for i in range(1, ROUNDS + 1)]
        failures = evaluate(rounds)
        if failures:
            log(f"见红 {len(failures)} 项：")
            for f in failures:
                print("  ✗ " + f)
            print("\n结论：争用口径未成立 —— 章前预填可能先于章落栏，或链路断裂。")
            return 1
        log(f"全部 {ROUNDS} 轮通过：预填均被事务拒绝，应力与章同笔原子落库，编年留痕完整。")
        print("\n结论：green —— 章没盖上之前应力栏保持空白，12MPa 未先写入。")
        return 0
    finally:
        stop_server(proc)


if __name__ == "__main__":
    raise SystemExit(main())
