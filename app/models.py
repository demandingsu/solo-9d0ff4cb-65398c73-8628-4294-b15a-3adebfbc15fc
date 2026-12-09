"""WAL 备份段的数据模型、校验与曲线库套用规则（纯函数，不做 IO）。

备份段 JSON 示例：
{
  "version": 5,                       // 连续递增的版号，>=1 的整数
  "producer": "disk-A",               // 来源移动盘标识，可选
  "ops": [
    {"type": "replace", "probe_id": "P-101", "curve": {"curve_id": "C-77", "points": [...]}},
    {"type": "remove",  "probe_id": "P-202"}
  ]
}

每一段只记录少数探头曲线的「替换」与「撤下」，套用到上一版完整曲线库上得到新版。
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

REPLACE = "replace"
REMOVE = "remove"
VALID_OP_TYPES = (REPLACE, REMOVE)


def canonical_hash(version: int, ops: list[dict[str, Any]]) -> str:
    """对规范化后的段内容计算 sha256，用于同版内容冲突判定。

    传输字段（producer、上传时间等）不参与哈希，只比较版号与操作序列本身。
    """
    payload = json.dumps(
        {"version": version, "ops": ops},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def library_hash(library: dict[str, Any]) -> str:
    """完整曲线库的内容哈希，用于发布前校验与快照对账。"""
    payload = json.dumps(library, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_segment(doc: Any) -> dict[str, Any]:
    """校验上传的备份段，返回带 content_hash 的规范化记录。

    校验失败抛 ValueError，HTTP 层映射为 400。
    """
    if not isinstance(doc, dict):
        raise ValueError("备份内容必须是 JSON 对象")

    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("字段 version 必须是 >= 1 的整数")

    ops = doc.get("ops")
    if not isinstance(ops, list) or not ops:
        raise ValueError("字段 ops 必须是非空数组，每版至少包含一条探头变更")

    normalized_ops: list[dict[str, Any]] = []
    for index, op in enumerate(ops):
        if not isinstance(op, dict):
            raise ValueError(f"ops[{index}] 必须是 JSON 对象")
        op_type = op.get("type")
        if op_type not in VALID_OP_TYPES:
            raise ValueError(f"ops[{index}].type 只能是 replace 或 remove")
        probe_id = op.get("probe_id")
        if not isinstance(probe_id, str) or not probe_id.strip():
            raise ValueError(f"ops[{index}].probe_id 必须是非空字符串")
        probe_id = probe_id.strip()

        if op_type == REPLACE:
            curve = op.get("curve")
            if not isinstance(curve, dict) or not curve:
                raise ValueError(f"ops[{index}] 为 replace 时，curve 必须是非空对象")
            curve_id = curve.get("curve_id")
            if not isinstance(curve_id, str) or not curve_id.strip():
                raise ValueError(f"ops[{index}].curve.curve_id 必须是非空字符串")
            normalized_ops.append(
                {
                    "type": REPLACE,
                    "probe_id": probe_id,
                    "curve": copy.deepcopy(curve),
                }
            )
        else:
            normalized_ops.append({"type": REMOVE, "probe_id": probe_id})

    producer = doc.get("producer", "unknown")
    if not isinstance(producer, str):
        producer = str(producer)

    return {
        "version": version,
        "producer": producer[:64],
        "ops": normalized_ops,
        "content_hash": canonical_hash(version, normalized_ops),
    }


def apply_ops(library: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    """把一段 WAL 操作套用到完整曲线库上，返回新的库（不修改入参）。"""
    result = copy.deepcopy(library)
    for op in ops:
        if op["type"] == REPLACE:
            result[op["probe_id"]] = copy.deepcopy(op["curve"])
        elif op["type"] == REMOVE:
            result.pop(op["probe_id"], None)
    return result
