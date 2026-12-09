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
take_snapshot.py 单元测试: 显存快照裸接口与上下文管理器/装饰器

运行: cd test/unit_python && python -m unittest -v test_take_snapshot
不依赖 torch_npu/_msmemscope: 被测模块以合成包名加载; torch_npu 使用
新建的假模块并通过 mock.patch.dict 在类级别临时注入, 用例结束后自动恢复。
"""

import contextlib
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"
_SYNTHETIC_PACKAGE = "_ut_msmemscope_take_snapshot"


def _load_take_snapshot():
    """以合成包名加载 take_snapshot.py, 不污染真实的 msmemscope 包"""
    package = types.ModuleType(_SYNTHETIC_PACKAGE)
    package.__path__ = [str(_SRC)]
    native = types.ModuleType(f"{_SYNTHETIC_PACKAGE}._msmemscope")
    native._take_snapshot = MagicMock(name="_take_snapshot")
    with patch.dict(sys.modules, {
        _SYNTHETIC_PACKAGE: package,
        f"{_SYNTHETIC_PACKAGE}._msmemscope": native,
    }):
        spec = importlib.util.spec_from_file_location(
            f"{_SYNTHETIC_PACKAGE}.take_snapshot", str(_SRC / "take_snapshot.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    # patch.dict 退出后合成模块已从 sys.modules 移除; 已加载模块对象仍持有依赖引用
    return module


def _make_fake_torch_npu():
    """构造全新的假 torch_npu/torch_npu.npu 模块, 绝不修改真实模块"""
    torch_npu = types.ModuleType("torch_npu")
    torch_npu.__path__ = []
    npu = types.ModuleType("torch_npu.npu")
    torch_npu.npu = npu
    npu.current_device = MagicMock(return_value=0)
    npu.memory_reserved = MagicMock(return_value=100)
    npu.max_memory_reserved = MagicMock(return_value=200)
    npu.memory_allocated = MagicMock(return_value=50)
    npu.max_memory_allocated = MagicMock(return_value=150)
    npu.mem_get_info = MagicMock(return_value=(1000, 2000))
    return {"torch_npu": torch_npu, "torch_npu.npu": npu}, npu


class TestTakeSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_take_snapshot()
        cls.snapshot = cls.mod._take_snapshot
        fake_modules, cls.npu = _make_fake_torch_npu()
        cls._sys_patcher = patch.dict(sys.modules, fake_modules)
        cls._sys_patcher.start()
        cls.addClassCleanup(cls._sys_patcher.stop)

    def setUp(self):
        self.npu.current_device.reset_mock()
        self.npu.memory_reserved.reset_mock()
        self.npu.max_memory_reserved.reset_mock()
        self.npu.memory_allocated.reset_mock()
        self.npu.max_memory_allocated.reset_mock()
        self.npu.mem_get_info.reset_mock()
        self.npu.current_device.return_value = 0
        self.npu.current_device.side_effect = None
        self.npu.memory_reserved.side_effect = None
        self.npu.mem_get_info.return_value = (1000, 2000)
        self.snapshot.reset_mock()

    # --- get_device_memory_info ---

    def test_get_device_memory_info_returns_metrics(self):
        info = self.mod.get_device_memory_info(3)
        self.assertEqual(info, {
            "device": 3,
            "memory_reserved": 100,
            "max_memory_reserved": 200,
            "memory_allocated": 50,
            "max_memory_allocated": 150,
            "total_memory": 2000,
            "free_memory": 1000,
        })
        self.npu.memory_reserved.assert_called_once_with(3)
        self.npu.mem_get_info.assert_called_once_with(3)

    def test_get_device_memory_info_handles_import_error(self):
        self.npu.memory_reserved.side_effect = ImportError("no npu")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            info = self.mod.get_device_memory_info(0)
        self.assertEqual(info, {})
        self.assertIn("Import torch_npu failed", buf.getvalue())

    # --- take_snapshot ---

    def test_take_snapshot_with_int_mask(self):
        self.mod.take_snapshot(0, name="init")
        self.snapshot.assert_called_once()
        payload = self.snapshot.call_args.args[0]
        self.assertEqual(payload["name"], "init")
        self.assertEqual(payload["device"], 0)

    def test_take_snapshot_with_none_mask_uses_current_device(self):
        self.mod.take_snapshot(name="auto")
        self.snapshot.assert_called_once()
        self.assertEqual(self.snapshot.call_args.args[0]["name"], "auto")

    def test_take_snapshot_with_tuple_mask(self):
        self.mod.take_snapshot((0, 1), name="tuple")
        self.snapshot.assert_called_once()

    def test_take_snapshot_skips_device_not_in_mask(self):
        self.mod.take_snapshot([1, 2], name="skip")
        self.snapshot.assert_not_called()

    def test_take_snapshot_invalid_mask_uses_current_device(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod.take_snapshot("all", name="bad-mask")
        self.assertIn("Invalid device mask", buf.getvalue())
        self.snapshot.assert_called_once()

    def test_take_snapshot_current_device_failure_returns(self):
        for exc in (RuntimeError("no runtime"), AttributeError("no attr"), ImportError("no import")):
            self.npu.current_device.side_effect = exc
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.mod.take_snapshot(0)
            self.assertIn("Failed to get current device ID", buf.getvalue())
        self.snapshot.assert_not_called()

    def test_take_snapshot_skips_when_memory_info_empty(self):
        self.npu.memory_reserved.side_effect = ImportError("no npu")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.mod.take_snapshot(0)
        self.assertIn("memory info, snapshot skipped", buf.getvalue())
        self.snapshot.assert_not_called()

    # --- TakeSnapshot ---

    def test_take_snapshot_class_as_context_manager(self):
        with self.mod.TakeSnapshot(0, "block"):
            pass
        names = [c.args[0]["name"] for c in self.snapshot.call_args_list]
        self.assertEqual(names, ["block Start", "block End"])

    def test_take_snapshot_class_exit_does_not_swallow_exception(self):
        obj = self.mod.TakeSnapshot(0, "block")
        self.assertIs(obj.__exit__(ValueError, ValueError("boom"), None), False)

    def test_take_snapshot_class_as_decorator(self):
        @self.mod.TakeSnapshot(0, "call")
        def add(a, b):
            return a + b

        self.assertEqual(add(1, 2), 3)
        self.assertEqual(add.__name__, "add")
        names = [c.args[0]["name"] for c in self.snapshot.call_args_list]
        self.assertEqual(names, ["call Start", "call End"])

    def test_take_snapshot_class_decorator_records_end_on_error(self):
        @self.mod.TakeSnapshot(0, "call")
        def boom():
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            boom()
        names = [c.args[0]["name"] for c in self.snapshot.call_args_list]
        self.assertEqual(names, ["call Start", "call End"])


if __name__ == "__main__":
    unittest.main()
