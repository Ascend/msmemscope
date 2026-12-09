#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2026 Huawei Technologies Co.,Ltd.
#
# MindStudio is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#
#          http://license.coscl.org.cn/MulanPSL2
#
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# -------------------------------------------------------------------------
"""
record_function.py 单元测试: RecordFunction 上下文管理器/装饰器

运行: cd test/unit_python && python -m unittest -v test_record_function
不依赖 _msmemscope 编译产物(通过 sys.modules mock 注入 _record_function)
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"


def _get_or_create_module(name):
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


def _load_record_function():
    pkg = _get_or_create_module("msmemscope")
    pkg.__path__ = [str(_SRC)]
    native = _get_or_create_module("msmemscope._msmemscope")
    native._record_function = MagicMock(name="_record_function")
    spec = importlib.util.spec_from_file_location(
        "msmemscope.record_function", str(_SRC / "record_function.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.record_function"] = module
    spec.loader.exec_module(module)
    return module


class TestRecordFunction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_record_function()
        cls.recorder = sys.modules["msmemscope._msmemscope"]._record_function

    def setUp(self):
        self.recorder.reset_mock()

    def test_context_manager_records_start_and_end(self):
        with self.mod.RecordFunction("forward") as record:
            self.assertIsInstance(record, self.mod.RecordFunction)
            self.recorder.record_start.assert_called_once_with("forward")
        self.recorder.record_end.assert_called_once_with("forward")

    def test_exit_does_not_swallow_exception(self):
        record = self.mod.RecordFunction("forward")
        self.assertIs(record.__exit__(ValueError, ValueError("boom"), None), False)

    def test_decorator_wraps_and_records(self):
        @self.mod.RecordFunction("decorated")
        def add(a, b):
            return a + b

        self.assertEqual(add(1, 2), 3)
        self.assertEqual(add.__name__, "add")
        self.recorder.record_start.assert_called_with("decorated")
        self.recorder.record_end.assert_called_with("decorated")

    def test_decorator_records_end_when_function_raises(self):
        @self.mod.RecordFunction("failing")
        def boom():
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            boom()
        self.recorder.record_start.assert_called_with("failing")
        self.recorder.record_end.assert_called_with("failing")


if __name__ == "__main__":
    unittest.main()
