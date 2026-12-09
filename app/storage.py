"""崩溃安全的文件存储层。

数据卷布局（data_dir，默认 /data）：

data/
├── current/                 已发布（现用）曲线库，查询只认这里
│   ├── published.json       当前指针：版本号、快照文件名、内容哈希
│   └── snapshots/
│       └── v000003.json     不可变完整快照
├── segments/                已确认接收的 WAL 备份段
│   ├── v000005.json
│   └── conflicts/           同版内容冲突的另一份（不覆盖已接收段）
│       └── v000005-<hash前缀>.json
├── recovery/                恢复会话
│   ├── active.json          当前（唯一）恢复会话状态
│   └── <recovery_id>/
│       ├── state.json       该会话状态（与 active 互为冗余，强停后对账用）
│       └── staging.json     从现用版接续套用的暂存库（查询不可见）
├── events.log               追加式事件审计日志
└── uploads-tmp/             上传落地临时目录（写完 fsync 再原子改名）

所有写操作顺序：写临时文件 -> fsync -> rename -> fsync 父目录，
保证强停重启后「已确认接收/已确认发布」的数据仍然有效。
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from .models import library_hash


class Storage:
    def __init__(self, data_dir: str):
        self.data_dir = os.path.abspath(data_dir)
        self.current_dir = os.path.join(self.data_dir, "current")
        self.snapshots_dir = os.path.join(self.current_dir, "snapshots")
        self.segments_dir = os.path.join(self.data_dir, "segments")
        self.conflicts_dir = os.path.join(self.segments_dir, "conflicts")
        self.recovery_dir = os.path.join(self.data_dir, "recovery")
        self.tmp_dir = os.path.join(self.data_dir, "uploads-tmp")
        self.published_path = os.path.join(self.current_dir, "published.json")
        self.active_recovery_path = os.path.join(self.recovery_dir, "active.json")
        self.events_path = os.path.join(self.data_dir, "events.log")
        for directory in (
            self.data_dir,
            self.current_dir,
            self.snapshots_dir,
            self.segments_dir,
            self.conflicts_dir,
            self.recovery_dir,
            self.tmp_dir,
        ):
            os.makedirs(directory, exist_ok=True)

    # ---------- 基础原子 IO ----------

    def _atomic_write(self, target_path: str, obj: Any) -> None:
        """temp 文件 + fsync + 原子 rename + 父目录 fsync。"""
        target_path = os.path.abspath(target_path)
        parent = os.path.dirname(target_path)
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=self.tmp_dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(obj, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target_path)
            self._fsync_dir(parent)
        except BaseException:
            # 出错时清理临时文件，避免残留
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def _fsync_dir(path: str) -> None:
        try:
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            # 个别文件系统不支持目录 fsync，语义上已尽力而为
            pass

    def read_json(self, path: str) -> Any:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)

    def append_event(self, event: str, payload: dict[str, Any]) -> None:
        """追加一条审计事件并 fsync，强停后日志不丢整行（单行 JSON）。"""
        record = {"event": event, **payload}
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with open(self.events_path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        # 追加模式下新建文件也需要目录 fsync
        self._fsync_dir(self.data_dir)

    def read_events(self, limit: int = 100) -> list[dict[str, Any]]:
        if not os.path.exists(self.events_path):
            return []
        with open(self.events_path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
        events = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                # 强停可能造成末尾半行，跳过即可
                continue
        return events

    # ---------- 已发布曲线库 ----------

    def init_published(self, seed_library: dict[str, Any], seed_version: int = 0) -> dict[str, Any]:
        """首次启动时写入种子旧库；已存在则原样返回。"""
        if os.path.exists(self.published_path):
            return self.read_published()
        record = self._write_snapshot(seed_library, seed_version)
        self._atomic_write(self.published_path, record)
        self.append_event(
            "published.seed",
            {"version": seed_version, "snapshot": record["snapshot"], "library_hash": record["library_hash"]},
        )
        return record

    def _write_snapshot(self, library: dict[str, Any], version: int) -> dict[str, Any]:
        snapshot_name = f"v{version:06d}.json"
        snapshot_path = os.path.join(self.snapshots_dir, snapshot_name)
        record = {
            "version": version,
            "snapshot": snapshot_name,
            "library_hash": library_hash(library),
        }
        if not os.path.exists(snapshot_path):
            # 快照不可变：同名已存在时内容必然一致（哈希校验在发布时做）
            self._atomic_write(snapshot_path, library)
        return record

    def read_published(self) -> dict[str, Any]:
        return self.read_json(self.published_path)

    def load_published_library(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """返回 (完整曲线库, 发布指针记录)。"""
        pointer = self.read_published()
        library = self.read_json(os.path.join(self.snapshots_dir, pointer["snapshot"]))
        if library_hash(library) != pointer["library_hash"]:
            raise RuntimeError(f"已发布快照 {pointer['snapshot']} 哈希校验失败，数据可能损坏")
        return library, pointer

    def publish_snapshot(self, library: dict[str, Any], version: int) -> dict[str, Any]:
        """写新快照并原子替换发布指针；替换前旧指针与旧库始终可查。"""
        record = self._write_snapshot(library, version)
        if library_hash(library) != record["library_hash"]:
            raise RuntimeError("发布前哈希校验失败")
        self._atomic_write(self.published_path, record)
        self.append_event(
            "published.switched",
            {"version": version, "snapshot": record["snapshot"], "library_hash": record["library_hash"]},
        )
        return record

    # ---------- WAL 备份段 ----------

    @staticmethod
    def segment_filename(version: int) -> str:
        return f"v{version:06d}.json"

    def segment_path(self, version: int) -> str:
        return os.path.join(self.segments_dir, self.segment_filename(version))

    def conflict_path(self, version: int, content_hash: str) -> str:
        return os.path.join(self.conflicts_dir, f"v{version:06d}-{content_hash[:12]}.json")

    def save_segment(self, record: dict[str, Any]) -> str:
        """落盘备份段。

        返回：
          accepted —— 新版号，首次接收
          duplicate —— 同版同内容，幂等确认
          conflict  —— 同版内容冲突，另一份存入 conflicts/，原段不动
        """
        version = record["version"]
        target = self.segment_path(version)
        if not os.path.exists(target):
            self._atomic_write(target, record)
            self.append_event(
                "segment.accepted",
                {"version": version, "content_hash": record["content_hash"], "producer": record["producer"]},
            )
            return "accepted"

        existing = self.read_json(target)
        if existing.get("content_hash") == record["content_hash"]:
            self.append_event(
                "segment.duplicate",
                {"version": version, "content_hash": record["content_hash"]},
            )
            return "duplicate"

        conflict_file = self.conflict_path(version, record["content_hash"])
        if not os.path.exists(conflict_file):
            self._atomic_write(conflict_file, record)
        self.append_event(
            "segment.conflict",
            {
                "version": version,
                "accepted_hash": existing.get("content_hash"),
                "incoming_hash": record["content_hash"],
                "conflict_file": os.path.basename(conflict_file),
            },
        )
        return "conflict"

    def load_segment(self, version: int) -> dict[str, Any] | None:
        path = self.segment_path(version)
        if not os.path.exists(path):
            return None
        return self.read_json(path)

    def list_versions(self) -> list[int]:
        versions = []
        for name in os.listdir(self.segments_dir):
            if name.startswith("v") and name.endswith(".json"):
                try:
                    versions.append(int(name[1:-5]))
                except ValueError:
                    continue
        return sorted(versions)

    def list_conflicts(self) -> list[dict[str, Any]]:
        result = []
        if not os.path.isdir(self.conflicts_dir):
            return result
        for name in sorted(os.listdir(self.conflicts_dir)):
            if not name.endswith(".json"):
                continue
            try:
                record = self.read_json(os.path.join(self.conflicts_dir, name))
            except (OSError, json.JSONDecodeError):
                continue
            result.append(
                {
                    "version": record["version"],
                    "content_hash": record["content_hash"],
                    "producer": record.get("producer"),
                    "file": name,
                }
            )
        return result

    # ---------- 恢复会话 ----------

    def recovery_session_dir(self, recovery_id: str) -> str:
        path = os.path.join(self.recovery_dir, recovery_id)
        os.makedirs(path, exist_ok=True)
        return path

    def session_state_path(self, recovery_id: str) -> str:
        return os.path.join(self.recovery_session_dir(recovery_id), "state.json")

    def staging_path(self, recovery_id: str) -> str:
        return os.path.join(self.recovery_session_dir(recovery_id), "staging.json")

    def write_recovery_state(self, state: dict[str, Any]) -> None:
        recovery_id = state["recovery_id"]
        # 先写会话私有状态，再更新 active 指针，保证两份状态都可用于重启对账
        self._atomic_write(self.session_state_path(recovery_id), state)
        self._atomic_write(self.active_recovery_path, state)

    def clear_active_recovery(self, state: dict[str, Any]) -> None:
        """会话终结时保留会话目录与状态（便于追溯），仅摘除 active 指针。"""
        if os.path.exists(self.active_recovery_path):
            os.unlink(self.active_recovery_path)
            self._fsync_dir(self.recovery_dir)

    def read_active_recovery(self) -> dict[str, Any] | None:
        if not os.path.exists(self.active_recovery_path):
            return None
        return self.read_json(self.active_recovery_path)

    def read_session_state(self, recovery_id: str) -> dict[str, Any] | None:
        path = self.session_state_path(recovery_id)
        if not os.path.exists(path):
            return None
        return self.read_json(path)

    def write_staging(self, recovery_id: str, library: dict[str, Any]) -> None:
        self._atomic_write(self.staging_path(recovery_id), library)

    def read_staging(self, recovery_id: str) -> dict[str, Any] | None:
        path = self.staging_path(recovery_id)
        if not os.path.exists(path):
            return None
        return self.read_json(path)

    def remove_staging(self, recovery_id: str) -> None:
        path = self.staging_path(recovery_id)
        if os.path.exists(path):
            os.unlink(path)
            self._fsync_dir(self.recovery_session_dir(recovery_id))
