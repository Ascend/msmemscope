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
顶层 msmemscope/__init__.py 单元测试: 对外导出与便捷接口转发

运行: cd test/unit_python && python -m unittest -v test_package_init
不依赖 _msmemscope 编译产物: 被测模块以合成包名加载, 依赖模块均为全新假模块,
通过 mock.patch.dict 注入并在加载结束后自动恢复 sys.modules。
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"
_SYNTHETIC_PACKAGE = "_ut_msmemscope_package_init"


def _make_dependencies():
    """构造一组全新的假依赖模块(不读取/修改任何真实模块)"""
    native = types.ModuleType(f"{_SYNTHETIC_PACKAGE}._msmemscope")
    for name in ("_watcher", "_tracer", "start", "stop", "step", "config", "_enable_npu_sanitizer"):
        setattr(native, name, MagicMock(name=name))

    analyzer = types.ModuleType(f"{_SYNTHETIC_PACKAGE}.analyzer")
    analyzer.__path__ = []
    for name in ("analyze", "list_analyzers", "get_analyzer_config", "check_leaks", "check_inefficient"):
        setattr(analyzer, name, MagicMock(name=name))

    hijacker = types.ModuleType(f"{_SYNTHETIC_PACKAGE}.hijacker")
    hijacker.__path__ = []
    manager_mod = types.ModuleType(f"{_SYNTHETIC_PACKAGE}.hijacker.hijack_manager")
    manager_mod.memscope_hijack_manager = MagicMock(name="memscope_hijack_manager")
    hijacker.hijack_manager = manager_mod

    record_mod = types.ModuleType(f"{_SYNTHETIC_PACKAGE}.record_function")
    record_mod.RecordFunction = MagicMock(name="RecordFunction")

    snapshot_mod = types.ModuleType(f"{_SYNTHETIC_PACKAGE}.take_snapshot")
    snapshot_mod.TakeSnapshot = MagicMock(name="TakeSnapshot")
    snapshot_mod.take_snapshot = MagicMock(name="take_snapshot")

    dependencies = {
        native.__name__: native,
        analyzer.__name__: analyzer,
        hijacker.__name__: hijacker,
        manager_mod.__name__: manager_mod,
        record_mod.__name__: record_mod,
        snapshot_mod.__name__: snapshot_mod,
    }
    return dependencies


def _load_package_init():
    """以合成包名加载顶层 __init__.py, 加载完成后 sys.modules 自动恢复"""
    package = types.ModuleType(_SYNTHETIC_PACKAGE)
    package.__path__ = [str(_SRC)]
    dependencies = _make_dependencies()
    with patch.dict(sys.modules, {_SYNTHETIC_PACKAGE: package, **dependencies}):
        spec = importlib.util.spec_from_file_location(
            _SYNTHETIC_PACKAGE,
            str(_SRC / "__init__.py"),
            submodule_search_locations=[str(_SRC)],
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SYNTHETIC_PACKAGE] = module
        spec.loader.exec_module(module)
    return module, dependencies


class TestPackageInit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package, cls.dependencies = _load_package_init()
        cls.native = cls.dependencies[f"{_SYNTHETIC_PACKAGE}._msmemscope"]
        cls.manager = cls.dependencies[
            f"{_SYNTHETIC_PACKAGE}.hijacker.hijack_manager"].memscope_hijack_manager

    def setUp(self):
        self.manager.reset_mock()
        self.native._enable_npu_sanitizer.reset_mock()

    def test_module_exports_native_tracer_and_watcher(self):
        self.assertIs(self.package.tracer, self.native._tracer)
        self.assertIs(self.package.watcher, self.native._watcher)
        self.assertIs(self.package.start, self.native.start)
        self.assertIs(self.package.RecordFunction,
                      self.dependencies[f"{_SYNTHETIC_PACKAGE}.record_function"].RecordFunction)
        self.assertIs(self.package.TakeSnapshot,
                      self.dependencies[f"{_SYNTHETIC_PACKAGE}.take_snapshot"].TakeSnapshot)

    def test_init_framework_hooks_delegates_to_manager(self):
        result = self.package.init_framework_hooks("vllm_ascend", "0.9.0", "worker", "decompose")
        self.manager.init_framework_hooks.assert_called_once_with(
            "vllm_ascend", "0.9.0", "worker", "decompose")
        self.assertIs(result, self.manager.init_framework_hooks.return_value)

    def test_cleanup_framework_hooks_delegates_to_manager(self):
        result = self.package.cleanup_framework_hooks()
        self.manager.cleanup_framework_hooks.assert_called_once_with()
        self.assertIs(result, self.manager.cleanup_framework_hooks.return_value)

    def test_enable_npu_sanitizer_calls_native_and_torch_npu(self):
        torch_npu = types.ModuleType("torch_npu")
        torch_npu.__path__ = []
        npu = types.ModuleType("torch_npu.npu")
        torch_npu.npu = npu
        sanitizer = types.ModuleType("torch_npu.npu._sanitizer")
        sanitizer.enable_npu_sanitizer = MagicMock(name="enable_npu_sanitizer")
        npu._sanitizer = sanitizer

        with patch.dict(sys.modules, {"torch_npu": torch_npu, "torch_npu.npu": npu}):
            self.package.enable_npu_sanitizer()

        sanitizer.enable_npu_sanitizer.assert_called_once_with()
        self.native._enable_npu_sanitizer.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
