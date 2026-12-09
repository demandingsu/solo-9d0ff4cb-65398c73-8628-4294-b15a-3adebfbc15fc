#!/usr/bin/env python3
"""测试入口：python3 -I tests/run_tests.py [--crash]

--crash 时额外运行 SIGKILL 强停重启的子进程集成测试。
"""

from __future__ import annotations

import os
import sys
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "--crash" in sys.argv:
    os.environ["RUN_CRASH_TEST"] = "1"

loader = unittest.TestLoader()
suite = loader.discover(
    start_dir=os.path.dirname(os.path.abspath(__file__)),
    pattern="test_*.py",
)
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
