"""运行配置。

数据库路径可用环境变量 REVIEW_DB_PATH 覆盖；
Docker Compose 中固定为 /data/review.db 并挂载 ./data 卷。
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

MAX_METERS = 20
MAX_ROUND_NO = 1_000_000
MAX_METER_ID_LEN = 64
MAX_NAME_LEN = 100
MAX_NOTE_LEN = 500

DB_PATH = Path(os.environ.get("REVIEW_DB_PATH", str(BASE_DIR / "data" / "review.db")))

# 提交并发冲突时的乐观重试次数（每次重试都基于最新已生效报告重新求解）
PUBLISH_MAX_ATTEMPTS = 8
