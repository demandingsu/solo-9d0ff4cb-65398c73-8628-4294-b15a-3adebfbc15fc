"""HTTP 服务：备份上传、恢复控制、曲线查询、网页与事件审计。

仅使用标准库 http.server，单进程 + 线程锁即可满足检修台场景；
所有可变状态都落盘，进程强停重启后由 RecoveryManager 对账恢复。
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from .models import validate_segment
from .recovery import ACTIVE_STATUSES, ApiError, RecoveryManager
from .storage import Storage

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def make_handler(storage: Storage, manager: RecoveryManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "CalibrationRecovery/1.0"

        def log_message(self, fmt: str, *args: object) -> None:  # 安静一点，事件以审计日志为准
            pass

        # ---------- 基础工具 ----------

        def _send_json(self, status: int, obj: object) -> None:
            body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: str, content_type: str) -> None:
            try:
                with open(path, "rb") as handle:
                    body = handle.read()
            except FileNotFoundError:
                self._send_json(404, {"error": "资源不存在"})
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise ApiError(400, "请求体为空")
            raw = self.rfile.read(length)
            try:
                doc = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ApiError(400, f"请求体不是合法 JSON: {exc}") from exc
            if not isinstance(doc, dict):
                raise ApiError(400, "请求体必须是 JSON 对象")
            return doc

        def _handle(self, method: str) -> None:
            try:
                self._route(method)
            except ApiError as exc:
                self._send_json(exc.status, {"error": exc.message})
            except Exception as exc:  # noqa: BLE001 - 兜底，保证服务不被单请求打挂
                storage.append_event("server.error", {"path": self.path, "error": repr(exc)})
                self._send_json(500, {"error": f"服务内部错误: {exc!r}"})

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        # ---------- 路由 ----------

        def _route(self, method: str) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"

            if method == "GET" and path in ("/", "/index.html"):
                self._send_file(os.path.join(STATIC_DIR, "index.html"), "text/html; charset=utf-8")
                return

            if method == "GET" and path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            if method == "GET" and path == "/api/diagnostics":
                self._send_json(200, manager.diagnostics())
                return

            if method == "GET" and path == "/api/events":
                self._send_json(200, {"events": storage.read_events(limit=200)})
                return

            if method == "GET" and path == "/api/library":
                library, pointer = storage.load_published_library()
                self._send_json(200, {"version": pointer["version"], "library": library})
                return

            if method == "GET" and path.startswith("/api/probes/"):
                probe_id = unquote(path[len("/api/probes/") :])
                library, pointer = storage.load_published_library()
                if probe_id not in library:
                    self._send_json(404, {"error": f"探头 {probe_id} 在现用曲线库中不存在", "version": pointer["version"]})
                    return
                self._send_json(
                    200,
                    {"version": pointer["version"], "probe_id": probe_id, "curve": library[probe_id]},
                )
                return

            if method == "POST" and path == "/api/backups":
                self._upload_backup()
                return

            if method == "GET" and path == "/api/backups":
                rows = []
                for version in storage.list_versions():
                    seg = storage.load_segment(version)
                    if seg:
                        rows.append(
                            {
                                "version": version,
                                "producer": seg.get("producer"),
                                "content_hash": seg["content_hash"],
                                "op_count": len(seg["ops"]),
                            }
                        )
                self._send_json(200, {"backups": rows})
                return

            if method == "POST" and path == "/api/recoveries":
                body = self._read_json_body()
                target = body.get("target_version")
                result = manager.create_recovery(target)
                status = 200 if result.get("ok") else 409
                self._send_json(status, result)
                return

            if method == "GET" and path == "/api/recoveries/active":
                active = storage.read_active_recovery()
                self._send_json(200, {"recovery": RecoveryManager._public_state(active)})
                return

            if path.startswith("/api/recoveries/"):
                recovery_id = path[len("/api/recoveries/") :].split("/", 1)[0]
                suffix = path[len("/api/recoveries/") + len(recovery_id) :]
                if method == "GET" and suffix == "":
                    self._send_json(200, manager.get_recovery(recovery_id))
                    return
                if method == "POST" and suffix == "/pause":
                    self._send_json(200, manager.pause(recovery_id))
                    return
                if method == "POST" and suffix == "/resume":
                    self._send_json(200, manager.resume(recovery_id))
                    return
                if method == "POST" and suffix == "/cancel":
                    body = {}
                    try:
                        body = self._read_json_body()
                    except ApiError:
                        pass
                    self._send_json(200, manager.cancel(recovery_id, str(body.get("reason") or "检修员手动取消")))
                    return
                if method == "POST" and suffix == "/publish":
                    self._send_json(200, manager.publish(recovery_id))
                    return

            self._send_json(404, {"error": f"未知路由: {method} {path}"})

        # ---------- 备份上传 ----------

        def _upload_backup(self) -> None:
            body = self._read_json_body()
            # 支持两种包法：直接传段，或 {"segment": {...}}
            doc = body.get("segment", body)
            try:
                record = validate_segment(doc)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from exc

            with manager.lock:
                outcome = storage.save_segment(record)
                if outcome == "conflict":
                    # 恢复期间所需版本出现同版冲突：退回整次恢复
                    manager.notify_segment_conflict(record["version"])

            response = {
                "status": outcome,
                "version": record["version"],
                "content_hash": record["content_hash"],
            }
            if outcome == "accepted":
                response["message"] = "备份已确认接收并持久化"
                http_status = 201
            elif outcome == "duplicate":
                response["message"] = "同版同内容备份已存在，幂等确认"
                http_status = 200
            else:
                response["message"] = "同版内容冲突：已接收段保持不变，冲突件单独留存"
                active = storage.read_active_recovery()
                if active and active["status"] not in ACTIVE_STATUSES:
                    response["recovery_aborted"] = active["recovery_id"]
                http_status = 409
            self._send_json(http_status, response)

    return Handler


def serve(data_dir: str, host: str, port: int, pacing_seconds: float, seed_path: str | None = None) -> None:
    storage = Storage(data_dir)

    seed_library, seed_version = _load_seed(seed_path)
    storage.init_published(seed_library, seed_version)

    manager = RecoveryManager(storage, pacing_seconds=pacing_seconds)
    manager.reconcile_on_startup()

    handler = make_handler(storage, manager)
    httpd = ThreadingHTTPServer((host, port), handler)
    storage.append_event(
        "server.started",
        {"host": host, "port": port, "data_dir": storage.data_dir, "pacing_seconds": pacing_seconds},
    )
    print(f"恢复台已启动: http://{host}:{port}  数据目录={storage.data_dir}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止恢复台 ...")
    finally:
        httpd.shutdown()
        storage.append_event("server.stopped", {})


def _load_seed(seed_path: str | None) -> tuple[dict, int]:
    """加载装回的旧版曲线库种子；未提供时使用内置最小样例。"""
    if seed_path:
        with open(seed_path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
        version = int(doc.get("version", 0))
        library = doc["library"]
        if not isinstance(library, dict):
            raise ValueError("种子文件的 library 字段必须是对象")
        return library, version

    library = {
        "P-101": {"curve_id": "seed-C-001", "kind": "temperature", "points": [[0, 20.0], [1, 21.5]]},
        "P-102": {"curve_id": "seed-C-002", "kind": "pressure", "points": [[0, 1.0], [1, 1.2]]},
        "P-103": {"curve_id": "seed-C-003", "kind": "flow", "points": [[0, 5.0], [1, 5.4]]},
    }
    return library, 0
