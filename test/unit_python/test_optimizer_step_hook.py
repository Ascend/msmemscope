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
optimizer_step_hook 单元测试: DTensor 适配(FSDP2 参数/梯度/优化器状态)

运行: cd test/unit_python && python -m unittest -v test_optimizer_step_hook
不依赖 torch 安装与 _msmemscope 编译产物(通过 sys.modules mock 注入)
"""

import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "python", "msmemscope")


def _get_or_create_module(name):
    """获取或创建 mock 模块(与其他测试文件共存,避免互相覆盖 sys.modules)"""
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


def _load_optimizer_step_hook():
    """mock torch 与 _msmemscope, 以独立模块加载 optimizer_step_hook.py"""
    msmemscope_pkg = _get_or_create_module("msmemscope")
    msmemscope_pkg.__path__ = []
    mscore = _get_or_create_module("msmemscope._msmemscope")
    if not hasattr(mscore, "_describer"):
        mscore._describer = MagicMock()  # describe.py 依赖

    # optimizer_step_hook 依赖 describe(分级标签常量), 先加载并注册到 sys.modules
    spec = importlib.util.spec_from_file_location(
        "msmemscope.describe", os.path.join(_SRC, "describe.py"))
    desc_module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.describe"] = desc_module
    spec.loader.exec_module(desc_module)

    torch_mod = types.ModuleType("torch")

    class _Tensor:
        """模拟 torch.Tensor, 仅用于 isinstance 判断"""

    torch_mod.Tensor = _Tensor
    torch_mod.is_tensor = staticmethod(lambda t: isinstance(t, _Tensor))
    optim_mod = types.ModuleType("torch.optim")
    optim_mod.Optimizer = type("Optimizer", (), {})
    optim_impl = types.ModuleType("torch.optim.optimizer")
    optim_impl.register_optimizer_step_post_hook = MagicMock()
    torch_mod.optim = optim_mod
    sys.modules["torch"] = torch_mod
    sys.modules["torch.optim"] = optim_mod
    sys.modules["torch.optim.optimizer"] = optim_impl

    spec = importlib.util.spec_from_file_location(
        "msmemscope.optimizer_step_hook", os.path.join(_SRC, "optimizer_step_hook.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.optimizer_step_hook"] = module
    spec.loader.exec_module(module)
    return module


_mod = _load_optimizer_step_hook()
_DESC = sys.modules["msmemscope.describe"]
_TorchTensor = sys.modules["torch"].Tensor


class FakeTensor(_TorchTensor):
    """模拟普通 NPU 张量"""

    def __init__(self, device="npu:0", ptr=0x1000):
        self._device = device
        self._ptr = ptr

    @property
    def device(self):
        return self._device

    def data_ptr(self):
        return self._ptr


class FakeDTensor(_TorchTensor):
    """模拟 DTensor: 以 _local_tensor 承载实际存储, grad 与 nn.Parameter 语义一致默认为 None"""

    def __init__(self, local):
        self._local_tensor = local
        self.grad = None


class TestToLocalTensor(unittest.TestCase):
    """分布式张量本地化"""

    def test_dtensor_returns_local(self):
        local = FakeTensor(ptr=0x100)
        self.assertIs(_mod._to_local_tensor(FakeDTensor(local)), local)

    def test_plain_tensor_unchanged(self):
        tensor = FakeTensor(ptr=0x200)
        self.assertIs(_mod._to_local_tensor(tensor), tensor)

    def test_non_tensor_local_falls_back(self):
        weird = FakeTensor(ptr=0x300)
        weird._local_tensor = "not-a-tensor"
        self.assertIs(_mod._to_local_tensor(weird), weird)


class TestAppendTensorInfo(unittest.TestCase):
    """npu 判定与地址上报"""

    def test_npu_tensor_appended(self):
        info = []
        _mod.append_tensor_info(info, FakeTensor(ptr=0x400), [("weight", _DESC.DETAIL_1)])
        self.assertEqual(info, [(0x400, [("weight", _DESC.DETAIL_1)])])

    def test_cpu_tensor_skipped(self):
        info = []
        _mod.append_tensor_info(info, FakeTensor(device="cpu", ptr=0x400), [("weight", _DESC.DETAIL_1)])
        self.assertEqual(info, [])

    def test_dtensor_uses_local_ptr(self):
        info = []
        _mod.append_tensor_info(info, FakeDTensor(FakeTensor(ptr=0x500)), [("gradient", _DESC.DETAIL_1)])
        self.assertEqual(info, [(0x500, [("gradient", _DESC.DETAIL_1)])])


class TestProcessParam(unittest.TestCase):
    """FSDP2 场景: DTensor 参数/梯度/优化器状态"""

    def test_dtensor_param_grad_state(self):
        param = FakeDTensor(FakeTensor(ptr=0x100))
        param.grad = FakeDTensor(FakeTensor(ptr=0x200))
        opt = types.SimpleNamespace(state={
            param: {
                "step": FakeTensor(ptr=0x300),
                "exp_avg": FakeDTensor(FakeTensor(ptr=0x400)),
            }
        })
        info = []
        _mod.process_param(info, param, opt)
        self.assertEqual(info, [
            (0x100, [("weight", _DESC.DETAIL_1)]),
            (0x200, [("gradient", _DESC.DETAIL_1)]),
            (0x300, [("optimizer_state", _DESC.DETAIL_1)]),
            (0x400, [("optimizer_state", _DESC.DETAIL_1)]),
        ])

    def test_no_grad_no_state(self):
        param = FakeDTensor(FakeTensor(ptr=0x100))
        opt = types.SimpleNamespace(state={})
        info = []
        _mod.process_param(info, param, opt)
        self.assertEqual(info, [(0x100, [("weight", _DESC.DETAIL_1)])])


class TestGlobalOptimizerStepHook(unittest.TestCase):
    """step 钩子整体行为: 地址直标走 describe.py 内部接口(与 taggers 一致)"""

    def test_describe_addr_called(self):
        describer = sys.modules["msmemscope._msmemscope"]._describer
        describer.reset_mock()
        param = FakeDTensor(FakeTensor(ptr=0x100))
        opt = types.SimpleNamespace(param_groups=[{"params": [param]}], state={})
        _mod.global_optimizer_step_hook(opt, (), {})
        describer.describe_addr.assert_called_once_with(0x100, [("weight", _DESC.DETAIL_1)])


class TestOptimizerStepHookLifecycle(unittest.TestCase):
    """enable/disable/__del__ 生命周期与模块级转发函数"""

    def setUp(self):
        self.reg = _mod.register_optimizer_step_post_hook
        self.reg.reset_mock()
        self.reg.side_effect = None
        # 模块级单例初始状态: 未启用、无 handle
        self.assertIsNone(_mod.optimizer_step_hook.global_handle)
        self.assertFalse(_mod.optimizer_step_hook.enabled)

    def tearDown(self):
        # 模块级单例复位, 不影响其他用例
        _mod.optimizer_step_hook.global_handle = None
        _mod.optimizer_step_hook.enabled = False

    def test_enable_registers_and_sets_flag(self):
        hook = _mod.OptimizerStepHook()
        hook.enable()
        self.reg.assert_called_once_with(_mod.global_optimizer_step_hook)
        self.assertTrue(hook.enabled)
        self.assertIs(hook.global_handle, self.reg.return_value)

    def test_enable_repeated_overwrites_handle(self):
        # 重复 enable: torch 侧会注册两个 hook, 后者覆盖 handle
        handle1, handle2 = MagicMock(), MagicMock()
        self.reg.side_effect = [handle1, handle2]
        hook = _mod.OptimizerStepHook()
        hook.enable()
        hook.enable()
        self.assertEqual(self.reg.call_count, 2)
        self.assertIs(hook.global_handle, handle2)
        self.assertTrue(hook.enabled)

    def test_disable_without_handle_early_returns(self):
        hook = _mod.OptimizerStepHook()
        hook.enabled = True
        hook.disable()
        self.assertFalse(hook.enabled)
        self.reg.return_value.remove.assert_not_called()

    def test_disable_releases_handle(self):
        hook = _mod.OptimizerStepHook()
        hook.enable()
        hook.disable()
        self.reg.return_value.remove.assert_called_once()
        self.assertFalse(hook.enabled)

    def test_del_disables_when_enabled(self):
        # enabled 状态下析构 -> 自动 disable(mock sys.is_finalizing 固定测试时机)
        hook = _mod.OptimizerStepHook()
        hook.enable()
        fake_sys = MagicMock()
        fake_sys.is_finalizing.return_value = False
        with patch.object(_mod, "sys", fake_sys):
            hook.__del__()
        self.reg.return_value.remove.assert_called_once()
        self.assertFalse(hook.enabled)

    def test_del_skips_when_finalizing(self):
        # 解释器退出阶段 -> 不再触发 disable
        hook = _mod.OptimizerStepHook()
        hook.enable()
        fake_sys = MagicMock()
        fake_sys.is_finalizing.return_value = True
        with patch.object(_mod, "sys", fake_sys):
            hook.__del__()
        self.reg.return_value.remove.assert_not_called()
        self.assertTrue(hook.enabled)

    def test_module_level_forward(self):
        # 模块级转发函数作用于单例 optimizer_step_hook
        inst = _mod.optimizer_step_hook
        _mod.enable_optimizer_step_hook()
        self.assertTrue(inst.enabled)
        self.assertIs(inst.global_handle, self.reg.return_value)
        _mod.disable_optimizer_step_hook()
        self.assertFalse(inst.enabled)
        self.reg.return_value.remove.assert_called_once()


if __name__ == "__main__":
    unittest.main()
