#!/usr/bin/env python3
"""HTTP 端到端自测：对已启动的服务发真实请求（标准库 urllib）。

先启动服务（docker compose up -d --build 或 ./scripts/run_local.sh），然后：
    python3 tests/self_test.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

覆盖：入参校验、补报/换报演绎、历史版本、无解 409 退回且旧判定不变、
重算、删除轮次，以及同批 6 笔并发提交的版本唯一性与最终一致性。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.solver import solve  # noqa: E402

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


def call(method: str, path: str, body=None, timeout: float = 60.0):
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
                return resp.status, raw  # 如 /docs 的 HTML
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return exc.code, payload


def wait_health(timeout_s: float = 30.0) -> None:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        try:
            code, body = call("GET", "/health", timeout=5)
            if code == 200 and body.get("status") == "ok":
                print(f"  服务已就绪: {body}")
                return
            last = (code, body)
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.5)
    raise RuntimeError(f"服务在 {timeout_s}s 内未就绪: {last!r}")


def statuses(view: dict) -> dict[str, str]:
    return {j["meter_id"]: j["status"] for j in view["judgments"]}


def test_validation() -> str:
    print("\n[1] 入参校验")
    code, _ = call("POST", "/api/batches", {"name": "too-many", "meter_ids": [f"M{i:02d}" for i in range(21)]})
    check("建批 21 个表号 -> 422", code == 422, f"code={code}")

    code, _ = call("POST", "/api/batches", {"meter_ids": ["A", "A"]})
    check("重复表号 -> 422", code == 422, f"code={code}")

    code, _ = call("POST", "/api/batches", {"meter_ids": []})
    check("空表号清单 -> 422", code == 422, f"code={code}")

    code, _ = call("POST", "/api/batches", {"meter_ids": ["  "]})
    check("空白表号 -> 422", code == 422, f"code={code}")
    return "validation-done"


def test_deduction_and_rollback() -> None:
    print("\n[2] 补报 / 换报演绎 + 无解退回")
    meters = ["DDB-001", "DDB-002", "DDB-003", "DDB-004", "DDB-005"]
    code, batch = call("POST", "/api/batches", {"name": "self-test 演绎批", "meter_ids": meters})
    check("建批 -> 201", code == 201, f"code={code} body={batch}")
    bid = batch["id"]
    check("建批即有 v1 判定且 5 只全待单测",
          batch["judgments"]["version"] == 1
          and batch["judgments"]["summary"]["pending_single_test"] == 5,
          str(batch.get("judgments", {}).get("summary")))

    def submit(no, connected, count, note=""):
        return call("POST", f"/api/batches/{bid}/rounds", {
            "round_no": no,
            "connected_meter_ids": connected,
            "non_response_count": count,
            "note": note,
        })

    code, r1 = submit(1, meters[:3], 1, "R1")
    check("补报 R1 -> 200 action=added v2",
          code == 200 and r1["action"] == "added" and r1["judgment_version"] == 2,
          f"code={code} body={str(r1)[:200]}")
    check("R1 后涉及的 3 只均无法确定",
          all(statuses(r1)[m] == "pending_single_test" for m in meters[:3])
          and all(statuses(r1)[m] == "pending_single_test" for m in meters[3:]))

    code, r2 = submit(2, meters[:2], 1, "R2")
    check("补报 R2 -> v3", code == 200 and r2["judgment_version"] == 3, f"code={code}")
    st = statuses(r2)
    check("R1+R2 推出 DDB-003 确认应答", st["DDB-003"] == "responded", str(st))
    check("DDB-001/002 仍待单测",
          st["DDB-001"] == "pending_single_test" and st["DDB-002"] == "pending_single_test",
          str(st))

    code, r2rep = submit(2, ["DDB-001"], 0, "换报 R2")
    check("同号再报 -> action=replaced v4",
          code == 200 and r2rep["action"] == "replaced" and r2rep["judgment_version"] == 4,
          f"code={code} body={str(r2rep)[:200]}")
    st = statuses(r2rep)
    check("换报后 DDB-001 确认应答", st["DDB-001"] == "responded", str(st))
    check("换报使 DDB-003 回到待单测（坏表在 002/003 之间）",
          st["DDB-003"] == "pending_single_test" and st["DDB-002"] == "pending_single_test",
          str(st))

    code, r3 = submit(3, ["DDB-002"], 1, "R3")
    check("补报 R3 -> v5", code == 200 and r3["judgment_version"] == 5, f"code={code}")
    expected = {
        "DDB-001": "responded",
        "DDB-002": "non_responded",
        "DDB-003": "responded",
        "DDB-004": "pending_single_test",
        "DDB-005": "pending_single_test",
    }
    check("最终判定与演绎完全一致", statuses(r3) == expected,
          f"got={statuses(r3)} expected={expected}")
    check("汇总计数正确",
          r3["summary"] == {"responded": 2, "non_responded": 1, "pending_single_test": 2},
          str(r3["summary"]))

    code, hist = call("GET", f"/api/batches/{bid}/judgments?version=3")
    check("历史版本 v3 可查且 is_current=false",
          code == 200 and hist["version"] == 3 and hist["is_current"] is False, f"code={code}")
    code, cur = call("GET", f"/api/batches/{bid}/judgments")
    check("缺省查询取最近生效 v5", code == 200 and cur["version"] == 5 and cur["is_current"] is True)

    code, vers = call("GET", f"/api/batches/{bid}/judgment-versions")
    check("版本链为 1..5", code == 200 and [v["version"] for v in vers["versions"]] == [1, 2, 3, 4, 5],
          str(vers)[:200])

    code, rh = call("GET", f"/api/batches/{bid}/rounds/history")
    actions = [(h["action"], h["round_no"]) for h in rh.get("history", [])]
    check("轮次流水含 R1 补报、R2 补报与换报",
          code == 200 and ("added", 1) in actions and ("added", 2) in actions
          and ("replaced", 2) in actions, str(actions))

    # 无解退回
    before = call("GET", f"/api/batches/{bid}/judgments")[1]
    rounds_before = call("GET", f"/api/batches/{bid}/rounds")[1]["rounds"]
    code, bad = submit(4, ["DDB-001", "DDB-002"], 2, "矛盾")
    check("矛盾提交 -> 409", code == 409, f"code={code} body={str(bad)[:300]}")
    check("错误码 NO_SOLUTION",
          isinstance(bad, dict) and bad.get("detail", {}).get("code") == "NO_SOLUTION",
          str(bad)[:300])

    after = call("GET", f"/api/batches/{bid}/judgments")[1]
    rounds_after = call("GET", f"/api/batches/{bid}/rounds")[1]["rounds"]
    check("退回后判定仍为 v5", after["version"] == 5 == before["version"])
    check("退回后判定内容不变", statuses(after) == expected)
    check("退回后轮次仍为 [1,2,3]", [r["round_no"] for r in rounds_after] == [1, 2, 3])
    check("退回后轮次内容不变", rounds_after == rounds_before)

    code, _ = submit(5, ["DDB-001"], 2)
    check("计数大于接入数 -> 422", code == 422, f"code={code}")
    code, _ = submit(5, ["DDB-999"], 0)
    check("接入批外表号 -> 422", code == 422, f"code={code}")
    code, _ = call("GET", "/api/batches/batch_does_not_exist/judgments")
    check("未知批次 -> 404", code == 404, f"code={code}")

    code, rc = call("POST", f"/api/batches/{bid}/recompute")
    check("recompute 发布 v6 且结论一致",
          code == 200 and rc["judgment_version"] == 6 and statuses(rc) == expected,
          f"code={code} {str(rc)[:200]}")

    code, dl = call("DELETE", f"/api/batches/{bid}/rounds/3")
    check("删除 R3 -> 200 action=deleted v7",
          code == 200 and dl["action"] == "deleted" and dl["judgment_version"] == 7,
          f"code={code} {str(dl)[:200]}")
    check("删除 R3 后 M2/M3 重回待单测",
          statuses(dl) == {
              "DDB-001": "responded",
              "DDB-002": "pending_single_test",
              "DDB-003": "pending_single_test",
              "DDB-004": "pending_single_test",
              "DDB-005": "pending_single_test",
          }, str(statuses(dl)))
    code, rh2 = call("GET", f"/api/batches/{bid}/rounds/history")
    actions2 = [(h["action"], h["round_no"]) for h in rh2.get("history", [])]
    check("删除流水记录 deleted R3，且被退回的 R4 无流水",
          code == 200 and ("deleted", 3) in actions2 and (4, 4) not in actions2, str(actions2))

    code, docs = call("GET", "/docs")
    check("Swagger /docs 可访问", code == 200, f"code={code}")


def test_concurrency_burst() -> None:
    print("\n[3] 同批 6 笔并发提交（不同轮次）")
    meters = [f"CM{i:02d}" for i in range(1, 21)]
    code, batch = call("POST", "/api/batches", {"name": "concurrency-burst", "meter_ids": meters})
    check("并发批建批 -> 201", code == 201, f"code={code}")
    cid = batch["id"]

    results: list = [None] * 6
    reader_versions: list[int] = []
    reader_errors: list[str] = []
    stop_reader = threading.Event()

    def reader() -> None:
        while not stop_reader.is_set():
            try:
                code, body = call("GET", f"/api/batches/{cid}/judgments", timeout=10)
                if code == 200:
                    reader_versions.append(body["version"])
            except Exception as exc:  # noqa: BLE001
                reader_errors.append(repr(exc))
            time.sleep(0.02)

    rt = threading.Thread(target=reader, daemon=True)
    rt.start()

    def worker(idx: int) -> None:
        no = idx + 1
        body = {
            "round_no": no,
            "connected_meter_ids": [f"CM{n:02d}" for n in range(1, 11)],  # CM01..CM10
            "non_response_count": 2,
            "note": f"并发轮次 {no}",
        }
        try:
            results[idx] = call("POST", f"/api/batches/{cid}/rounds", body, timeout=120)
        except Exception as exc:  # noqa: BLE001
            results[idx] = ("EXC", repr(exc))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=180)
    elapsed = time.time() - t0
    stop_reader.set()
    rt.join(timeout=10)

    codes = [r[0] if r else None for r in results]
    check("6 笔并发提交全部成功", all(c == 200 for c in codes), f"codes={codes}")
    published = sorted(r[1]["judgment_version"] for r in results if r and r[0] == 200)
    check("每笔恰好发布一个唯一版本 2..7", published == [2, 3, 4, 5, 6, 7], str(published))

    code, rounds_body = call("GET", f"/api/batches/{cid}/rounds")
    rnos = sorted(r["round_no"] for r in rounds_body["rounds"])
    check("并发结束后 6 轮齐全且无重复", rnos == [1, 2, 3, 4, 5, 6], str(rnos))

    code, cur = call("GET", f"/api/batches/{cid}/judgments")
    check("查询取最近生效判定 v7", code == 200 and cur["version"] == 7,
          f"code={code} version={cur.get('version') if isinstance(cur, dict) else cur}")

    expected = solve(meters, rounds_body["rounds"])
    exp_map = {v.meter_id: v.status for v in expected.verdicts}
    got_map = statuses(cur) if isinstance(cur, dict) else {}
    check("最终判定与独立枚举求解完全一致", got_map == exp_map,
          f"got={got_map} exp={exp_map}")
    check("并发期间轮询查询均成功且版本合法",
          not reader_errors and reader_versions and all(1 <= v <= 7 for v in reader_versions),
          f"errors={reader_errors[:2]} versions={sorted(set(reader_versions))}")
    print(f"  并发突发耗时 {elapsed:.2f}s；轮询期间读到的判定版本集合: {sorted(set(reader_versions))}")


def main() -> int:
    print(f"目标服务: {BASE}")
    wait_health()
    test_validation()
    test_deduction_and_rollback()
    test_concurrency_burst()
    print(f"\n===== self_test 结果: PASS={PASS} FAIL={FAIL} =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
