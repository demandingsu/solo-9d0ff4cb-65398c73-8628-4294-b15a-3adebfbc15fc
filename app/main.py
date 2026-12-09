#!/usr/bin/env python3
"""恢复台入口。

支持两种启动方式：
  python -m app.main          （常规）
  python -I app/main.py       （隔离模式：脚本目录会进 sys.path[0]，
                                且忽略数据目录里可能被植入的同名模块）
"""

from __future__ import annotations

import argparse
import os
import sys

# 以脚本绝对路径启动（python -I app/main.py）时，把项目根目录补进 sys.path
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.server import serve  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="备用检定台旧版曲线库 WAL 恢复台")
    parser.add_argument("--host", default=os.environ.get("RECOVERY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RECOVERY_PORT", "8080")))
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("RECOVERY_DATA_DIR", "/data"),
        help="持久化数据目录（Docker 卷挂载点）",
    )
    parser.add_argument(
        "--pacing",
        type=float,
        default=float(os.environ.get("RECOVERY_PACING", "0")),
        help="每套用一版后的停顿秒数，便于本地观察暂停/继续",
    )
    parser.add_argument(
        "--seed",
        default=os.environ.get("RECOVERY_SEED"),
        help="装回的旧版曲线库种子 JSON（含 version 与 library 字段），仅首次启动生效",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    serve(
        data_dir=args.data_dir,
        host=args.host,
        port=args.port,
        pacing_seconds=args.pacing,
        seed_path=args.seed,
    )


if __name__ == "__main__":
    main()
