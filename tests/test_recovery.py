"""恢复台测试：纯标准库 unittest，直接 `python3 -I -m unittest -v` 即可。

覆盖：
- 备份段校验与规范化哈希（同版内容冲突判定）
- 原子存储、发布指针、冲突件留存
- 恢复状态机：缺版/冲突预检、暂停继续、中止、发布复核
- 恢复期间收到所需版本冲突 -> 整次退回，现用库不受影响
- HTTP 端到端
- 子进程级 SIGKILL 强停重启（备份仍可用、发布仍生效、恢复从检查点续跑）
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from http.client import RemoteDisconnected
from urllib.error import HTTPError, URLError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models import apply_ops, canonical_hash, library_hash, validate_segment  # noqa: E402
from app.recovery import ABORTED, PAUSED, PUBLISHED, READY, RUNNING, RecoveryManager  # noqa: E402
from app.server import make_handler  # noqa: E402
from app.storage import Storage  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


def make_seg(version: int, ops: list[dict], producer: str = "disk-X") -> dict:
    return {"version": version, "producer": producer, "ops": ops}


def rep(probe: str, cid: str) -> dict:
    return {"type": "replace", "probe_id": probe, "curve": {"curve_id": cid, "points": [[0, 1]]}}


def rem(probe: str) -> dict:
    return {"type": "remove", "probe_id": probe}


class ModelTests(unittest.TestCase):
    def test_validate_and_hash(self):
        rec = validate_segment(make_seg(3, [rep("P1", "C1"), rem("P2")]))
        self.assertEqual(rec["version"], 3)
        self.assertEqual(rec["content_hash"], canonical_hash(3, rec["ops"]))
        # 传输字段不参与哈希
        rec2 = validate_segment(make_seg(3, [rep("P1", "C1"), rem("P2")], producer="disk-Y"))
        self.assertEqual(rec["content_hash"], rec2["content_hash"])
        # 内容不同则哈希不同（同版冲突）
        rec3 = validate_segment(make_seg(3, [rep("P1", "C1-ALT")]))
        self.assertNotEqual(rec["content_hash"], rec3["content_hash"])

    def test_invalid_segments(self):
        for bad in (
            {},
            {"version": 0, "ops": [rep("P1", "C1")]},
            {"version": "5", "ops": [rep("P1", "C1")]},
            {"version": 5, "ops": []},
            {"version": 5, "ops": [{"type": "delete", "probe_id": "P1"}]},
            {"version": 5, "ops": [{"type": "replace", "probe_id": "P1"}]},
            {"version": 5, "ops": [{"type": "replace", "probe_id": "", "curve": {"curve_id": "c"}}]},
        ):
            with self.assertRaises(ValueError):
                validate_segment(bad)

    def test_apply_ops(self):
        lib = {"P1": {"curve_id": "old"}, "P2": {"curve_id": "x"}}
        new_lib = apply_ops(lib, [rep("P1", "new"), rem("P2")])
        self.assertEqual(new_lib, {"P1": {"curve_id": "new", "points": [[0, 1]]}})
        self.assertEqual(lib, {"P1": {"curve_id": "old"}, "P2": {"curve_id": "x"}})  # 不改入参


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(self.tmp)

    def test_seed_idempotent_and_publish(self):
        seed = {"P1": {"curve_id": "c0"}}
        first = self.storage.init_published(seed, 0)
        second = self.storage.init_published({"P1": {"curve_id": "other"}}, 0)
        self.assertEqual(first, second)  # 二次启动不会覆盖旧库

        lib, pointer = self.storage.load_published_library()
        self.assertEqual(lib, seed)
        new_lib = apply_ops(lib, [rep("P1", "c1"), rep("P2", "c2")])
        self.storage.publish_snapshot(new_lib, 1)
        lib2, pointer2 = self.storage.load_published_library()
        self.assertEqual(pointer2["version"], 1)
        self.assertEqual(lib2, new_lib)
        self.assertTrue(os.path.exists(os.path.join(self.storage.snapshots_dir, "v000000.json")))

    def test_segment_accepted_duplicate_conflict(self):
        r1 = validate_segment(make_seg(1, [rep("P1", "c1")], "disk-A"))
        self.assertEqual(self.storage.save_segment(r1), "accepted")
        self.assertEqual(self.storage.save_segment(r1), "duplicate")
        alt = validate_segment(make_seg(1, [rep("P1", "c1-alt")], "disk-B"))
        self.assertEqual(self.storage.save_segment(alt), "conflict")
        # 已接收段保持不变
        self.assertEqual(self.storage.load_segment(1)["content_hash"], r1["content_hash"])
        conflicts = self.storage.list_conflicts()
        self.assertEqual([c["version"] for c in conflicts], [1])
        self.assertEqual(self.storage.list_versions(), [1])


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(self.tmp)
        self.storage.init_published({"P1": {"curve_id": "c0"}, "P2": {"curve_id": "d0"}}, 0)
        self.manager = RecoveryManager(self.storage, pacing_seconds=0.0)

    def _upload(self, version: int, ops: list[dict], producer: str = "disk-A") -> dict:
        rec = validate_segment(make_seg(version, ops, producer))
        self.storage.save_segment(rec)
        return rec

    def _wait_status(self, recovery_id: str, statuses: set[str], timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = self.manager.get_recovery(recovery_id)
            if state["status"] in statuses:
                return state
            time.sleep(0.05)
        raise AssertionError(f"等待状态 {statuses} 超时: {self.manager.get_recovery(recovery_id)}")

    def test_precheck_lists_missing_and_conflict(self):
        self._upload(1, [rep("P1", "c1")])
        self._upload(3, [rep("P1", "c3")])  # 缺 v2
        alt = validate_segment(make_seg(3, [rep("P2", "alt")], "disk-B"))
        self.storage.save_segment(alt)  # v3 同版冲突
        result = self.manager.create_recovery(3)
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing_versions"], [2])
        self.assertEqual(result["conflict_versions"], [3])
        self.assertIsNone(self.storage.read_active_recovery())

    def test_target_must_be_higher(self):
        from app.recovery import ApiError

        self._upload(1, [rep("P1", "c1")])
        with self.assertRaises(ApiError):
            self.manager.create_recovery(0)
        # 与现用版同号（v0 现用 -> 目标 0 已覆盖；再验证目标等于当前发布版的情形）
        self.manager.pacing_seconds = 0.0
        created = self.manager.create_recovery(1)
        rid = created["recovery"]["recovery_id"]
        self._wait_status(rid, {READY})
        self.manager.publish(rid)
        with self.assertRaises(ApiError):
            self.manager.create_recovery(1)

    def test_pause_resume_publish(self):
        self.manager.pacing_seconds = 0.05
        for v in range(1, 4):
            self._upload(v, [rep("P1", f"c{v}")])
        created = self.manager.create_recovery(3)
        rid = created["recovery"]["recovery_id"]
        self.manager.pause(rid)
        paused = self._wait_status(rid, {PAUSED})
        self.assertGreaterEqual(paused["last_applied_version"], 0)
        checkpoint = paused["last_applied_version"]
        time.sleep(0.3)
        self.assertEqual(self.manager.get_recovery(rid)["last_applied_version"], checkpoint)  # 暂停不推进
        # 暂停期间查询只见旧库
        lib, pointer = self.storage.load_published_library()
        self.assertEqual(pointer["version"], 0)
        self.assertEqual(lib["P1"]["curve_id"], "c0")

        self.manager.resume(rid)
        self._wait_status(rid, {READY})
        self.manager.publish(rid)
        state = self.manager.get_recovery(rid)
        self.assertEqual(state["status"], PUBLISHED)
        lib2, pointer2 = self.storage.load_published_library()
        self.assertEqual(pointer2["version"], 3)
        self.assertEqual(lib2["P1"]["curve_id"], "c3")
        self.assertIsNone(self.storage.read_active_recovery())

    def test_cancel_aborts_and_keeps_published(self):
        for v in range(1, 3):
            self._upload(v, [rep("P1", f"c{v}")])
        created = self.manager.create_recovery(2)
        rid = created["recovery"]["recovery_id"]
        self.manager.cancel(rid)
        state = self._wait_status(rid, {ABORTED})
        self.assertIn("取消", state["abort_reason"])
        self.assertIsNone(self.storage.read_staging(rid))
        _, pointer = self.storage.load_published_library()
        self.assertEqual(pointer["version"], 0)

    def test_conflict_during_recovery_aborts(self):
        self.manager.pacing_seconds = 0.1
        for v in range(1, 4):
            self._upload(v, [rep("P1", f"c{v}")])
        created = self.manager.create_recovery(3)
        rid = created["recovery"]["recovery_id"]
        # 恢复期间收到所需版本 v2 的同版冲突
        alt = validate_segment(make_seg(2, [rep("P2", "alt")], "disk-B"))
        self.assertEqual(self.storage.save_segment(alt), "conflict")
        self.manager.notify_segment_conflict(2)
        state = self._wait_status(rid, {ABORTED})
        self.assertIn("v2", state["abort_reason"])
        self.assertIsNone(self.storage.read_staging(rid))
        # 现用库照常可查
        lib, pointer = self.storage.load_published_library()
        self.assertEqual(pointer["version"], 0)
        self.assertEqual(lib["P1"]["curve_id"], "c0")

    def test_conflict_outside_range_does_not_abort(self):
        self.manager.pacing_seconds = 0.05
        for v in range(1, 3):
            self._upload(v, [rep("P1", f"c{v}")])
        created = self.manager.create_recovery(2)
        rid = created["recovery"]["recovery_id"]
        # v9 冲突与本次恢复区间无关
        outside = validate_segment(make_seg(9, [rep("P1", "x")], "disk-A"))
        alt = validate_segment(make_seg(9, [rep("P1", "y")], "disk-B"))
        self.storage.save_segment(outside)
        self.storage.save_segment(alt)
        self.manager.notify_segment_conflict(9)
        self._wait_status(rid, {READY})
        self.manager.publish(rid)
        self.assertEqual(self.manager.get_recovery(rid)["status"], PUBLISHED)

    def test_concurrent_uploads_during_recovery(self):
        """恢复进行中持续收备份：区间外冲突不影响，区间内冲突必退回且暂存清除。"""
        import threading

        self.manager.pacing_seconds = 0.02
        for v in range(1, 6):
            self._upload(v, [rep("P1", f"c{v}")])
        created = self.manager.create_recovery(5)
        rid = created["recovery"]["recovery_id"]

        errors: list[str] = []

        def upload_duplicates() -> None:
            try:
                for _ in range(5):
                    # 同版同内容：幂等，绝不能误判成冲突
                    rec = validate_segment(make_seg(2, [rep("P1", "c2")], "disk-A"))
                    assert self.storage.save_segment(rec) == "duplicate"
                    time.sleep(0.01)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        def upload_outside_conflict() -> None:
            try:
                time.sleep(0.02)
                a = validate_segment(make_seg(99, [rep("P1", "x")], "disk-A"))
                b = validate_segment(make_seg(99, [rep("P1", "y")], "disk-B"))
                self.storage.save_segment(a)
                assert self.storage.save_segment(b) == "conflict"
                self.manager.notify_segment_conflict(99)  # 区间外，不应中止
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        def upload_inside_conflict() -> None:
            try:
                time.sleep(0.05)
                alt = validate_segment(make_seg(3, [rep("P2", "alt")], "disk-B"))
                assert self.storage.save_segment(alt) == "conflict"
                self.manager.notify_segment_conflict(3)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [
            threading.Thread(target=upload_duplicates),
            threading.Thread(target=upload_outside_conflict),
            threading.Thread(target=upload_inside_conflict),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

        state = self._wait_status(rid, {ABORTED})
        self.assertIn("v3", state["abort_reason"])
        self.assertIsNone(self.storage.read_staging(rid))
        _, pointer = self.storage.load_published_library()
        self.assertEqual(pointer["version"], 0)

    def test_reconcile_resumes_running_after_restart(self):
        # 模拟强停：写一半的 active 状态 + 暂存检查点，然后重新对账
        for v in range(1, 4):
            self._upload(v, [rep("P1", f"c{v}")])
        rid = "rec-simulated"
        state = {
            "recovery_id": rid,
            "from_version": 0,
            "target_version": 3,
            "last_applied_version": 1,
            "status": RUNNING,
            "abort_reason": None,
            "created_at": "t",
            "updated_at": "t",
        }
        staging = apply_ops({"P1": {"curve_id": "c0"}, "P2": {"curve_id": "d0"}},
                            self.storage.load_segment(1)["ops"])
        self.storage.write_staging(rid, staging)
        self.storage.write_recovery_state(state)

        manager2 = RecoveryManager(Storage(self.tmp), pacing_seconds=0.0)
        manager2.reconcile_on_startup()
        final = self._wait_status_via(manager2, rid, {READY})
        self.assertEqual(final["last_applied_version"], 3)

    def _wait_status_via(self, manager: RecoveryManager, rid: str, statuses: set[str]) -> dict:
        deadline = time.time() + 5
        while time.time() < deadline:
            state = manager.get_recovery(rid)
            if state["status"] in statuses:
                return state
            time.sleep(0.05)
        raise AssertionError("超时")


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.storage = Storage(cls.tmp)
        cls.storage.init_published({"P1": {"curve_id": "c0", "kind": "k"}}, 0)
        cls.manager = RecoveryManager(cls.storage)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cls.storage, cls.manager))
        cls.port = cls.httpd.server_address[1]
        import threading

        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def _call(self, method: str, path: str, body: dict | None = None, expect: int | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                payload = json.loads(resp.read())
                if expect:
                    self.assertEqual(resp.status, expect)
                return payload
        except HTTPError as exc:
            payload = json.loads(exc.read())
            if expect:
                self.assertEqual(exc.code, expect)
            return {"_http_error": exc.code, **payload}

    def test_full_http_flow(self):
        self.assertEqual(self._call("GET", "/health")["status"], "ok")
        seg = make_seg(1, [rep("P1", "c1"), rem("P9")], "disk-A")
        up = self._call("POST", "/api/backups", seg, expect=201)
        self.assertEqual(up["status"], "accepted")
        self.assertEqual(self._call("POST", "/api/backups", seg)["status"], "duplicate")
        alt = make_seg(1, [rep("P2", "alt")], "disk-B")
        conflict = self._call("POST", "/api/backups", alt, expect=409)
        self.assertEqual(conflict["status"], "conflict")

        # 再上传 v2，恢复到 v2（v1 虽有冲突登记，但恢复区间为 [现用v0+1 .. 2]，
        # 预检会如实列出冲突版；故先验证预检，再改用干净的 v2-only 库验证发布链路）
        seg2 = make_seg(2, [rep("P1", "c2")], "disk-A")
        self._call("POST", "/api/backups", seg2, expect=201)
        pre = self._call("POST", "/api/recoveries", {"target_version": 2}, expect=409)
        self.assertEqual(pre["conflict_versions"], [1])

        # 干净数据目录走通发布链路
        clean = tempfile.mkdtemp()
        storage2 = Storage(clean)
        storage2.init_published({"P1": {"curve_id": "c0", "kind": "k"}, "P9": {"curve_id": "old"}}, 0)
        manager2 = RecoveryManager(storage2)
        httpd2 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(storage2, manager2))
        port2 = httpd2.server_address[1]
        import threading

        t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        t2.start()
        base2 = f"http://127.0.0.1:{port2}"

        def call2(method, path, body=None, expect=None):
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                base2 + path, data=data, method=method,
                headers={"Content-Type": "application/json"} if data else {},
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    payload = json.loads(resp.read())
                    if expect:
                        self.assertEqual(resp.status, expect)
                    return payload
            except HTTPError as exc:
                payload = json.loads(exc.read())
                if expect:
                    self.assertEqual(exc.code, expect)
                return {"_http_error": exc.code, **payload}

        call2("POST", "/api/backups", make_seg(1, [rep("P1", "c1"), rem("P9")], "disk-A"), expect=201)
        rec = call2("POST", "/api/recoveries", {"target_version": 1})["recovery"]
        rid = rec["recovery_id"]
        for _ in range(100):
            st = call2("GET", f"/api/recoveries/{rid}")
            if st["status"] == READY:
                break
            time.sleep(0.05)
        call2("POST", f"/api/recoveries/{rid}/publish")
        lib = call2("GET", "/api/library")
        self.assertEqual(lib["version"], 1)
        self.assertEqual(lib["library"]["P1"]["curve_id"], "c1")
        self.assertNotIn("P9", lib["library"])
        probe = call2("GET", "/api/probes/P1")
        self.assertEqual(probe["curve"]["curve_id"], "c1")
        missing = call2("GET", "/api/probes/NOPE", expect=404)
        self.assertIn("不存在", missing["error"])
        diag = call2("GET", "/api/diagnostics")
        self.assertEqual(diag["published_version"], 1)
        self.assertIn("events", call2("GET", "/api/events"))
        httpd2.shutdown()
        # 非法 JSON
        req = urllib.request.Request(self.base + "/api/backups", data=b"{bad",
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req)
            self.fail("应返回 400")
        except HTTPError as exc:
            self.assertEqual(exc.code, 400)


@unittest.skipUnless(os.environ.get("RUN_CRASH_TEST") == "1", "强停重启测试需 RUN_CRASH_TEST=1")
class CrashRestartTests(unittest.TestCase):
    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _wait_health(self, base: str, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/health") as resp:
                    if resp.status == 200:
                        return
            except (URLError, ConnectionError, RemoteDisconnected):
                time.sleep(0.2)
        raise AssertionError("服务启动超时")

    def test_sigkill_preserves_backups_publish_and_recovery(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        data = tempfile.mkdtemp()
        port = self._free_port()
        base = f"http://127.0.0.1:{port}"
        seed = os.path.join(data, "seed.json")
        with open(seed, "w", encoding="utf-8") as handle:
            json.dump({"version": 0, "library": {"P1": {"curve_id": "c0"}}}, handle)

        def start() -> subprocess.Popen:
            script = os.path.join(root, "app", "main.py")
            return subprocess.Popen(
                [sys.executable, "-I", script, "--data-dir", data,
                 "--port", str(port), "--pacing", "1", "--seed", seed],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

        def call(method: str, path: str, body: dict | None = None) -> dict:
            data_bytes = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(
                base + path, data=data_bytes, method=method,
                headers={"Content-Type": "application/json"} if data_bytes else {},
            )
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())

        proc = start()
        try:
            self._wait_health(base)
            for v in range(1, 4):
                call("POST", "/api/backups", make_seg(v, [rep("P1", f"c{v}")]))
            # 先完成 v2 发布
            rec = call("POST", "/api/recoveries", {"target_version": 2})["recovery"]
            rid = rec["recovery_id"]
            deadline = time.time() + 5
            while time.time() < deadline:
                if call("GET", f"/api/recoveries/{rid}")["status"] == READY:
                    break
                time.sleep(0.1)
            call("POST", f"/api/recoveries/{rid}/publish")
            self.assertEqual(call("GET", "/api/library")["version"], 2)

            # 再发起 v3 恢复，跑起来后强停
            rec2 = call("POST", "/api/recoveries", {"target_version": 3})["recovery"]
            rid2 = rec2["recovery_id"]
            time.sleep(0.5)
            proc.send_signal(signal.SIGKILL)
            proc.wait()

            # 重启：发布仍生效、备份仍在、恢复自动续跑
            proc = start()
            self._wait_health(base)
            self.assertEqual(call("GET", "/api/library")["version"], 2)
            versions = {b["version"] for b in call("GET", "/api/backups")["backups"]}
            self.assertEqual(versions, {1, 2, 3})
            active = call("GET", "/api/recoveries/active")["recovery"]
            self.assertEqual(active["recovery_id"], rid2)
            deadline = time.time() + 8
            while time.time() < deadline:
                st = call("GET", f"/api/recoveries/{rid2}")
                if st["status"] == READY:
                    break
                time.sleep(0.2)
            self.assertEqual(st["status"], READY)
            call("POST", f"/api/recoveries/{rid2}/publish")
            self.assertEqual(call("GET", "/api/library")["version"], 3)
            self.assertEqual(call("GET", "/api/library")["library"]["P1"]["curve_id"], "c3")
        finally:
            proc.send_signal(signal.SIGKILL)
            proc.wait()


if __name__ == "__main__":
    unittest.main(verbosity=2)
