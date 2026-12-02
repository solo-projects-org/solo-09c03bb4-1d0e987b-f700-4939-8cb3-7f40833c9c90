#!/usr/bin/env python3
"""“核查遇上换报”实跑驱动（仅标准库，对真实 HTTP 服务发请求）。

剧本：
  1. 建 20 表批并顺序补 20 轮相互一致的报告（当前判定版 v21）；
  2. 后台发起缺省整批核查（按核查开始时生效版 v21 还原、单次共享枚举，
     20 表 20 轮约 0.5~1s）；
  3. 稍等片刻（确认核查已完成开始时的版本读取、进入计算窗口）后，
     对第 1 轮发起换报（载荷由同一隐藏状态导出，保证合起来仍可行），
     换报发布 v22；
  4. 断言：核查结果仍整份保存为所据 v21（文档内 R1 是换报前载荷）；
     查现行版 v22 的核查得到 404 CROSS_CHECK_NOT_FOUND 明示；
     旧版 v21 可按号回查；对 v22 补核查后 /current 可取。

用法：python3 scripts/crosscheck_concurrent_demo.py [BASE_URL]
可用环境变量 OVERLAP_DELAY（秒，默认 0.25）调整换报延迟。
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1
        else os.environ.get("BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
OVERLAP_DELAY = float(os.environ.get("OVERLAP_DELAY", "0.25"))


def call(method: str, path: str, body=None, timeout: float = 180.0):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def main() -> int:
    failures: list[str] = []

    def expect(name: str, cond: bool, extra: str = "") -> None:
        print(f"  [{'OK' if cond else 'FAIL'}] {name}" + (f" -- {extra}" if extra and not cond else ""))
        if not cond:
            failures.append(name)

    print(f"目标服务: {BASE}")
    code, health = call("GET", "/health", timeout=5)
    if code != 200 or health.get("status") != "ok":
        print(f"服务不可用: {code} {health}")
        return 2
    print(f"  服务就绪: {health['version']} (db={health['db_path']})")

    meters = [f"K{i:02d}" for i in range(1, 21)]
    code, batch = call("POST", "/api/batches",
                       {"name": "核查遇上换报-实跑批", "meter_ids": meters})
    expect("建批 201", code == 201, f"code={code}")
    bid = batch["id"]
    print(f"  BATCH_ID={bid}")

    rnd = random.Random(4242)
    hidden = rnd.getrandbits(20)
    for no in range(1, 21):
        bits = rnd.sample(range(20), rnd.randint(4, 16))
        mask = 0
        for b in bits:
            mask |= 1 << b
        connected = [meters[b] for b in bits]
        count = (hidden & mask).bit_count()
        code, body = call("POST", f"/api/batches/{bid}/rounds", {
            "round_no": no, "connected_meter_ids": connected,
            "non_response_count": count, "note": f"并发准备 R{no}",
        })
        if code != 200:
            print(f"  准备 R{no} 失败: {code} {body}")
            return 2
    code, cur = call("GET", f"/api/batches/{bid}/judgments")
    v_start = cur["version"]
    expect("20 轮准备完成，当前生效版 v21", v_start == 21, f"version={v_start}")
    original_r1 = None
    code, rounds_body = call("GET", f"/api/batches/{bid}/rounds")
    original_r1 = next(r for r in rounds_body["rounds"] if r["round_no"] == 1)
    print(f"  换报前 R1: 接入 {original_r1['connected_meter_ids']}，"
          f"未应答 {original_r1['non_response_count']}")

    new_connected = ["K01"]
    new_count = int(hidden & 1)

    check_holder: dict = {}
    replace_holder: dict = {}

    def run_check() -> None:
        t0 = time.perf_counter()
        check_holder["code"], check_holder["body"] = call(
            "POST", f"/api/batches/{bid}/cross-checks", {})
        check_holder["wall"] = time.perf_counter() - t0

    def run_replace() -> None:
        t0 = time.perf_counter()
        replace_holder["code"], replace_holder["body"] = call(
            "POST", f"/api/batches/{bid}/rounds", {
                "round_no": 1,
                "connected_meter_ids": new_connected,
                "non_response_count": new_count,
                "note": "核查进行中的换报",
            })
        replace_holder["wall"] = time.perf_counter() - t0

    tc = threading.Thread(target=run_check, name="cross-check")
    tr = threading.Thread(target=run_replace, name="replace-r1")
    t_start = time.perf_counter()
    tc.start()
    print(f"  核查已发出，等待 {OVERLAP_DELAY}s 使其进入计算窗口……")
    time.sleep(OVERLAP_DELAY)
    tr.start()
    tc.join(timeout=200)
    tr.join(timeout=200)
    wall_total = time.perf_counter() - t_start

    print(f"  时序：核查墙钟 {check_holder.get('wall', 0):.2f}s，"
          f"换报墙钟 {replace_holder.get('wall', 0):.2f}s，"
          f"换报延迟 {OVERLAP_DELAY}s，总墙钟 {wall_total:.2f}s")

    expect("核查 HTTP 200", check_holder.get("code") == 200,
           str(check_holder.get("body"))[:300])
    expect("换报 HTTP 200 且 action=replaced",
           replace_holder.get("code") == 200
           and replace_holder.get("body", {}).get("action") == "replaced",
           str(replace_holder.get("body"))[:300])
    expect("换报发布 v22",
           replace_holder.get("body", {}).get("judgment_version") == v_start + 1,
           str(replace_holder.get("body", {}).get("judgment_version")))

    doc = check_holder.get("body") or {}
    based = doc.get("based_version")
    expect("核查所据版号冻结为核查开始时的 v21", based == v_start, f"based={based}")
    expect("核查版本来源标记 current_at_check_start",
           doc.get("version_source") == "current_at_check_start")
    expect("冻结核查还原快照计数自洽",
           doc.get("reconstruction_matches_snapshot") is True,
           f"G={doc.get('feasible_solution_count')} "
           f"stored={doc.get('stored_solution_count')}")
    frozen_r1 = next((r for r in doc.get("rounds", []) if r["round_no"] == 1), None)
    expect("冻结文档中的 R1 是换报前旧载荷",
           frozen_r1 is not None
           and frozen_r1["connected_meter_ids"] == original_r1["connected_meter_ids"]
           and frozen_r1["reported_non_response_count"] == original_r1["non_response_count"],
           str(frozen_r1))
    print(f"  冻结核查结论：互证通过 {doc.get('summary', {}).get('mutual_verified')} 轮，"
          f"需查底单 {doc.get('summary', {}).get('needs_base_sheet')} 轮，"
          f"引擎 {doc.get('elapsed_ms')}ms")

    code, cur_cc = call("GET", f"/api/batches/{bid}/cross-checks/current")
    expect("换报后查现行版 v22 核查 -> 404 CROSS_CHECK_NOT_FOUND 明示",
           code == 404 and isinstance(cur_cc, dict)
           and cur_cc.get("detail", {}).get("code") == "CROSS_CHECK_NOT_FOUND"
           and cur_cc["detail"].get("version") == v_start + 1,
           f"code={code} body={str(cur_cc)[:260]}")
    print(f"  明示报文：{cur_cc.get('detail', {}).get('message') if isinstance(cur_cc, dict) else cur_cc}")

    code, old = call("GET", f"/api/batches/{bid}/cross-checks/versions/{v_start}")
    expect(f"旧版 v{v_start} 可按号回查到冻结核查（同一 check_id）",
           code == 200 and old.get("check_id") == doc.get("check_id"),
           f"code={code}")

    code, fresh = call("POST", f"/api/batches/{bid}/cross-checks", {})
    expect("对现行 v22 补核查 -> 200 且基于 v22",
           code == 200 and fresh.get("based_version") == v_start + 1,
           f"code={code} {str(fresh)[:200]}")
    fresh_r1 = next((r for r in fresh.get("rounds", []) if r["round_no"] == 1), None)
    expect("v22 核查文档含换报后 R1=['K01']",
           fresh_r1 is not None and fresh_r1["connected_meter_ids"] == new_connected
           and fresh_r1["reported_non_response_count"] == new_count,
           str(fresh_r1))

    code, cur2 = call("GET", f"/api/batches/{bid}/cross-checks/current")
    expect("补核查后 /current 返回 v22 结果",
           code == 200 and cur2.get("based_version") == v_start + 1, f"code={code}")

    code, lst = call("GET", f"/api/batches/{bid}/cross-checks")
    expect("记录列表含 v21 冻结记录与 v22 新记录",
           code == 200
           and sorted(r["based_version"] for r in lst["records"]) == [v_start, v_start + 1],
           str([(r["based_version"], r["check_id"]) for r in lst.get("records", [])]))

    if failures:
        print(f"\n并发实跑存在 {len(failures)} 项失败: {failures}")
        return 1
    print("\n[OK] 核查遇上换报：冻结版核查整份保存、换报正常生效、旧版可回查、"
          "新版未核查被明示、补核查后现行版可取。")
    print(f"  BATCH_ID={bid}（可继续用 curl 查看: {BASE}/api/batches/{bid}/cross-checks）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
