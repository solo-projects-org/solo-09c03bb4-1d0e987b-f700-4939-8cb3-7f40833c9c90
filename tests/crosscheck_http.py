#!/usr/bin/env python3
"""整批互证核查（cross-check）HTTP 端到端自测（标准库 urllib）。

先启动服务（docker compose up -d --build 或 ./scripts/run_local.sh），然后：
    python3 tests/crosscheck_http.py [BASE_URL]

覆盖：
  1. 入参/路径错误（version 越界 422、未知批次/版号 404、未核查明示）；
  2. 5 表剧本的互证判定（R2 互证通过、R1/R3 需查底单）与取值集合；
  3. 指定历史版号核查、?version= 查询参数、记录列表、按 id/按版号/现行版回查；
  4. 核查与同批换报并发：两者都成功、冻结/推进语义与回查不变量。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")).rstrip("/")

PASS = 0
FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {extra}")


def call(method: str, path: str, body=None, timeout: float = 180.0):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return resp.status, None
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return exc.code, payload


def wait_health(timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            code, body = call("GET", "/health", timeout=5)
            if code == 200 and body.get("status") == "ok":
                print(f"  服务已就绪: {body}")
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    raise RuntimeError(f"服务在 {timeout_s}s 内未就绪: {BASE}")


METERS5 = ["DDB-001", "DDB-002", "DDB-003", "DDB-004", "DDB-005"]


def build_demo_batch() -> str:
    code, batch = call("POST", "/api/batches",
                       {"name": "crosscheck-http 剧本批", "meter_ids": METERS5})
    assert code == 201, (code, batch)
    bid = batch["id"]

    def submit(no, connected, count, note=""):
        code, body = call("POST", f"/api/batches/{bid}/rounds", {
            "round_no": no, "connected_meter_ids": connected,
            "non_response_count": count, "note": note,
        })
        assert code == 200, (no, code, body)

    submit(1, METERS5[:3], 1, "R1")
    submit(2, METERS5[:2], 1, "R2补报")
    submit(2, ["DDB-001"], 0, "R2换报")
    submit(3, ["DDB-002"], 1, "R3")
    return bid


def round_map(doc: dict) -> dict:
    return {r["round_no"]: r for r in doc["rounds"]}


def test_validation_and_missing() -> None:
    print("\n[1] 入参校验与未核查明示")
    code, _ = call("POST", "/api/batches/batch_nope/cross-checks", {})
    check("未知批次发起核查 -> 404", code == 404, f"code={code}")

    code, _ = call("POST", "/api/batches/batch_nope/cross-checks", {"version": 1})
    check("未知批次+version -> 404", code == 404, f"code={code}")

    # 先建一个空剧本批次（v1，无轮次、从未核查）
    code, batch = call("POST", "/api/batches",
                       {"name": "crosscheck-http 未核查批", "meter_ids": ["X1", "X2"]})
    check("建批 -> 201", code == 201, f"code={code}")
    bid = batch["id"]

    code, body = call("GET", f"/api/batches/{bid}/cross-checks/current")
    check("现行版 v1 未核查 -> 404", code == 404, f"code={code} body={body}")
    check("错误码 CROSS_CHECK_NOT_FOUND 且明示 version=1",
          isinstance(body, dict) and body.get("detail", {}).get("code") == "CROSS_CHECK_NOT_FOUND"
          and body["detail"].get("version") == 1
          and "尚未做整批互证核查" in body["detail"]["message"],
          str(body)[:300])

    code, body = call("GET", f"/api/batches/{bid}/cross-checks/versions/2")
    check("查不存在的版号 v2 -> 404 NOT_FOUND（版本不存在先于核查记录）",
          code == 404 and isinstance(body, dict)
          and body.get("detail", {}).get("code") == "NOT_FOUND", str(body)[:200])

    code, body = call("POST", f"/api/batches/{bid}/cross-checks", {"version": 0})
    check("version=0 -> 422", code == 422, f"code={code}")
    code, body = call("POST", f"/api/batches/{bid}/cross-checks", {"version": -3})
    check("version=-3 -> 422", code == 422, f"code={code}")
    code, body = call("POST", f"/api/batches/{bid}/cross-checks?version=0")
    check("query version=0 -> 422", code == 422, f"code={code}")

    # v1 空轮次核查本身应成功并保存
    code, doc = call("POST", f"/api/batches/{bid}/cross-checks", {})
    check("v1 空轮次核查 -> 200，round_count=0",
          code == 200 and doc["based_version"] == 1 and doc["round_count"] == 0
          and doc["states_scanned"] == 4, f"code={code} {str(doc)[:200]}")
    code, cur = call("GET", f"/api/batches/{bid}/cross-checks/current")
    check("核查后 /current -> 200 且同一记录",
          code == 200 and cur["check_id"] == doc["check_id"], f"code={code}")
    return bid


def test_mutual_verification_and_history(bid: str) -> None:
    print("\n[2] 5 表剧本：互证通过 / 需查底单判定")
    code, doc = call("POST", f"/api/batches/{bid}/cross-checks", {})
    check("缺省核查 -> 200 且所据为开始时生效版 v5",
          code == 200 and doc["based_version"] == 5
          and doc["version_source"] == "current_at_check_start"
          and doc["start_current_version"] == 5,
          f"code={code} {str(doc)[:200]}")
    check("还原快照计数一致（G=4=v5 solution_count）",
          doc["reconstruction_matches_snapshot"] is True
          and doc["feasible_solution_count"] == 4
          and doc["stored_solution_count"] == 4, str(doc.get("summary")))

    rm = round_map(doc)
    check("R1 取值 [1,2] -> needs_base_sheet（需查底单）",
          rm[1]["possible_non_response_counts"] == [1, 2]
          and rm[1]["status"] == "needs_base_sheet"
          and rm[1]["status_label"] == "需查底单", str(rm.get(1)))
    check("R2 取值 [0] 仅原报数 -> mutual_verified（互证通过）",
          rm[2]["possible_non_response_counts"] == [0]
          and rm[2]["status"] == "mutual_verified"
          and rm[2]["status_label"] == "互证通过", str(rm.get(2)))
    check("R3 取值 [0,1] -> needs_base_sheet",
          rm[3]["possible_non_response_counts"] == [0, 1]
          and rm[3]["status"] == "needs_base_sheet", str(rm.get(3)))
    check("汇总与轮号清单",
          doc["summary"] == {"total_rounds": 3, "mutual_verified": 1,
                             "needs_base_sheet": 2,
                             "feasible_solution_count": 4,
                             "states_scanned": 32,
                             "elapsed_ms": doc["summary"]["elapsed_ms"]}
          and doc["passed_round_numbers"] == [2]
          and doc["needs_base_sheet_round_numbers"] == [1, 3],
          str(doc["summary"]))
    check("每轮理由为中文且含轮号",
          all(r["reason"] and f"第 {r['round_no']} 轮" in r["reason"] for r in doc["rounds"]))

    print("\n[3] 历史版回查与记录接口")
    code, body = call("GET", f"/api/batches/{bid}/cross-checks/versions/3")
    check("v3 尚未核查时按版号回查 -> 404 CROSS_CHECK_NOT_FOUND（明示）",
          code == 404 and body["detail"]["code"] == "CROSS_CHECK_NOT_FOUND"
          and body["detail"]["version"] == 3
          and "version\": 3" in body["detail"]["message"], str(body)[:260])

    code, doc3 = call("POST", f"/api/batches/{bid}/cross-checks", {"version": 3})
    check("POST 指定 version=3 -> 200", code == 200 and doc3["based_version"] == 3,
          f"code={code}")
    rm3 = round_map(doc3)
    check("v3 还原 R2 为补报载荷 [001,002] k1（非换报后 [001] k0）",
          rm3[2]["connected_meter_ids"] == ["DDB-001", "DDB-002"]
          and rm3[2]["reported_non_response_count"] == 1, str(rm3.get(2)))
    check("v3 取值与独立枚举一致：R1[1,2] R2[0,1]，G=8",
          rm3[1]["possible_non_response_counts"] == [1, 2]
          and rm3[2]["possible_non_response_counts"] == [0, 1]
          and doc3["feasible_solution_count"] == 8
          and doc3["reconstruction_matches_snapshot"] is True)

    code, got3 = call("GET", f"/api/batches/{bid}/cross-checks/versions/3")
    check("GET versions/3 回查到刚保存的整份结果（同 check_id）",
          code == 200 and got3["check_id"] == doc3["check_id"]
          and len(got3["rounds"]) == 2, f"code={code}")

    # query 参数形式（无 JSON 体）
    code, doc2 = call("POST", f"/api/batches/{bid}/cross-checks?version=2", body={})
    check("POST ?version=2（query 参数 + 空体）-> 200 所据 v2",
          code == 200 and doc2["based_version"] == 2
          and doc2["version_source"] == "requested"
          and round_map(doc2)[1]["possible_non_response_counts"] == [0, 1, 2, 3],
          f"code={code} {str(doc2)[:160]}")

    code, lst = call("GET", f"/api/batches/{bid}/cross-checks")
    check("记录列表 3 条（v5/v3/v2），倒序且元数据正确",
          code == 200 and [r["based_version"] for r in lst["records"]] == [2, 3, 5]
          and lst["current_version"] == 5,
          str([(r["based_version"], r["check_id"]) for r in lst.get("records", [])]))
    v5_meta = next(r for r in lst["records"] if r["based_version"] == 5)
    check("v5 记录标记 based_version_is_current=true 且计数 1/2",
          v5_meta["based_version_is_current"] is True
          and v5_meta["mutual_verified_count"] == 1
          and v5_meta["needs_base_sheet_count"] == 2)
    v3_meta = next(r for r in lst["records"] if r["based_version"] == 3)
    check("v3 记录标记非现行", v3_meta["based_version_is_current"] is False)

    code, by_id = call("GET", f"/api/batches/{bid}/cross-checks/{doc3['check_id']}")
    check("按 check_id 取整份结果一致",
          code == 200 and by_id["check_id"] == doc3["check_id"]
          and by_id["rounds"] == doc3["rounds"])

    code, cur = call("GET", f"/api/batches/{bid}/cross-checks/current")
    check("/current 仍返回现行 v5 核查",
          code == 200 and cur["based_version"] == 5
          and cur["check_id"] == doc["check_id"])

    code, openapi = call("GET", "/openapi.json")
    paths = list(openapi.get("paths", {}).keys()) if isinstance(openapi, dict) else []
    check("OpenAPI 已注册 5 个 cross-checks 路径",
          code == 200
          and "/api/batches/{batch_id}/cross-checks" in paths
          and "/api/batches/{batch_id}/cross-checks/current" in paths
          and "/api/batches/{batch_id}/cross-checks/versions/{version}" in paths
          and "/api/batches/{batch_id}/cross-checks/{check_id}" in paths,
          f"code={code} paths={[p for p in paths if 'cross' in p]}")

    code, docs = call("GET", "/docs")
    check("Swagger /docs 可访问", code == 200 and isinstance(docs, str) and "swagger" in docs.lower(),
          f"code={code}")
    return bid


def test_concurrent_replace_during_check() -> None:
    print("\n[4] 核查与同批换报并发（真实 HTTP）")
    meters = [f"K{i:02d}" for i in range(1, 21)]
    code, batch = call("POST", "/api/batches",
                       {"name": "crosscheck-http 并发换报", "meter_ids": meters})
    check("20 表并发批建批 -> 201", code == 201, f"code={code}")
    bid = batch["id"]

    # 20 轮一致的随机报告（顺序提交，每轮求解很快）
    import random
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
        assert code == 200, (no, code, body)
    code, cur0 = call("GET", f"/api/batches/{bid}/judgments")
    v_start = cur0["version"]
    check("准备完成：20 轮齐全，当前版本 v21",
          code == 200 and v_start == 21, f"version={v_start}")

    # 换报载荷由同一个隐藏真实状态导出，保证与其余 19 轮合起来仍可行；
    # 接入表缩为 ["K01"]，与准备阶段 R1 的 4..16 只接入表必然不同。
    new_r1_connected = ["K01"]
    new_r1_count = int(hidden & 1)  # K01 对应第 0 位

    check_holder: dict = {}
    replace_holder: dict = {}
    t_check_start = time.time()

    def do_check() -> None:
        check_holder["t0"] = time.time()
        check_holder["code"], check_holder["body"] = call(
            "POST", f"/api/batches/{bid}/cross-checks", {}, timeout=180)
        check_holder["dt"] = time.time() - check_holder["t0"]

    def do_replace() -> None:
        replace_holder["t0"] = time.time()
        replace_holder["code"], replace_holder["body"] = call(
            "POST", f"/api/batches/{bid}/rounds", {
                "round_no": 1,
                "connected_meter_ids": new_r1_connected,
                "non_response_count": new_r1_count,
                "note": "核查并发期间换报 R1",
            }, timeout=180)
        replace_holder["dt"] = time.time() - replace_holder["t0"]

    tc = threading.Thread(target=do_check)
    tr = threading.Thread(target=do_replace)
    tc.start(); tr.start()
    tc.join(timeout=200); tr.join(timeout=200)
    total_dt = time.time() - t_check_start

    check("并发核查 HTTP 200", check_holder.get("code") == 200,
          str(check_holder.get("body"))[:200])
    check("并发换报 HTTP 200 action=replaced",
          replace_holder.get("code") == 200
          and replace_holder.get("body", {}).get("action") == "replaced",
          str(replace_holder.get("body"))[:200])
    check("换报发布唯一新版本 v22",
          replace_holder.get("body", {}).get("judgment_version") == v_start + 1,
          str(replace_holder.get("body", {}).get("judgment_version")))

    doc = check_holder["body"]
    based = doc["based_version"]
    check("核查所据版号是核查开始时的 v21（或极端调度下与换报同版的 v22）",
          based in (v_start, v_start + 1), f"based={based}")
    check("冻结核查的还原快照计数自洽",
          doc["reconstruction_matches_snapshot"] is True,
          f"G={doc['feasible_solution_count']} stored={doc['stored_solution_count']}")

    # 无论交错顺序如何，核查文档里的 R1 载荷必须与所据版本一致
    r1 = round_map(doc)[1]
    if based == v_start:
        # v21 时 R1 是准备阶段的原始随机载荷（接入 4..16 只，不可能是 ["K01"]）
        check("核查基于 v21：冻结文档 R1 为换报前载荷",
              r1["connected_meter_ids"] != new_r1_connected,
              str(r1))
    else:
        check("核查基于 v22：文档 R1 为换报后载荷",
              r1["connected_meter_ids"] == new_r1_connected
              and r1["reported_non_response_count"] == new_r1_count, str(r1))

    code, rounds_body = call("GET", f"/api/batches/{bid}/rounds")
    r1_live = next(r for r in rounds_body["rounds"] if r["round_no"] == 1)
    check("现行轮次已是换报后 R1=['K01'] 且计数与隐藏状态一致，仍为 20 轮",
          r1_live["connected_meter_ids"] == new_r1_connected
          and r1_live["non_response_count"] == new_r1_count
          and len(rounds_body["rounds"]) == 20)

    code, curj = call("GET", f"/api/batches/{bid}/judgments")
    check("现行判定指针为 v22", code == 200 and curj["version"] == v_start + 1)

    code, by_ver = call("GET", f"/api/batches/{bid}/cross-checks/versions/{based}")
    check(f"按所据版 v{based} 可回查该核查记录",
          code == 200 and by_ver["check_id"] == doc["check_id"], f"code={code}")

    code, curcc = call("GET", f"/api/batches/{bid}/cross-checks/current")
    if based == v_start + 1:
        check("若核查落在新版：/current 直接返回该核查",
              code == 200 and curcc["check_id"] == doc["check_id"], f"code={code}")
    else:
        check("核查基于旧版 v21：查现行 v22 核查明示 404",
              code == 404 and curcc["detail"]["code"] == "CROSS_CHECK_NOT_FOUND"
              and curcc["detail"]["version"] == v_start + 1,
              f"code={code} body={str(curcc)[:200]}")
        code, fresh = call("POST", f"/api/batches/{bid}/cross-checks", {})
        check("对现行 v22 补核查 -> 200 且基于 v22",
              code == 200 and fresh["based_version"] == v_start + 1
              and round_map(fresh)[1]["connected_meter_ids"] == new_r1_connected,
              f"code={code}")
        code, curcc2 = call("GET", f"/api/batches/{bid}/cross-checks/current")
        check("补核查后 /current 返回 v22 结果",
              code == 200 and curcc2["based_version"] == v_start + 1, f"code={code}")

    print(f"  并发场景耗时：核查 {check_holder.get('dt', 0):.2f}s，"
          f"换报 {replace_holder.get('dt', 0):.2f}s，总墙钟 {total_dt:.2f}s，"
          f"核查所据版 v{based}")


def main() -> int:
    print(f"目标服务: {BASE}")
    wait_health()
    empty_bid = test_validation_and_missing()
    demo_bid = build_demo_batch()
    print(f"  5 表剧本批: {demo_bid}")
    test_mutual_verification_and_history(demo_bid)
    test_concurrent_replace_during_check()
    # 顺带验证先建的空批在核查后 current 可取（已在 [1] 内断言）
    print(f"\n===== crosscheck_http 结果: PASS={PASS} FAIL={FAIL} =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
