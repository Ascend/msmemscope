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
taggers 单元测试: 框架维度组织的地址直标器(VllmAscendTaggers)

运行: cd test/unit_python && python -m unittest -v test_taggers
不依赖 _msmemscope 编译产物与 torch_npu(通过 sys.modules mock 注入 _describer)
"""

import importlib.util
import io
import gc
import os
import sys
import types
import unittest
import weakref
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "python", "msmemscope")


class FakeTensor:
    """模拟 torch.Tensor 的最小对象: 仅提供 data_ptr"""

    def __init__(self, addr, device="npu:0", grad=None, main_grad=None):
        self._addr = addr
        self.device = device
        self.grad = grad
        self.main_grad = main_grad

    def data_ptr(self):
        return self._addr


class FakeModule:
    """模拟 nn.Module: 参数/buffer/lora 结构"""

    def __init__(self, params=None, buffers=None, modules=None):
        self._params = params or []
        self._buffers = buffers or []
        self._modules = modules or []
        self.lora_a = None
        self.lora_b = None

    def named_parameters(self):
        for name, param in self._params:
            yield name, param

    def named_buffers(self):
        for name, buf in self._buffers:
            yield name, buf

    def named_modules(self):
        yield "", self
        for name, module in self._modules:
            yield name, module


def _get_or_create_module(name):
    """获取或创建 mock 模块(与其他测试文件共存,避免互相覆盖 sys.modules)"""
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


def _load_taggers():
    """以独立模块加载 taggers.py, mock 掉 C++ 扩展(_describer)"""
    msmemscope_pkg = _get_or_create_module("msmemscope")
    msmemscope_pkg.__path__ = []
    hijacker_pkg = _get_or_create_module("msmemscope.hijacker")
    hijacker_pkg.__path__ = []
    mscore = _get_or_create_module("msmemscope._msmemscope")
    if not hasattr(mscore, "_describer"):
        mscore._describer = MagicMock()

    # taggers 依赖 describe(分级标签常量), 先加载并注册到 sys.modules
    spec = importlib.util.spec_from_file_location(
        "msmemscope.describe", os.path.join(_SRC, "describe.py"))
    desc_module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.describe"] = desc_module
    spec.loader.exec_module(desc_module)

    spec = importlib.util.spec_from_file_location(
        "msmemscope.hijacker.taggers", os.path.join(_SRC, "hijacker", "taggers.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["msmemscope.hijacker.taggers"] = module
    spec.loader.exec_module(module)
    return module


_mod = _load_taggers()
_T = _mod.VllmAscendTaggers
_VT = _mod.VerlTaggers


class TestTensorAddr(unittest.TestCase):
    """地址提取: 无效地址/DTensor 本地张量/无 data_ptr"""

    def test_plain_addr(self):
        self.assertEqual(_mod._tensor_addr(FakeTensor(0x1000)), 0x1000)

    def test_zero_addr_skipped(self):
        self.assertIsNone(_mod._tensor_addr(FakeTensor(0)))

    def test_dtensor_local_tensor(self):
        # 分布式张量以 _local_tensor 承载实际存储
        class Dt:
            def __init__(self):
                self._local_tensor = FakeTensor(0x2000)
        self.assertEqual(_mod._tensor_addr(Dt()), 0x2000)

    def test_no_data_ptr(self):
        self.assertIsNone(_mod._tensor_addr(object()))


class TestTagModelWeights(unittest.TestCase):
    """权重地址直标: 主模型/LoRA/drafter/去重/异常防护"""

    def setUp(self):
        _mod._describer.reset_mock()

    def _runner(self):
        runner = MagicMock()
        runner.model = FakeModule(
            params=[("weight", FakeTensor(0x1000)), ("lm_head.weight", FakeTensor(0x2000))],
            buffers=[("cos_sin_cache", FakeTensor(0x3000))],
        )
        return runner

    def test_main_model_weights(self):
        _T.tag_model_weights(None, self._runner())
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 3)
        for addr, owner in [(0x1000, "vllm@weights"), (0x2000, "vllm@weights"), (0x3000, "vllm@weights")]:
            self.assertIn(((addr, _mod._VLLM_WEIGHTS),), calls)

    def test_lora_specific_label_wins(self):
        runner = self._runner()
        lora_module = FakeModule()
        lora_module.lora_a = {"q_proj": FakeTensor(0x1000)}  # 与主权重同地址(共享块视图)
        runner.model = FakeModule(
            params=[("weight", FakeTensor(0x1000))],
            modules=[("lora_layer", lora_module)],
        )
        _T.tag_model_weights(None, runner)
        calls = _mod._describer.describe_addr.call_args_list
        # 特定标签优先且仅标一次: 同地址只出现 @lora, 不出现主权重标签
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], (0x1000, _mod._VLLM_WEIGHTS_LORA))

    def test_drafter_weights(self):
        runner = self._runner()
        runner.drafter = MagicMock()
        runner.drafter.model = FakeModule(params=[("weight", FakeTensor(0x4000))])
        _T.tag_model_weights(None, runner)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertIn(((0x4000, _mod._VLLM_WEIGHTS_DRAFTER),), calls)

    def test_no_model_noop(self):
        runner = MagicMock()
        runner.model = None
        _T.tag_model_weights(None, runner)
        _mod._describer.describe_addr.assert_not_called()

    def test_exception_safe(self):
        runner = MagicMock()

        class BoomModel:
            def named_parameters(self):
                raise RuntimeError("boom")
            def named_buffers(self):
                return []
            def named_modules(self):
                yield "", self

        runner.model = BoomModel()
        with redirect_stdout(io.StringIO()):
            _T.tag_model_weights(None, runner)  # 不抛异常
        self.assertFalse(_mod._describer.describe_addr.called)


def _spec(name):
    """按类名构造 kv_cache_spec 桩(type() 返回真实类型, 类名即 spec 名)"""
    return type(name, (), {})()


def _kv_config(groups):
    config = MagicMock()
    config.kv_cache_groups = groups
    return config


def _attn_group(layers, spec):
    group = MagicMock()
    group.layer_names = layers
    group.kv_cache_spec = spec
    return group


class TestKvCacheLabel(unittest.TestCase):
    """spec 类型 → 标签归类"""

    def test_attn(self):
        self.assertEqual(_T._kv_cache_label(_spec("AttentionSpec")), _mod._VLLM_KV_ATTN)
        self.assertEqual(_T._kv_cache_label(_spec("AscendMLAAttentionSpec")), _mod._VLLM_KV_ATTN)
        self.assertEqual(_T._kv_cache_label(_spec("AscendSFAIndexerCacheSpec")), _mod._VLLM_KV_ATTN)

    def test_mamba(self):
        self.assertEqual(_T._kv_cache_label(_spec("MambaSpec")), _mod._VLLM_KV_MAMBA)

    def test_hidden_state(self):
        self.assertEqual(_T._kv_cache_label(_spec("HiddenStateCacheSpec")), _mod._VLLM_KV_HIDDEN_STATE)

    def test_unknown_spec_defaults_attn(self):
        self.assertEqual(_T._kv_cache_label(_spec("FutureSpecX")), _mod._VLLM_KV_ATTN)

    def test_none(self):
        self.assertIsNone(_T._kv_cache_label(None))


class TestTagKvCache(unittest.TestCase):
    """KV Cache 地址直标: 类型归类/去重/退化路径/异常防护"""

    def setUp(self):
        _mod._describer.reset_mock()

    def _runner(self, layer_specs, groups=None):
        runner = MagicMock()
        runner._get_layer_kv_cache_specs.return_value = layer_specs
        runner.kv_cache_config = _kv_config(groups)
        return runner

    def test_classify_by_layer(self):
        ret = {
            "model.layers.0.self_attn": FakeTensor(0xA000),
            "model.layers.0.mamba": FakeTensor(0xB000),
            "model.layers.0.cache_only": FakeTensor(0xC000),
        }
        layer_specs = {
            "model.layers.0.self_attn": _spec("AttentionSpec"),
            "model.layers.0.mamba": _spec("MambaSpec"),
            "model.layers.0.cache_only": _spec("HiddenStateCacheSpec"),
        }
        _T.tag_kv_cache(ret, self._runner(layer_specs))
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertIn(((0xA000, _mod._VLLM_KV_ATTN),), calls)
        self.assertIn(((0xB000, _mod._VLLM_KV_MAMBA),), calls)
        self.assertIn(((0xC000, _mod._VLLM_KV_HIDDEN_STATE),), calls)

    def test_cross_layer_shared_dedupe(self):
        shared = FakeTensor(0xA000)
        ret = {"layer.0": shared, "layer.1": shared}
        layer_specs = {"layer.0": _spec("AttentionSpec"), "layer.1": _spec("AttentionSpec")}
        _T.tag_kv_cache(ret, self._runner(layer_specs))
        _mod._describer.describe_addr.assert_called_once_with(0xA000, _mod._VLLM_KV_ATTN)

    def test_tuple_and_dict_values(self):
        ret = {
            "layer.0": (FakeTensor(0xA000), FakeTensor(0xA100)),
            "layer.1": {"k": FakeTensor(0xB000), "v": FakeTensor(0xB100)},
        }
        layer_specs = {"layer.0": _spec("AttentionSpec"), "layer.1": _spec("MambaSpec")}
        _T.tag_kv_cache(ret, self._runner(layer_specs))
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 4)

    def test_no_spec_layer_skipped(self):
        ret = {"layer.0": FakeTensor(0xA000)}
        _T.tag_kv_cache(ret, self._runner({}))
        _mod._describer.describe_addr.assert_not_called()

    def test_empty_ret_noop(self):
        _T.tag_kv_cache(None, self._runner({}))
        _T.tag_kv_cache({}, self._runner({}))
        _mod._describer.describe_addr.assert_not_called()

    def test_fallback_to_groups(self):
        """runner 无 _get_layer_kv_cache_specs 时退化为按 kv_cache_groups 归类"""
        runner = MagicMock()
        runner.configure_mock(_get_layer_kv_cache_specs=None)
        runner.kv_cache_config = _kv_config([
            _attn_group(["layer.0"], _spec("MambaSpec")),
            _attn_group(["layer.1"], _spec("AttentionSpec")),
        ])
        ret = {"layer.0": FakeTensor(0xA000), "layer.1": FakeTensor(0xB000)}
        _T.tag_kv_cache(ret, runner)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertIn(((0xA000, _mod._VLLM_KV_MAMBA),), calls)
        self.assertIn(((0xB000, _mod._VLLM_KV_ATTN),), calls)

    def test_uniform_type_specs_expanded(self):
        uniform = MagicMock()
        uniform.kv_cache_specs = {"layer.0": _spec("MambaSpec"), "layer.1": _spec("AttentionSpec")}
        runner = MagicMock()
        runner.configure_mock(_get_layer_kv_cache_specs=None)
        runner.kv_cache_config = _kv_config([_attn_group(["layer.0", "layer.1"], uniform)])
        ret = {"layer.0": FakeTensor(0xA000), "layer.1": FakeTensor(0xB000)}
        _T.tag_kv_cache(ret, runner)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertIn(((0xA000, _mod._VLLM_KV_MAMBA),), calls)
        self.assertIn(((0xB000, _mod._VLLM_KV_ATTN),), calls)

    def test_exception_safe(self):
        runner = self._runner({})

        def boom_ret(*args, **kwargs):
            raise RuntimeError("boom")
        runner._get_layer_kv_cache_specs.side_effect = boom_ret
        with redirect_stdout(io.StringIO()):
            _T.tag_kv_cache({"layer.0": FakeTensor(0xA000)}, runner)
        self.assertFalse(_mod._describer.describe_addr.called)


class TestFrameworkClassOrganization(unittest.TestCase):
    """框架维度组织: 类暴露该框架的标记函数, 回调约定 (ret, *args, **kwargs)"""

    def setUp(self):
        _mod._describer.reset_mock()  # 共享 mock, 避免跨文件调用记录污染

    def test_required_taggers_exposed(self):
        self.assertTrue(callable(_T.tag_model_weights))
        self.assertTrue(callable(_T.tag_kv_cache))

    def test_callback_receives_ret_and_instance(self):
        """回调约定: 以 (ret, *args) 位置调用, ret 传回参, args[0] 为实例"""
        runner = MagicMock()
        runner.model = FakeModule(params=[("weight", FakeTensor(0x1000))])
        _T.tag_model_weights("some_ret", runner)  # ret 被忽略, args[0]=runner 生效
        _mod._describer.describe_addr.assert_called_once_with(0x1000, _mod._VLLM_WEIGHTS)


class TestVerlTaggers(unittest.TestCase):
    """VERL persistent state roles, tensor classes, and reload behavior."""

    def setUp(self):
        _mod._describer.reset_mock()
        _mod._VERL_ROLES._entries.clear()
        _mod._TRAINING_STATE_CACHE._entries.clear()
        _mod._VERL_WARNED.clear()

    @staticmethod
    def _labels(role, memory_type):
        return [("verl", _mod.COMPONENT), (role, _mod.PROCESS), (memory_type, _mod.DETAIL_1)]

    def test_actor_tags_weight_gradient_and_optimizer_state(self):
        grad = FakeTensor(0x2100)
        main_grad = FakeTensor(0x2200)
        weight = FakeTensor(0x1100, grad=grad, main_grad=main_grad)
        module = FakeModule(params=[("weight", weight)], buffers=[("cpu", FakeTensor(0x1200, device="cpu"))])
        optimizer = SimpleNamespace(
            state={weight: {"exp_avg": FakeTensor(0x3100), "step": FakeTensor(0x3200, device="cpu")}},
            param_groups=[{"params": [weight]}],
        )
        _VT.tag_actor_init(None, SimpleNamespace(actor_module=module, actor_optimizer=optimizer))
        calls = _mod._describer.describe_addr.call_args_list
        for addr, label in (
            (0x1100, self._labels("actor", "weight")),
            (0x2100, self._labels("actor", "gradient")),
            (0x2200, self._labels("actor", "gradient")),
            (0x3100, self._labels("actor", "optimizer_state")),
        ):
            self.assertIn(unittest.mock.call(addr, label), calls)
        self.assertNotIn(0x1200, [call.args[0] for call in calls])
        self.assertNotIn(0x3200, [call.args[0] for call in calls])

    def test_ref_dtensor_and_shared_address(self):
        dtensor = SimpleNamespace(_local_tensor=FakeTensor(0x1100), grad=None, main_grad=None)
        module = FakeModule(params=[("weight", dtensor)], buffers=[("alias", FakeTensor(0x1100))])
        _VT.tag_actor_init(None, SimpleNamespace(actor_module=module, actor_optimizer=None))
        _mod._describer.describe_addr.assert_called_once_with(0x1100, self._labels("ref", "weight"))

    def test_wrapped_optimizer_state(self):
        inner = SimpleNamespace(state={"p": {"exp_avg": FakeTensor(0x3100)}})
        optimizer = SimpleNamespace(state={}, optimizer=inner, shard_fp32_from_float16_groups=[])
        self.assertEqual([tensor.data_ptr() for tensor in _mod._iter_optimizer_state_tensors(optimizer)], [0x3100])
        module = FakeModule()
        _VT.tag_actor_step(None, SimpleNamespace(actor_module=module, actor_optimizer=optimizer))
        _mod._describer.describe_addr.assert_called_once_with(
            0x3100, self._labels("actor", "optimizer_state")
        )

    def test_reload_uses_new_address_and_unregistered_is_skipped(self):
        weight = FakeTensor(0x1100)
        module = FakeModule(params=[("weight", weight)])
        _VT.tag_actor_init(None, SimpleNamespace(actor_module=module, actor_optimizer=object()))
        _mod._describer.reset_mock()
        weight._addr = 0x5100
        _VT.tag_loaded_model(None, module)
        _mod._describer.describe_addr.assert_called_once_with(0x5100, self._labels("actor", "weight"))
        _mod._describer.reset_mock()
        with redirect_stdout(io.StringIO()):
            _VT.tag_loaded_model(None, FakeModule(params=[("weight", FakeTensor(0x6100))]))
        _mod._describer.describe_addr.assert_not_called()

    def test_engine_roles_require_reset_registration(self):
        def engine(addr, forward_only=False):
            return SimpleNamespace(
                module=FakeModule(params=[("weight", FakeTensor(addr))]),
                optimizer=None if forward_only else SimpleNamespace(state={}),
                engine_config=SimpleNamespace(forward_only=forward_only),
            )

        actor, ref, critic = engine(0x1100), engine(0x1200, True), engine(0x1300)
        _VT.tag_engine_optimizer_step(None, actor)
        _mod._describer.describe_addr.assert_not_called()
        _VT.tag_engine_training_reset(
            None,
            SimpleNamespace(
                config=SimpleNamespace(
                    model_type="language_model", optimizer_config=object(), engine_config=SimpleNamespace()
                ),
                engine=actor,
            ),
        )
        _VT.tag_engine_training_reset(
            None,
            SimpleNamespace(
                config=SimpleNamespace(model_type="value_model", engine_config=SimpleNamespace()), engine=critic
            ),
        )
        _VT.tag_engine_training_reset(
            None,
            SimpleNamespace(
                config=SimpleNamespace(
                    model_type="language_model", optimizer_config=None, engine_config=SimpleNamespace(forward_only=True)
                ),
                engine=ref,
            ),
        )
        calls = _mod._describer.describe_addr.call_args_list
        for addr, role in ((0x1100, "actor"), (0x1200, "ref"), (0x1300, "critic")):
            self.assertIn(unittest.mock.call(addr, self._labels(role, "weight")), calls)

    def test_engine_to_and_offload(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        engine = SimpleNamespace(module=module, optimizer=None)
        _mod._VERL_ROLES.register(module, "actor")
        _VT.tag_engine_to(None, engine, "cpu", True, True, True)
        _mod._describer.describe_addr.assert_not_called()
        _VT.tag_engine_to(None, engine, "npu:0", True, True, True)
        _mod._describer.describe_addr.assert_called_once_with(0x1100, self._labels("actor", "weight"))

    def test_repeated_step_only_tags_new_addresses(self):
        weight = FakeTensor(0x1100)
        optimizer = SimpleNamespace(state={weight: {"exp_avg": FakeTensor(0x3100)}})
        actor = SimpleNamespace(actor_module=FakeModule(params=[("weight", weight)]), actor_optimizer=optimizer)

        _VT.tag_actor_step(None, actor)
        self.assertEqual(_mod._describer.describe_addr.call_count, 2)
        _VT.tag_actor_step(None, actor)
        self.assertEqual(_mod._describer.describe_addr.call_count, 2)

        weight.grad = FakeTensor(0x2100)
        _VT.tag_actor_step(None, actor)
        _mod._describer.describe_addr.assert_called_with(0x2100, self._labels("actor", "gradient"))
        self.assertEqual(_mod._describer.describe_addr.call_count, 3)

        weight.grad = FakeTensor(0x2100)
        _VT.tag_actor_step(None, actor)
        _mod._describer.describe_addr.assert_called_with(0x2100, self._labels("actor", "gradient"))
        self.assertEqual(_mod._describer.describe_addr.call_count, 4)

    def test_module_container_is_registered_by_weak_element_references(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        module_list = [module]
        reference = weakref.ref(module)
        _mod._VERL_ROLES.register(module_list, "actor")
        self.assertEqual(_mod._VERL_ROLES.lookup(module_list), "actor")

        del module_list
        del module
        gc.collect()
        self.assertIsNone(reference())
        self.assertEqual(_mod._VERL_ROLES._entries, {})


if __name__ == "__main__":
    unittest.main()
