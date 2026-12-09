#!/usr/bin/env python3
"""生成本地演示样例：装回的旧库种子 + 散落在三块移动盘里的 WAL 备份。

输出目录（默认 samples/generated/）：
  seed_library.json          装回恢复台的旧版完整曲线库（v0）
  disk-A/v000001.json ...    移动盘 A 的备份
  disk-B/v000004.json ...    移动盘 B 的备份
  disk-C/v000006.json        移动盘 C 的备份（与 disk-B 的 v6 同版不同内容，制造冲突）

每个备份段只含少数探头的 replace/remove，版号连续，上传顺序可任意打乱。
纯标准库实现：python3 -I samples/generate_samples.py
"""

from __future__ import annotations

import argparse
import json
import os


def curve(cid: str, kind: str, base: float) -> dict:
    return {
        "curve_id": cid,
        "kind": kind,
        "sampling": "1Hz",
        "points": [[0, base], [1, base + 0.5], [2, base + 1.0]],
    }


def write(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(doc, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main(out_dir: str) -> None:
    # ---- 装回的旧版完整曲线库（现用版 v0）----
    seed_library = {
        "P-101": curve("seed-C-101", "temperature", 20.0),
        "P-102": curve("seed-C-102", "pressure", 1.0),
        "P-103": curve("seed-C-103", "flow", 5.0),
        "P-104": curve("seed-C-104", "vibration", 0.2),
        "P-105": curve("seed-C-105", "humidity", 40.0),
    }
    write(os.path.join(out_dir, "seed_library.json"), {"version": 0, "library": seed_library})

    def seg(version: int, producer: str, ops: list[dict]) -> dict:
        return {"version": version, "producer": producer, "ops": ops}

    def replace(probe: str, cid: str, kind: str, base: float) -> dict:
        return {"type": "replace", "probe_id": probe, "curve": curve(cid, kind, base)}

    def remove(probe: str) -> dict:
        return {"type": "remove", "probe_id": probe}

    # ---- 三块移动盘上的备份（版号 1..6 连续，盘中分布是乱的）----
    write(os.path.join(out_dir, "disk-A", "v000002.json"),
          seg(2, "disk-A", [replace("P-102", "C-102-v2", "pressure", 1.3)]))
    write(os.path.join(out_dir, "disk-A", "v000001.json"),
          seg(1, "disk-A", [replace("P-101", "C-101-v1", "temperature", 21.0), remove("P-105")]))
    write(os.path.join(out_dir, "disk-A", "v000003.json"),
          seg(3, "disk-A", [replace("P-103", "C-103-v3", "flow", 6.2), remove("P-104")]))

    write(os.path.join(out_dir, "disk-B", "v000005.json"),
          seg(5, "disk-B", [replace("P-104", "C-104-v5", "vibration", 0.8), remove("P-103")]))
    write(os.path.join(out_dir, "disk-B", "v000004.json"),
          seg(4, "disk-B", [replace("P-101", "C-101-v4", "temperature", 24.0)]))
    # disk-B 上的 v6：替换 P-102
    write(os.path.join(out_dir, "disk-B", "v000006.json"),
          seg(6, "disk-B", [replace("P-102", "C-102-v6", "pressure", 2.0)]))

    # disk-C 上也有一份 v6，但探头曲线内容不同 —— 同版内容冲突
    write(os.path.join(out_dir, "disk-C", "v000006.json"),
          seg(6, "disk-C", [replace("P-102", "C-102-v6-ALT", "pressure", 9.9)]))

    print(f"样例已生成到 {os.path.abspath(out_dir)}")
    print("  seed_library.json      旧库种子（v0，5 个探头）")
    print("  disk-A/                v1、v2、v3")
    print("  disk-B/                v4、v5、v6")
    print("  disk-C/                v6（与 disk-B 同版冲突）")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成恢复台本地演示样例")
    parser.add_argument("--out", default=os.path.join(os.path.dirname(__file__), "generated"))
    args = parser.parse_args()
    main(args.out)
