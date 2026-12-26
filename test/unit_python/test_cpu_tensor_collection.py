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
cpu_tensor_collection 单元测试: CPU tensor hook 注册/回调/dedup/lifecycle

运行: cd test/unit_python && python -m unittest -v test_cpu_tensor_collection
不依赖 torch/_msmemscope 编译产物(通过 sys.modules mock 注入)
"""

import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "python", "msmemscope")


def _get_or_create_module(name):
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


def _load_module():
    """mock torch, _msmemscope, hijacker, 加载 cpu_tensor_collection.py"""
    # mock torch
    torch_mod = types.ModuleType("torch")
    class FakeTensor:
        pass
    torch_mod.Tensor = FakeTensor
    torch_mod.is_tensor = staticmethod(lambda t: isinstance(t, FakeTensor))
    sys.modules["torch"] = torch_mod

    # mock msmemscope package tree
    _get_or_create_module("msmemscope").__path__ = []
    _get_or_create_module("msmemscope.hijacker").__path__ = []

    # mock _msmemscope._report_cpu_tensor
    mscore = _get_or_create_module("msmemscope._msmemscope")
    mscore._report_cpu_tensor = MagicMock(return_value=True)

    # mock hijack_utility
    hijack_util = types.ModuleType("msmemscope.hijacker.hijack_utility")
    hijack_util.POST_HOOK = 2
    hijack_util.hijacker = MagicMock(return_value="handler_001")
    hijack_util.release = MagicMock()
    sys.modules["msmemscope.hijacker.hijack_utility"] = hijack_util

    spec = importlib.util.spec_from_file_location(
        "msmemscope.cpu_tensor_collection", os.path.join(_SRC, "cpu_tensor_collection.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.cpu_tensor_collection"] = module
    spec.loader.exec_module(module)
    return module


_mod = _load_module()
_TORCH_FAKE = sys.modules["torch"]  # 本文件注入的 fake torch(discover 单进程模式下可能被后导入文件替换)
_FakeTensor = _TORCH_FAKE.Tensor
_hijacker = sys.modules["msmemscope.hijacker.hijack_utility"].hijacker
_release = sys.modules["msmemscope.hijacker.hijack_utility"].release
_report = sys.modules["msmemscope._msmemscope"]._report_cpu_tensor


def _cpu_tensor(ptr=0x1000, nbytes=1024):
    t = _FakeTensor()
    storage = MagicMock()
    storage.data_ptr.return_value = ptr
    storage.nbytes.return_value = nbytes
    t.untyped_storage = MagicMock(return_value=storage)
    t.device = types.SimpleNamespace(type="cpu")
    return t


def _npu_tensor():
    t = _FakeTensor()
    t.device = types.SimpleNamespace(type="npu")
    return t


class TestCpuTensorCollection(unittest.TestCase):
    def setUp(self):
        # discover 单进程模式下, 后导入的测试文件(如 test_optimizer_step_hook)会在
        # import 期替换 sys.modules["torch"]; 被测源码 _torch() 是调用期惰性 import,
        # 此处把 torch 钉回本文件注入的 fake, 保证 isinstance/属性语义成立
        self._saved_torch = sys.modules.get("torch")
        sys.modules["torch"] = _TORCH_FAKE
        _mod._cpu_blocks.clear()
        _mod._handlers.clear()
        _mod._pending_enable = False
        _mod._torch_npu_hook = None
        _mod._EXCLUDED_TENSOR_TYPES = None
        sys.modules.pop("torch_npu", None)  # 清理上个用例注入的假 torch_npu
        _report.reset_mock()
        _report.side_effect = None
        _report.return_value = True
        _hijacker.reset_mock()
        _hijacker.side_effect = None
        _release.reset_mock()
        _release.side_effect = None

    def tearDown(self):
        # 恢复 setUp 前的 torch 现场(逐文件子进程模式下为同一个对象, 无实际变化)
        if self._saved_torch is not None:
            sys.modules["torch"] = self._saved_torch
        else:
            sys.modules.pop("torch", None)

    # --- enable / disable ---

    def test_enable_disable(self):
        # npu 就绪(mock): enable 立即注册, 不走 1s 延迟线程
        with patch.object(_mod, "_npu_initialized", return_value=True):
            expected = 3 + len(_mod._CPU_TENSOR_FACTORIES)
            _mod.enable_cpu_tensor_collect()
            self.assertEqual(len(_mod._handlers), expected)
            self.assertEqual(_hijacker.call_count, expected)
            self.assertFalse(_mod._pending_enable)
            # idempotent: 已注册早退
            _mod.enable_cpu_tensor_collect()
            self.assertEqual(_hijacker.call_count, expected)

        _mod.disable_cpu_tensor_collect()
        self.assertEqual(len(_mod._handlers), 0)
        self.assertEqual(len(_mod._cpu_blocks), 0)
        self.assertEqual(_release.call_count, 3 + len(_mod._CPU_TENSOR_FACTORIES))

    # --- _is_cpu_tensor ---

    def test_is_cpu_tensor(self):
        self.assertTrue(_mod._is_cpu_tensor(_cpu_tensor()))
        self.assertFalse(_mod._is_cpu_tensor(_npu_tensor()))
        self.assertFalse(_mod._is_cpu_tensor(42))

    def test_is_cpu_tensor_excludes_fake_and_functional(self):
        class FakeTensorSub(_FakeTensor):
            pass

        class FunctionalTensorSub(_FakeTensor):
            pass

        with patch.object(_mod, "_excluded_tensor_types", return_value=(FakeTensorSub, FunctionalTensorSub)):
            fake = FakeTensorSub()
            fake.device = types.SimpleNamespace(type="cpu")
            functional = FunctionalTensorSub()
            functional.device = types.SimpleNamespace(type="cpu")
            self.assertFalse(_mod._is_cpu_tensor(fake))
            self.assertFalse(_mod._is_cpu_tensor(functional))
            self.assertTrue(_mod._is_cpu_tensor(_cpu_tensor()))
            self.assertIs(_mod._on_cpu_tensor_created(fake), fake)
            _report.assert_not_called()

    def test_excluded_tensor_types_resolution(self):
        torch_subclasses = types.ModuleType("torch._subclasses")
        fake_mod = types.ModuleType("torch._subclasses.fake_tensor")
        functional_mod = types.ModuleType("torch._subclasses.functional_tensor")

        class FakeTensorSub(_FakeTensor):
            pass

        class FunctionalTensorSub(_FakeTensor):
            pass

        fake_mod.FakeTensor = FakeTensorSub
        functional_mod.FunctionalTensor = FunctionalTensorSub
        torch_subclasses.fake_tensor = fake_mod
        torch_subclasses.functional_tensor = functional_mod
        sys.modules["torch._subclasses"] = torch_subclasses
        sys.modules["torch._subclasses.fake_tensor"] = fake_mod
        sys.modules["torch._subclasses.functional_tensor"] = functional_mod
        self.addCleanup(sys.modules.pop, "torch._subclasses.fake_tensor", None)
        self.addCleanup(sys.modules.pop, "torch._subclasses.functional_tensor", None)
        self.addCleanup(sys.modules.pop, "torch._subclasses", None)

        self.assertEqual(_mod._excluded_tensor_types(), (FakeTensorSub, FunctionalTensorSub))

    def test_excluded_tensor_types_missing_modules(self):
        with patch.object(_mod, "_load_tensor_type", return_value=None):
            self.assertEqual(_mod._excluded_tensor_types(), ())

    # --- _on_cpu_tensor_created ---

    def test_on_cpu_tensor_created(self):
        t = _cpu_tensor(ptr=0x2000, nbytes=4096)
        self.assertIs(_mod._on_cpu_tensor_created(t), t)
        _report.assert_called_once()
        self.assertIn(0x2000, _mod._cpu_blocks)

        # skip non-cpu / zero-ptr
        _mod._on_cpu_tensor_created(_npu_tensor())
        _mod._on_cpu_tensor_created(_cpu_tensor(ptr=0, nbytes=0))
        self.assertEqual(_report.call_count, 1)  # no new calls

        # same-ptr dedup in Python channel
        t2 = _cpu_tensor(ptr=0x2000, nbytes=4096)
        _mod._on_cpu_tensor_created(t2)
        self.assertEqual(_report.call_count, 1)  # still 1, dedup skipped

        # cross-channel dedup: C++ returns False -> no finalize attached
        _report.return_value = False
        t3 = _cpu_tensor(ptr=0x3000, nbytes=1024)
        _mod._on_cpu_tensor_created(t3)
        self.assertNotIn(0x3000, _mod._cpu_blocks)

    # --- _on_storage_freed ---

    def test_on_storage_freed(self):
        t = _cpu_tensor(ptr=0x4000, nbytes=8192)
        _mod._on_cpu_tensor_created(t)
        _report.reset_mock()

        # normal free
        _mod._on_storage_freed(0x4000)
        _report.assert_called_once_with(0x4000, 8192, False, "")
        self.assertNotIn(0x4000, _mod._cpu_blocks)

        # unknown addr noop
        _report.reset_mock()
        _mod._on_storage_freed(0xDEAD)
        _report.assert_not_called()

    # --- exception safety ---

    def test_exception_safe(self):
        _report.side_effect = RuntimeError("boom")
        t = _cpu_tensor(ptr=0x5000, nbytes=1024)
        self.assertIs(_mod._on_cpu_tensor_created(t), t)

    def test_on_storage_freed_report_failure_warns(self):
        # FREE 上报抛异常 -> 仅打印 Warning, 不抛出; 块仍被移除
        _mod._on_cpu_tensor_created(_cpu_tensor(ptr=0x7000, nbytes=64))
        _report.reset_mock()
        _report.side_effect = RuntimeError("boom")
        _mod._on_storage_freed(0x7000)
        self.assertNotIn(0x7000, _mod._cpu_blocks)
        _report.assert_called_once_with(0x7000, 64, False, "")

    def test_torch_imported_exception_returns_false(self):
        # 模块探测过程抛异常 -> 返回 False 而不是向上传播
        self.assertIn("torch", sys.modules)
        with patch.object(_mod, "_module_importing", side_effect=RuntimeError("boom")):
            self.assertFalse(_mod._torch_imported())

    def test_npu_initialized_exception_returns_false(self):
        with patch.object(_mod, "_torch_imported", side_effect=RuntimeError("boom")):
            self.assertFalse(_mod._npu_initialized())

    # --- _on_torch_npu_imported ---

    def test_on_torch_npu_imported_registers(self):
        # torch_npu 导入完成回调: 直接注册全部 hook
        _mod._on_torch_npu_imported(None)
        self.assertEqual(len(_mod._handlers), 3 + len(_mod._CPU_TENSOR_FACTORIES))
        self.assertFalse(_mod._pending_enable)

    # --- _install_torch_npu_hook ---

    def test_install_torch_npu_hook_already_installed(self):
        _mod._torch_npu_hook = "existing_hook"
        _mod._install_torch_npu_hook()  # 已安装: 幂等早退
        self.assertEqual(_mod._torch_npu_hook, "existing_hook")
        _hijacker.assert_not_called()

    def test_install_torch_npu_hook_skips_mid_import(self):
        # torch_npu 正在导入(__spec__._initializing=True): 不装 hook, 交给轮询线程
        fake_npu = types.ModuleType("torch_npu")
        fake_npu.__spec__ = types.SimpleNamespace(_initializing=True)
        sys.modules["torch_npu"] = fake_npu
        self.addCleanup(sys.modules.pop, "torch_npu", None)
        _mod._install_torch_npu_hook()
        self.assertIsNone(_mod._torch_npu_hook)
        _hijacker.assert_not_called()

    def test_install_torch_npu_hook_hijacker_failure_warns(self):
        # hijacker 注册抛异常 -> 打印 Warning, hook 保持未安装
        _hijacker.side_effect = RuntimeError("hijack boom")
        _mod._install_torch_npu_hook()
        self.assertIsNone(_mod._torch_npu_hook)

    # --- _register_handlers ---

    def test_register_handlers_idempotent(self):
        _mod._register_handlers()
        expected = 3 + len(_mod._CPU_TENSOR_FACTORIES)
        self.assertEqual(len(_mod._handlers), expected)
        _hijacker.reset_mock()
        _mod._register_handlers()  # 已注册: 早退
        _hijacker.assert_not_called()
        self.assertEqual(len(_mod._handlers), expected)

    def test_register_handlers_partial_failure_keeps_registered(self):
        # 单个目标注册失败仅打印 Warning, 其余已注册的保留
        def _flaky_hijacker(**kwargs):
            if kwargs.get("function") == "randn":
                raise RuntimeError("hijack randn boom")
            return "handler_%s" % kwargs.get("function")

        _hijacker.side_effect = _flaky_hijacker
        _mod._pending_enable = True
        _mod._register_handlers()
        expected = 3 + len(_mod._CPU_TENSOR_FACTORIES)
        self.assertEqual(len(_mod._handlers), expected - 1)
        self.assertFalse(_mod._pending_enable)

    def test_register_handlers_syncs_device_constructors_with_wrapped_pairs(self):
        # 记录替换前后的函数对象对
        orig_tensor = object()
        orig_arange = object()
        wrapper_tensor = object()
        wrapper_arange = object()
        _TORCH_FAKE.tensor = orig_tensor
        _TORCH_FAKE.arange = orig_arange
        self.addCleanup(lambda: delattr(_TORCH_FAKE, "tensor"))
        self.addCleanup(lambda: delattr(_TORCH_FAKE, "arange"))

        def _replace_hijacker(**kwargs):
            func = kwargs.get("function")
            if func == "tensor":
                _TORCH_FAKE.tensor = wrapper_tensor
            elif func == "arange":
                _TORCH_FAKE.arange = wrapper_arange
            return "handler_%s" % func

        _hijacker.side_effect = _replace_hijacker
        with patch.object(_mod, "_sync_torch_device_constructors") as sync:
            _mod._register_handlers()
        sync.assert_called_once()
        pairs = sync.call_args[0][0]
        self.assertIn((wrapper_tensor, orig_tensor), pairs)
        self.assertIn((wrapper_arange, orig_arange), pairs)

    def _install_fake_device_module(self, get_device_constructors):
        torch_utils = types.ModuleType("torch.utils")
        device_mod = types.ModuleType("torch.utils._device")
        device_mod._device_constructors = get_device_constructors
        torch_utils._device = device_mod
        sys.modules["torch.utils"] = torch_utils
        sys.modules["torch.utils._device"] = device_mod
        _TORCH_FAKE.utils = torch_utils
        self.addCleanup(sys.modules.pop, "torch.utils._device", None)
        self.addCleanup(sys.modules.pop, "torch.utils", None)
        self.addCleanup(lambda: delattr(_TORCH_FAKE, "utils"))

    def test_sync_device_constructors_replaces_only_present_wrappers(self):
        # 只替换集合内已有 wrapper
        wrapper = object()
        original = object()
        preexisting_original = object()
        method_wrapper = object()
        method_original = object()
        non_device_wrapper = object()
        non_device_original = object()
        constructors = {wrapper, preexisting_original}
        self._install_fake_device_module(lambda: constructors)

        _mod._sync_torch_device_constructors([
            (wrapper, original),
            (object(), preexisting_original),
            (method_wrapper, method_original),
            (non_device_wrapper, non_device_original),
        ])
        self.assertNotIn(wrapper, constructors)
        self.assertIn(original, constructors)
        self.assertIn(preexisting_original, constructors)
        self.assertNotIn(method_wrapper, constructors)
        self.assertNotIn(method_original, constructors)
        self.assertNotIn(non_device_wrapper, constructors)
        self.assertNotIn(non_device_original, constructors)

    def test_sync_device_constructors_best_effort(self):
        # 内部结构缺失时不抛异常
        _mod._sync_torch_device_constructors([(object(), object())])

    def test_sync_device_constructors_swallows_constructor_error(self):
        # 构造器集合抛异常时不抛
        def _raise():
            raise RuntimeError("boom")

        self._install_fake_device_module(_raise)
        _mod._sync_torch_device_constructors([(object(), object())])

    # --- _deferred_enable (直接调用, 不起线程, 手工控制 _pending_enable) ---

    def test_deferred_enable_npu_ready_break(self):
        # 轮询首查 npu 就绪 -> break 并注册
        _mod._pending_enable = True
        with patch.object(_mod, "_npu_initialized", return_value=True):
            _mod._deferred_enable()
        self.assertEqual(len(_mod._handlers), 3 + len(_mod._CPU_TENSOR_FACTORIES))
        self.assertFalse(_mod._pending_enable)

    def test_deferred_enable_pure_cpu_grace_break(self):
        # 纯 CPU 模式: torch 已导入且 torch_npu 始终缺席, 宽限期到期后注册
        _mod._pending_enable = True
        with patch.object(_mod, "_npu_initialized", return_value=False), \
                patch.object(_mod, "_torch_imported", return_value=True), \
                patch.object(_mod, "_PURE_CPU_GRACE", 0.05):
            _mod._deferred_enable()
        self.assertEqual(len(_mod._handlers), 3 + len(_mod._CPU_TENSOR_FACTORIES))
        self.assertFalse(_mod._pending_enable)

    def test_deferred_enable_aborted_when_pending_cleared(self):
        # disable 抢先清了 _pending_enable -> 直接返回, 不注册
        _mod._pending_enable = False
        _mod._deferred_enable()
        self.assertEqual(len(_mod._handlers), 0)
        _hijacker.assert_not_called()

    def test_deferred_enable_aborted_when_handlers_exist(self):
        # 其他通道(如 on_device_ready)已注册 -> 不重复注册
        _mod._pending_enable = True
        _mod._handlers.append("existing_handler")
        _mod._deferred_enable()
        self.assertEqual(_mod._handlers, ["existing_handler"])
        self.assertTrue(_mod._pending_enable)
        _hijacker.assert_not_called()

    # --- enable_cpu_tensor_collect 延迟路径 ---

    def test_enable_deferred_when_npu_not_ready(self):
        # npu 未就绪: 安装 torch_npu 导入 hook 并启动延迟线程(不起真线程)
        self.assertFalse(_mod._npu_initialized())
        with patch.object(_mod, "threading", MagicMock()) as mthread:
            _mod.enable_cpu_tensor_collect()
            mthread.Thread.assert_called_once()
            thread_kwargs = mthread.Thread.call_args[1]
            self.assertIs(thread_kwargs["target"], _mod._deferred_enable)
            self.assertTrue(thread_kwargs["daemon"])
            mthread.Thread.return_value.start.assert_called_once()
        self.assertTrue(_mod._pending_enable)
        self.assertEqual(_mod._torch_npu_hook, "handler_001")
        self.assertEqual(len(_mod._handlers), 0)

        # 已 pending: 重复 enable 早退, 不再装 hook/起线程
        with patch.object(_mod, "threading", MagicMock()) as mthread2:
            _hijacker.reset_mock()
            _mod.enable_cpu_tensor_collect()
            mthread2.Thread.assert_not_called()
            _hijacker.assert_not_called()

    # --- on_device_ready ---

    def test_on_device_ready_registers_immediately(self):
        # C++ set_device 完成回调: 清 pending 并立即注册
        _mod._pending_enable = True
        _mod.on_device_ready()
        self.assertFalse(_mod._pending_enable)
        self.assertEqual(len(_mod._handlers), 3 + len(_mod._CPU_TENSOR_FACTORIES))
        # 重复调用幂等
        _hijacker.reset_mock()
        _mod.on_device_ready()
        _hijacker.assert_not_called()

    # --- disable_cpu_tensor_collect ---

    def test_disable_releases_handlers_and_import_hook(self):
        _mod._register_handlers()
        _mod._torch_npu_hook = "handler_001"
        _mod._pending_enable = True
        _mod.disable_cpu_tensor_collect()
        self.assertEqual(len(_mod._handlers), 0)
        self.assertEqual(_release.call_count, 3 + len(_mod._CPU_TENSOR_FACTORIES) + 1)
        self.assertIsNone(_mod._torch_npu_hook)
        self.assertFalse(_mod._pending_enable)

    def test_disable_release_failure_warns(self):
        # handler 释放与 torch_npu hook 释放均抛异常: 仅打印 Warning, 状态照常清理
        _mod._handlers.extend(["h1", "h2"])
        _mod._torch_npu_hook = "np_hook"
        _release.side_effect = RuntimeError("release boom")
        _mod.disable_cpu_tensor_collect()
        self.assertEqual(_release.call_count, 3)
        self.assertEqual(len(_mod._handlers), 0)
        self.assertIsNone(_mod._torch_npu_hook)

    def test_disable_flushes_pending_blocks(self):
        # _cpu_blocks 有残留: disable 时逐块补报 FREE 后清空(start/stop 循环不残留脏地址)
        _mod._on_cpu_tensor_created(_cpu_tensor(ptr=0x6000, nbytes=128))
        _mod._on_cpu_tensor_created(_cpu_tensor(ptr=0x6001, nbytes=256))
        _report.reset_mock()
        _mod.disable_cpu_tensor_collect()
        freed = sorted(c.args[:2] for c in _report.call_args_list)
        self.assertEqual(freed, [(0x6000, 128), (0x6001, 256)])
        for c in _report.call_args_list:
            self.assertFalse(c.args[2])  # is_free
            self.assertEqual(c.args[3], "")  # FREE 上报不带栈
        self.assertEqual(len(_mod._cpu_blocks), 0)

    def test_disable_with_no_state_is_noop(self):
        _mod.disable_cpu_tensor_collect()
        _release.assert_not_called()
        self.assertEqual(len(_mod._cpu_blocks), 0)


if __name__ == "__main__":
    unittest.main()
