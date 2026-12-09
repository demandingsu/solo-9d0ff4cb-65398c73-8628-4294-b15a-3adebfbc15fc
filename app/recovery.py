"""恢复状态机与后台套用线程。

状态流转：

    create ─► RUNNING ──pause──► PAUSED ──resume──► RUNNING
                │                    │
                └──── 缺版/冲突/取消 ────┴──► ABORTED（暂存清除，现用库不受影响）
                │
             全部套用完成 ─► READY ──publish──► PUBLISHED（指针原子切换，查询转目标库）
                                     └─冲突/取消─► ABORTED

关键约定：
- 同一时刻只允许一个未终结的恢复会话；
- 每套用一版即落盘暂存并推进检查点，强停重启后从检查点续跑；
- 暂存库对查询接口不可见，只有 publish 后才能被查到；
- 上传路径发现「恢复所需版本」出现同版冲突时，直接退回整次恢复。
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

from .models import apply_ops, library_hash
from .storage import Storage

# 状态常量
PENDING = "PENDING"
RUNNING = "RUNNING"
PAUSED = "PAUSED"
READY = "READY"
ABORTED = "ABORTED"
PUBLISHED = "PUBLISHED"

ACTIVE_STATUSES = (PENDING, RUNNING, PAUSED, READY)
TERMINAL_STATUSES = (ABORTED, PUBLISHED)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class RecoveryManager:
    def __init__(self, storage: Storage, pacing_seconds: float = 0.0):
        self.storage = storage
        self.pacing_seconds = max(0.0, pacing_seconds)
        self.lock = threading.RLock()
        # recovery_id -> 线程控制对象（进程内有效，重启后由 reconcile 重建）
        self._controls: dict[str, dict[str, Any]] = {}

    # ---------- 启动对账 ----------

    def reconcile_on_startup(self) -> None:
        """强停重启后的状态对账。"""
        state = self.storage.read_active_recovery()
        if state is None:
            return
        status = state["status"]

        if status in TERMINAL_STATUSES:
            # 正常情况下终结时已摘指针，这里只是兜底清理
            self.storage.clear_active_recovery(state)
            return

        if status == READY:
            # 等待人工发布的恢复：暂存仍在就保持 READY，否则只能退回
            if self.storage.read_staging(state["recovery_id"]) is None:
                self._finalize_abort(state, "重启后暂存库丢失，无法发布")
            return

        # PENDING / RUNNING / PAUSED：从检查点续跑
        recovery_id = state["recovery_id"]
        if self.storage.read_staging(recovery_id) is None:
            # 暂存没来得及落盘：从现用库重新开始
            library, _ = self.storage.load_published_library()
            self.storage.write_staging(recovery_id, library)
            state["last_applied_version"] = state["from_version"]
        state["status"] = RUNNING
        state["abort_reason"] = None
        state["updated_at"] = _now()
        self.storage.write_recovery_state(state)
        self.storage.append_event(
            "recovery.resumed_after_restart",
            {"recovery_id": recovery_id, "checkpoint": state["last_applied_version"]},
        )
        self._start_worker(state)

    # ---------- 诊断信息 ----------

    def diagnostics(self) -> dict[str, Any]:
        with self.lock:
            _, pointer = self.storage.load_published_library()
            versions = self.storage.list_versions()
            conflicts = self.storage.list_conflicts()
            active = self.storage.read_active_recovery()
            return {
                "published_version": pointer["version"],
                "received_versions": versions,
                "conflicts": conflicts,
                "active_recovery": self._public_state(active) if active else None,
            }

    # ---------- 创建恢复 ----------

    def create_recovery(self, target_version: int) -> dict[str, Any]:
        if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1:
            raise ApiError(400, "target_version 必须是 >= 1 的整数")

        with self.lock:
            active = self.storage.read_active_recovery()
            if active is not None and active["status"] in ACTIVE_STATUSES:
                raise ApiError(409, f"已有进行中的恢复会话 {active['recovery_id']}，请先取消或完成它")

            _, pointer = self.storage.load_published_library()
            current_version = pointer["version"]
            if target_version <= current_version:
                raise ApiError(
                    400,
                    f"目标版本 {target_version} 必须高于现用版本 {current_version}",
                )

            required = list(range(current_version + 1, target_version + 1))
            available = set(self.storage.list_versions())
            missing = [v for v in required if v not in available]
            conflict_versions = sorted(
                {c["version"] for c in self.storage.list_conflicts() if c["version"] in set(required)}
            )

            if missing or conflict_versions:
                # 预检不通过：列出版号，不创建会话，现用曲线照常可查
                self.storage.append_event(
                    "recovery.precheck_failed",
                    {"target_version": target_version, "missing": missing, "conflicts": conflict_versions},
                )
                return {
                    "ok": False,
                    "current_version": current_version,
                    "target_version": target_version,
                    "missing_versions": missing,
                    "conflict_versions": conflict_versions,
                }

            library, _ = self.storage.load_published_library()
            recovery_id = f"rec-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
            state = {
                "recovery_id": recovery_id,
                "from_version": current_version,
                "target_version": target_version,
                "last_applied_version": current_version,
                "status": RUNNING,
                "abort_reason": None,
                "created_at": _now(),
                "updated_at": _now(),
            }
            # 暂存从现用完整库起步，逐版接续套用
            self.storage.write_staging(recovery_id, library)
            self.storage.write_recovery_state(state)
            self.storage.append_event(
                "recovery.created",
                {
                    "recovery_id": recovery_id,
                    "from_version": current_version,
                    "target_version": target_version,
                    "required_versions": required,
                },
            )
            self._start_worker(state)
            return {"ok": True, "recovery": self._public_state(state)}

    # ---------- 暂停 / 继续 / 取消 ----------

    def pause(self, recovery_id: str) -> dict[str, Any]:
        with self.lock:
            state = self._require_active(recovery_id)
            if state["status"] != RUNNING:
                raise ApiError(409, f"当前状态 {state['status']} 不可暂停，仅 RUNNING 可暂停")
            state["pause_requested"] = True
            self.storage.write_recovery_state(state)
            control = self._controls.get(recovery_id)
            if control:
                # 唤醒可能在节奏等待中的线程，让它尽快进入暂停
                control["wake"].set()
            self.storage.append_event("recovery.pause_requested", {"recovery_id": recovery_id})
            return self._public_state(state)

    def resume(self, recovery_id: str) -> dict[str, Any]:
        with self.lock:
            state = self._require_active(recovery_id)
            if state["status"] != PAUSED:
                raise ApiError(409, f"当前状态 {state['status']} 不可继续，仅 PAUSED 可继续")
            state["pause_requested"] = False
            state["status"] = RUNNING
            state["updated_at"] = _now()
            self.storage.write_recovery_state(state)
            control = self._controls.get(recovery_id)
            if control:
                control["wake"].set()
            self.storage.append_event("recovery.resumed", {"recovery_id": recovery_id})
            return self._public_state(state)

    def cancel(self, recovery_id: str, reason: str = "检修员手动取消") -> dict[str, Any]:
        with self.lock:
            state = self._require_active(recovery_id)
            self._request_abort_locked(state, reason)
            return self._public_state(state)

    # ---------- 发布 ----------

    def publish(self, recovery_id: str) -> dict[str, Any]:
        with self.lock:
            state = self._require_active(recovery_id)
            if state["status"] != READY:
                raise ApiError(409, f"当前状态 {state['status']} 不可发布，仅 READY 可发布")

            staging = self.storage.read_staging(recovery_id)
            if staging is None:
                self._finalize_abort(state, "暂存库丢失，无法发布")
                raise ApiError(409, "暂存库丢失，本次恢复已退回")

            # 发布前全量复核：从现用库重新套用所需各版，结果必须与暂存一致
            library, pointer = self.storage.load_published_library()
            expected = library
            conflict_versions = {c["version"] for c in self.storage.list_conflicts()}
            for version in range(state["from_version"] + 1, state["target_version"] + 1):
                if version in conflict_versions:
                    self._finalize_abort(state, f"复核时发现 v{version} 存在同版内容冲突")
                    raise ApiError(409, f"复核时发现 v{version} 同版冲突，本次恢复已退回")
                segment = self.storage.load_segment(version)
                if segment is None:
                    self._finalize_abort(state, f"复核时发现缺版 v{version}")
                    raise ApiError(409, f"复核时发现缺版 v{version}，本次恢复已退回")
                expected = apply_ops(expected, segment["ops"])
            if library_hash(expected) != library_hash(staging):
                self._finalize_abort(state, "发布前复核哈希不一致")
                raise ApiError(409, "发布前复核失败，本次恢复已退回")

            record = self.storage.publish_snapshot(staging, state["target_version"])
            state["status"] = PUBLISHED
            state["updated_at"] = _now()
            self.storage.write_recovery_state(state)
            self.storage.clear_active_recovery(state)
            self.storage.append_event(
                "recovery.published",
                {
                    "recovery_id": recovery_id,
                    "version": state["target_version"],
                    "library_hash": record["library_hash"],
                },
            )
            return self._public_state(state)

    def get_recovery(self, recovery_id: str) -> dict[str, Any]:
        with self.lock:
            state = self.storage.read_session_state(recovery_id)
            if state is None:
                raise ApiError(404, f"恢复会话 {recovery_id} 不存在")
            return self._public_state(state)

    # ---------- 上传侧冲突通知 ----------

    def notify_segment_conflict(self, version: int) -> None:
        """备份段落盘发现同版冲突时调用；若该版在恢复所需区间内，整次退回。"""
        with self.lock:
            state = self.storage.read_active_recovery()
            if state is None or state["status"] not in ACTIVE_STATUSES:
                return
            if state["from_version"] < version <= state["target_version"]:
                self._request_abort_locked(
                    state, f"恢复所需版本 v{version} 在恢复期间出现同版内容冲突，整次恢复退回"
                )

    # ---------- 内部实现 ----------

    def _start_worker(self, state: dict[str, Any]) -> None:
        recovery_id = state["recovery_id"]
        control = {"wake": threading.Event(), "abort": False, "abort_reason": None}
        self._controls[recovery_id] = control
        thread = threading.Thread(
            target=self._worker, name=f"recovery-{recovery_id}", args=(recovery_id,), daemon=True
        )
        thread.start()

    def _request_abort_locked(self, state: dict[str, Any], reason: str) -> None:
        control = self._controls.get(state["recovery_id"])
        if control:
            control["abort"] = True
            control["abort_reason"] = reason
            control["wake"].set()
        else:
            # 无工作线程（如 READY 状态）：直接终结
            self._finalize_abort(state, reason)
        self.storage.append_event(
            "recovery.abort_requested", {"recovery_id": state["recovery_id"], "reason": reason}
        )

    def _worker(self, recovery_id: str) -> None:
        """单版处理循环。

        不变式：段检查、暂存套用、检查点推进、暂停/中止状态流转全部在同一把锁内完成，
        锁外只做节奏等待；因此暂停请求不会落在「已套用但状态未更新」的窗口里。
        """
        control = self._controls[recovery_id]
        try:
            while True:
                with self.lock:
                    state = self.storage.read_session_state(recovery_id)
                    if state is None:
                        return
                    if control["abort"]:
                        self._finalize_abort(state, control["abort_reason"] or "恢复被中止")
                        return
                    if state.get("pause_requested"):
                        state["status"] = PAUSED
                        state["updated_at"] = _now()
                        self.storage.write_recovery_state(state)
                        self.storage.append_event("recovery.paused", {"recovery_id": recovery_id})
                        paused = True
                    else:
                        paused = False
                        next_version = state["last_applied_version"] + 1
                        if next_version > state["target_version"]:
                            state["status"] = READY
                            state["updated_at"] = _now()
                            self.storage.write_recovery_state(state)
                            self.storage.append_event(
                                "recovery.ready",
                                {"recovery_id": recovery_id, "target_version": state["target_version"]},
                            )
                            self._controls.pop(recovery_id, None)
                            return

                        # 套用前核对：段必须存在且该版无冲突登记
                        conflict_hit = any(
                            c["version"] == next_version for c in self.storage.list_conflicts()
                        )
                        segment = self.storage.load_segment(next_version)
                        if conflict_hit:
                            self._finalize_abort(
                                state, f"所需版本 v{next_version} 存在同版内容冲突，整次恢复退回"
                            )
                            return
                        if segment is None:
                            self._finalize_abort(state, f"所需版本 v{next_version} 缺失，整次恢复退回")
                            return

                        staging = self.storage.read_staging(recovery_id)
                        staging = apply_ops(staging, segment["ops"])
                        self.storage.write_staging(recovery_id, staging)
                        state["last_applied_version"] = next_version
                        state["updated_at"] = _now()
                        self.storage.write_recovery_state(state)
                        self.storage.append_event(
                            "recovery.applied",
                            {
                                "recovery_id": recovery_id,
                                "version": next_version,
                                "ops": len(segment["ops"]),
                            },
                        )

                # 锁外等待：暂停时等唤醒；否则按节奏停顿，两种等待都可被立刻打断
                if paused:
                    control["wake"].wait()
                    control["wake"].clear()
                elif self.pacing_seconds:
                    control["wake"].wait(self.pacing_seconds)
                    control["wake"].clear()
        except Exception as exc:  # noqa: BLE001 - 任何意外都不能让状态悬空
            with self.lock:
                state = self.storage.read_session_state(recovery_id)
                if state is not None and state["status"] in ACTIVE_STATUSES:
                    self._finalize_abort(state, f"工作线程异常: {exc!r}")

    def _finalize_abort(self, state: dict[str, Any], reason: str) -> None:
        """终结为 ABORTED：清除暂存、摘除 active 指针；已发布旧库始终不动。

        幂等：并发中止（如冲突通知与手动取消同时发生）不会重复抛错。
        """
        recovery_id = state["recovery_id"]
        if state["status"] == ABORTED:
            return
        state["status"] = ABORTED
        state["abort_reason"] = reason
        state["updated_at"] = _now()
        self.storage.write_recovery_state(state)
        self.storage.remove_staging(recovery_id)
        self.storage.clear_active_recovery(state)
        self.storage.append_event("recovery.aborted", {"recovery_id": recovery_id, "reason": reason})
        self._controls.pop(recovery_id, None)

    def _require_active(self, recovery_id: str) -> dict[str, Any]:
        state = self.storage.read_session_state(recovery_id)
        if state is None:
            raise ApiError(404, f"恢复会话 {recovery_id} 不存在")
        if state["status"] not in ACTIVE_STATUSES:
            raise ApiError(409, f"恢复会话已终结（{state['status']}），不可再操作")
        return state

    @staticmethod
    def _public_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
        if state is None:
            return None
        total = state["target_version"] - state["from_version"]
        done = state["last_applied_version"] - state["from_version"]
        result = {k: v for k, v in state.items() if not k.startswith("_")}
        result.pop("pause_requested", None)
        result["progress"] = {"applied": done, "total": total, "percent": round(100 * done / total, 1) if total else 100.0}
        return result


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
