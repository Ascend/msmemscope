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
不依赖 _msmemscope 编译产物: 使用独立合成包名加载被测模块,
通过 mock.patch.dict 临时注入 _record_function, 加载后恢复 sys.modules。
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"
_SYNTHETIC_PACKAGE = "_ut_msmemscope_record_function"


def _load_record_function():
    """以合成包名加载 record_function.py, 不污染真实的 msmemscope 包"""
    package = types.ModuleType(_SYNTHETIC_PACKAGE)
    package.__path__ = [str(_SRC)]
    native = types.ModuleType(f"{_SYNTHETIC_PACKAGE}._msmemscope")
    native._record_function = MagicMock(name="_record_function")
    with patch.dict(sys.modules, {
        _SYNTHETIC_PACKAGE: package,
        f"{_SYNTHETIC_PACKAGE}._msmemscope": native,
    }):
        spec = importlib.util.spec_from_file_location(
            f"{_SYNTHETIC_PACKAGE}.record_function", str(_SRC / "record_function.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    # patch.dict 退出后合成模块已从 sys.modules 移除; 已加载模块对象仍持有依赖引用
    return module


class TestRecordFunction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_record_function()
        cls.recorder = cls.mod._record_function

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
