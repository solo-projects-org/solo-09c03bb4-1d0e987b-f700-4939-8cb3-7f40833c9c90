#!/usr/bin/env python3
"""demo.sh 的辅助小工具（仅用标准库）。

子命令：
  get <dotted.path>      从 stdin 的 JSON 中取值，如 get id / get summary.pending_single_test
  table <response.json>  把提交/判定响应打印成质检员可读的判定表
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
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
