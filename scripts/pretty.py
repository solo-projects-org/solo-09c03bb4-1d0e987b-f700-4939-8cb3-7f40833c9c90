#!/usr/bin/env python3
"""demo.sh 的辅助小工具（仅用标准库）。

子命令：
  get <dotted.path>      从 stdin 的 JSON 中取值，如 get id / get summary.pending_single_test
  table <response.json>  把提交/判定响应打印成质检员可读的判定表
  cross <check.json>     把整批互证核查结果打印成逐轮取值/结论表
"""

from __future__ import annotations

import json
import sys


def json_get(path: str) -> None:
    data = json.load(sys.stdin)
    for part in path.split("."):
        if part.isdigit():
            data = data[int(part)]
        else:
            data = data[part]
    if isinstance(data, (dict, list)):
        print(json.dumps(data, ensure_ascii=False))
    else:
        print(data)


def print_table(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)

    version = data.get("judgment_version", data.get("version"))
    trigger = data.get("trigger", "round_submit")
    print(
        f"  判定版本 v{version} | 触发={trigger} | "
        f"满足各轮计数的情形数={data.get('solution_count')} | "
        f"汇总={json.dumps(data.get('summary'), ensure_ascii=False)}"
    )
    print(f"  {'表号':<12}{'判定':<6}{'状态码':<26}说明")
    for item in data.get("judgments", []):
        print(
            f"  {item['meter_id']:<12}{item['status_label']:<6}"
            f"{item['status']:<26}{item['reason']}"
        )


def print_cross_table(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)

    print(
        f"  整批核查 | 所据判定版 v{data.get('based_version')} "
        f"({data.get('version_source')}) | 轮数={data.get('round_count')} "
        f"扫描状态={data.get('states_scanned')} | "
        f"全可行情形={data.get('feasible_solution_count')} | "
        f"引擎耗时={data.get('elapsed_ms')}ms"
    )
    summary = data.get("summary", {})
    print(
        f"  汇总：互证通过 {summary.get('mutual_verified')} 轮，"
        f"需查底单 {summary.get('needs_base_sheet')} 轮；"
        f"互证轮号={data.get('passed_round_numbers')}，"
        f"需查轮号={data.get('needs_base_sheet_round_numbers')}"
    )
    print(f"  {'轮号':<6}{'结论':<10}{'原报数':<7}{'其余轮允许的取值':<22}{'排除集状态数':<12}接入表")
    for r in data.get("rounds", []):
        possible = "[" + ", ".join(str(v) for v in r.get("possible_non_response_counts", [])) + "]"
        connected = ",".join(r.get("connected_meter_ids", []))
        print(
            f"  R{r['round_no']:<5}{r['status_label']:<10}"
            f"{r['reported_non_response_count']:<7}{possible:<22}"
            f"{r.get('leave_one_out_state_count', ''):<12}{connected}"
        )
        print(f"        理由：{r.get('reason', '')}")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd == "get":
        if len(sys.argv) < 3:
            print("usage: pretty.py get <path>", file=sys.stderr)
            return 2
        json_get(sys.argv[2])
    elif cmd == "table":
        if len(sys.argv) < 3:
            print("usage: pretty.py table <json-file>", file=sys.stderr)
            return 2
        print_table(sys.argv[2])
    elif cmd == "cross":
        if len(sys.argv) < 3:
            print("usage: pretty.py cross <cross-check.json>", file=sys.stderr)
            return 2
        print_cross_table(sys.argv[2])
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
