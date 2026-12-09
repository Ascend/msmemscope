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
不依赖 _msmemscope 编译产物(通过 sys.modules mock 注入依赖模块)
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


def _load_package_init():
    native = _get_or_create_module("msmemscope._msmemscope")
    for name in ("_watcher", "_tracer", "start", "stop", "step", "config", "_enable_npu_sanitizer"):
        setattr(native, name, MagicMock(name=name))

    analyzer = _get_or_create_module("msmemscope.analyzer")
    for name in ("analyze", "list_analyzers", "get_analyzer_config", "check_leaks", "check_inefficient"):
        setattr(analyzer, name, MagicMock(name=name))

    hijacker = _get_or_create_module("msmemscope.hijacker")
    hijacker.__path__ = []
    manager_mod = _get_or_create_module("msmemscope.hijacker.hijack_manager")
    manager_mod.memscope_hijack_manager = MagicMock(name="memscope_hijack_manager")

    record_mod = _get_or_create_module("msmemscope.record_function")
    record_mod.RecordFunction = MagicMock(name="RecordFunction")

    snapshot_mod = _get_or_create_module("msmemscope.take_snapshot")
    snapshot_mod.TakeSnapshot = MagicMock(name="TakeSnapshot")
    snapshot_mod.take_snapshot = MagicMock(name="take_snapshot")

    spec = importlib.util.spec_from_file_location(
        "msmemscope",
        str(_SRC / "__init__.py"),
        submodule_search_locations=[str(_SRC)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope"] = module
    spec.loader.exec_module(module)
    return module


class TestPackageInit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.package = _load_package_init()
        cls.native = sys.modules["msmemscope._msmemscope"]
        cls.manager = sys.modules["msmemscope.hijacker.hijack_manager"].memscope_hijack_manager

    def setUp(self):
        self.manager.reset_mock()
        self.native._enable_npu_sanitizer.reset_mock()

    def test_module_exports_native_tracer_and_watcher(self):
        self.assertIs(self.package.tracer, self.native._tracer)
        self.assertIs(self.package.watcher, self.native._watcher)
        self.assertIs(self.package.start, self.native.start)
        self.assertIs(self.package.RecordFunction,
                      sys.modules["msmemscope.record_function"].RecordFunction)
        self.assertIs(self.package.TakeSnapshot,
                      sys.modules["msmemscope.take_snapshot"].TakeSnapshot)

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
        torch_npu = _get_or_create_module("torch_npu")
        torch_npu.__path__ = []
        npu = _get_or_create_module("torch_npu.npu")
        sanitizer = types.ModuleType("torch_npu.npu._sanitizer")
        sanitizer.enable_npu_sanitizer = MagicMock(name="enable_npu_sanitizer")
        npu._sanitizer = sanitizer

        self.package.enable_npu_sanitizer()

        sanitizer.enable_npu_sanitizer.assert_called_once_with()
        self.native._enable_npu_sanitizer.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
