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


class NonWeakrefFakeTensor:
    """模拟不支持弱引用的张量: __slots__ 未声明 __weakref__, 仅提供 data_ptr"""

    __slots__ = ("_addr",)

    def __init__(self, addr):
        self._addr = addr

    def data_ptr(self):
        return self._addr


class FakeOptimizer:
    """模拟优化器: 普通类以支持弱引用(register/get_seen 需要), state 为 dict"""

    def __init__(self, state=None):
        self.state = state if state is not None else {}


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


# ---------------------------------------------------------------------------
# 补充覆盖: 边界路径与 VERL 全量 hook
# ---------------------------------------------------------------------------


class TestTensorAddrEdgeCases(unittest.TestCase):
    """地址提取边界: data_ptr 异常/无效地址跳过"""

    def setUp(self):
        _mod._describer.reset_mock()

    def test_data_ptr_exception_returns_none(self):
        class Boom:
            def data_ptr(self):
                raise RuntimeError("boom")

        self.assertIsNone(_mod._tensor_addr(Boom()))

    def test_describe_tensor_addr_skips_invalid_address(self):
        class Boom:
            def data_ptr(self):
                raise RuntimeError("boom")

        seen = set()
        _mod._describe_tensor_addr(FakeTensor(0), _mod._VLLM_WEIGHTS, seen)  # addr=0 → 无效
        _mod._describe_tensor_addr(object(), _mod._VLLM_WEIGHTS, seen)  # 无 data_ptr
        _mod._describe_tensor_addr(Boom(), _mod._VLLM_WEIGHTS, seen)  # data_ptr 异常
        _mod._describer.describe_addr.assert_not_called()


class TestTagKvCacheEdgeCases(unittest.TestCase):
    """KV Cache 直标边界: 层遍历异常告警与无 spec 组跳过"""

    def setUp(self):
        _mod._describer.reset_mock()

    def test_layer_iteration_exception_warns(self):
        class BoomDict(dict):
            def items(self):
                raise RuntimeError("boom")

        runner = MagicMock()
        runner.kv_cache_config = _kv_config([])
        with redirect_stdout(io.StringIO()) as buffer:
            _T.tag_kv_cache(BoomDict(layer=FakeTensor(0xA000)), runner)
        self.assertIn("failed to tag vllm kv_cache addresses", buffer.getvalue())
        _mod._describer.describe_addr.assert_not_called()

    def test_group_without_spec_is_skipped(self):
        runner = MagicMock()
        runner.configure_mock(_get_layer_kv_cache_specs=None)
        runner.kv_cache_config = _kv_config([
            _attn_group(["layer.0"], None),  # spec 缺失的组被跳过
            _attn_group(["layer.1"], _spec("AttentionSpec")),
        ])
        specs = _T._get_layer_specs(runner, runner.kv_cache_config)
        self.assertEqual(set(specs), {"layer.1"})
        self.assertEqual(type(specs["layer.1"]).__name__, "AttentionSpec")


class TestVerlIterators(unittest.TestCase):
    """VERL 迭代器族: 容器展开/嵌套递归/循环引用去重"""

    def test_iter_modules_none_and_nested_containers(self):
        self.assertEqual(list(_mod._iter_modules(None)), [])
        first, second, third = FakeModule(), FakeModule(), FakeModule()
        # 嵌套 list/tuple 递归展开, None 项被过滤
        self.assertEqual(
            list(_mod._iter_modules([first, (second, None), [third]])),
            [first, second, third],
        )

    def test_iter_module_tensors_dedupes_repeated_modules(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        # 同一模块重复出现: visited 去重, 仅遍历一次
        tensors = list(_mod._iter_module_tensors([module, module]))
        self.assertEqual([t.data_ptr() for t in tensors], [0x1100])

    def test_iter_module_tensors_flat_param_and_wrapped_module(self):
        flat = FakeTensor(0x2100)
        inner_param = FakeTensor(0x2200)
        inner = SimpleNamespace(
            named_parameters=lambda: iter([("inner", inner_param)]),
            named_buffers=lambda: iter([]),
        )
        outer = SimpleNamespace(
            named_parameters=lambda: iter([]),
            named_buffers=lambda: iter([]),
            _flat_param=flat,  # FSDP flat 参数直出
            _fsdp_wrapped_module=inner,  # 包裹模块递归展开
        )
        tensors = list(_mod._iter_module_tensors(outer))
        self.assertEqual([t.data_ptr() for t in tensors], [0x2100, 0x2200])

    def test_iter_tensor_values_containers_cycles_and_dedupe(self):
        first, second = FakeTensor(0x3100), FakeTensor(0x3200)
        shared = [first]
        # shared 第二次命中 visited 直接返回; list/tuple 分支展开
        tensors = list(_mod._iter_tensor_values({"a": shared, "b": shared, "c": [second]}))
        self.assertEqual([t.data_ptr() for t in tensors], [0x3100, 0x3200])
        # 循环引用不爆栈
        cycle = []
        cycle.append(cycle)
        self.assertEqual(list(_mod._iter_tensor_values(cycle)), [])

    def test_iter_optimizer_state_tensors_chained_and_dedupe(self):
        exp_avg = FakeTensor(0x3300)
        inner = SimpleNamespace(state={"p": {"exp_avg": exp_avg}})
        # chained_optimizers 展开, 重复内层优化器被 visited 去重
        optimizer = SimpleNamespace(state={}, chained_optimizers=[inner, inner])
        tensors = list(_mod._iter_optimizer_state_tensors(optimizer))
        self.assertEqual([t.data_ptr() for t in tensors], [0x3300])
        self.assertEqual(list(_mod._iter_optimizer_state_tensors(None)), [])


class TestVerlHelpers(unittest.TestCase):
    """VERL 辅助函数: 配置读取/角色推断/注册表/状态缓存/告警去重"""

    def setUp(self):
        _mod._describer.reset_mock()
        _mod._VERL_ROLES._entries.clear()
        _mod._TRAINING_STATE_CACHE._entries.clear()
        _mod._VERL_WARNED.clear()

    @staticmethod
    def _labels(role, memory_type):
        return [("verl", _mod.COMPONENT), (role, _mod.PROCESS), (memory_type, _mod.DETAIL_1)]

    def test_config_value_mapping_and_attribute(self):
        self.assertEqual(_mod._config_value({"model_type": "value_model"}, "model_type"), "value_model")
        self.assertEqual(_mod._config_value({"known": 1}, "unknown", "fallback"), "fallback")
        self.assertEqual(_mod._config_value(SimpleNamespace(flag=7), "flag"), 7)

    def test_infer_engine_worker_role_optimizer_config(self):
        # optimizer_config 缺失 → 无法推断
        missing_config = SimpleNamespace(model_type="language_model", engine_config=SimpleNamespace())
        self.assertIsNone(_mod._infer_engine_worker_role(SimpleNamespace(config=missing_config)))
        # optimizer_config=None 且非 forward_only → ref
        none_config = SimpleNamespace(
            model_type="language_model", optimizer_config=None, engine_config=SimpleNamespace()
        )
        self.assertEqual(_mod._infer_engine_worker_role(SimpleNamespace(config=none_config)), "ref")

    def test_infer_engine_worker_role_mapping_config(self):
        worker = SimpleNamespace(
            config={"model_type": "value_model", "optimizer_config": {}, "engine_config": {}}
        )
        self.assertEqual(_mod._infer_engine_worker_role(worker), "critic")

    def test_infer_engine_role_variants(self):
        self.assertIsNone(_mod._infer_engine_role(None))

        class CriticEngine:
            pass

        # 类名含 critic → critic
        self.assertEqual(_mod._infer_engine_role(CriticEngine()), "critic")
        # forward_only → ref
        engine = SimpleNamespace(module=FakeModule(), engine_config=SimpleNamespace(forward_only=True))
        self.assertEqual(_mod._infer_engine_role(engine), "ref")

    def test_iter_registry_objects_mapping(self):
        module = FakeModule()
        # Mapping 容器按 values 递归展开
        self.assertEqual(
            list(_mod._iter_registry_objects({"a": module, "b": [module]})),
            [module, module],
        )
        _mod._VERL_ROLES.register({"worker": module}, "actor")
        self.assertEqual(_mod._VERL_ROLES.lookup({"worker": module}), "actor")

    def test_registry_lookup_skips_none_items(self):
        module = FakeModule()
        _mod._VERL_ROLES.register(module, "actor")
        self.assertEqual(_mod._VERL_ROLES.lookup([module, None]), "actor")
        self.assertIsNone(_mod._VERL_ROLES.lookup([None]))

    def test_training_state_cache_prune_and_force_clear(self):
        cache = _mod._TRAINING_STATE_CACHE
        module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        seen = cache.get_seen(module, None, "actor")
        seen.should_describe(FakeTensor(0x1100), 0x1100)
        self.assertIn(0x1100, seen._entries)
        # force=True 命中缓存条目并清空
        forced = cache.get_seen(module, None, "actor", force=True)
        self.assertIs(forced, seen)
        self.assertEqual(seen._entries, {})

        # 弱引用失效的条目由 _prune 清理
        dead = FakeModule()
        cache.get_seen(dead, None, "actor")
        key = ("actor", (id(dead),))
        self.assertIn(key, cache._entries)
        del dead
        gc.collect()
        cache._prune()
        self.assertNotIn(key, cache._entries)

    def test_training_state_seen_non_weakref_tensor_and_clear(self):
        seen = _mod._TrainingStateSeen()
        tensor = NonWeakrefFakeTensor(0x2100)
        # 不支持弱引用的张量: 登记为 (id, None)
        self.assertTrue(seen.should_describe(tensor, 0x2100))
        self.assertEqual(seen._entries[0x2100], (id(tensor), None))
        seen.begin_update()
        self.assertFalse(seen.should_describe(tensor, 0x2100))
        # clear 后可重新登记
        seen.clear()
        self.assertEqual(seen._entries, {})
        self.assertEqual(seen._updated_addresses, set())
        self.assertTrue(seen.should_describe(FakeTensor(0x2100), 0x2100))

    def test_legacy_actor_state_prefer_actor_attrs(self):
        fsdp_module = FakeModule()
        fsdp_optimizer = object()
        # 无 actor: 直接返回 worker 的 FSDP 属性
        worker = SimpleNamespace(actor_module_fsdp=fsdp_module, actor_optimizer=fsdp_optimizer)
        self.assertEqual(_mod._legacy_actor_state(worker), (fsdp_module, fsdp_optimizer))
        # 有 actor: actor 属性优先, actor 缺失的属性回退 worker 属性
        actor_module = FakeModule()
        worker = SimpleNamespace(
            actor=SimpleNamespace(actor_module=actor_module, actor_optimizer=None),
            actor_module_fsdp=fsdp_module,
            actor_optimizer=fsdp_optimizer,
        )
        self.assertEqual(_mod._legacy_actor_state(worker), (actor_module, fsdp_optimizer))
        # actor 属性齐全时全部取自 actor
        actor_optimizer = object()
        worker = SimpleNamespace(
            actor=SimpleNamespace(actor_module=actor_module, actor_optimizer=actor_optimizer)
        )
        self.assertEqual(_mod._legacy_actor_state(worker), (actor_module, actor_optimizer))

    def test_warn_once_dedupes(self):
        with redirect_stdout(io.StringIO()) as buffer:
            _mod._warn_once(("unit", "warn"), "first message")
            _mod._warn_once(("unit", "warn"), "second message")
        self.assertIn("first message", buffer.getvalue())
        self.assertNotIn("second message", buffer.getvalue())

    def test_first_arg_or_kwarg(self):
        sentinel = object()
        self.assertIs(
            _mod._first_arg_or_kwarg((), {"optimizers": sentinel}, "optimizer", "optimizers"),
            sentinel,
        )
        self.assertIs(_mod._first_arg_or_kwarg((sentinel,), {}, "optimizer", "optimizers"), sentinel)
        self.assertIsNone(_mod._first_arg_or_kwarg((), {}, "optimizer"))

    def test_engine_state_without_module_warns(self):
        with redirect_stdout(io.StringIO()) as buffer:
            self.assertEqual(_mod._engine_state(SimpleNamespace(optimizer=object())), (None, None))
        self.assertIn("has no module attribute", buffer.getvalue())
        module = FakeModule()
        optimizer = object()
        self.assertEqual(
            _mod._engine_state(SimpleNamespace(module=module, optimizer=optimizer)),
            (module, optimizer),
        )

    def test_describe_npu_tensors_default_seen(self):
        # seen 缺省时内部新建去重集合, CPU 张量跳过
        _mod._describe_npu_tensors(
            [FakeTensor(0x1100), FakeTensor(0x1200, device="cpu")],
            self._labels("actor", _mod._VERL_OPTIMIZER_STATE),
        )
        _mod._describer.describe_addr.assert_called_once_with(
            0x1100, self._labels("actor", _mod._VERL_OPTIMIZER_STATE)
        )


class TestVerlTaggersHooks(unittest.TestCase):
    """VERL hook 全量触发: critic/legacy worker/reward/optimizer/engine"""

    def setUp(self):
        _mod._describer.reset_mock()
        _mod._VERL_ROLES._entries.clear()
        _mod._TRAINING_STATE_CACHE._entries.clear()
        _mod._VERL_WARNED.clear()

    @staticmethod
    def _labels(role, memory_type):
        return [("verl", _mod.COMPONENT), (role, _mod.PROCESS), (memory_type, _mod.DETAIL_1)]

    def test_tag_critic_init_and_step(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1300))])
        optimizer = FakeOptimizer()
        worker = SimpleNamespace(critic_module=module, critic_optimizer=optimizer)
        _VT.tag_critic_init(None, worker)
        _mod._describer.describe_addr.assert_called_once_with(0x1300, self._labels("critic", "weight"))
        self.assertEqual(_mod._VERL_ROLES.lookup(module), "critic")
        self.assertEqual(_mod._VERL_ROLES.lookup(optimizer), "critic")
        # 步进: 状态未变化, 已标记地址不重打
        _mod._describer.reset_mock()
        _VT.tag_critic_step(None, worker)
        _mod._describer.describe_addr.assert_not_called()

    def test_tag_legacy_actor_worker_init_and_update(self):
        actor_module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        actor_optimizer = FakeOptimizer()
        actor = SimpleNamespace(actor_module=actor_module, actor_optimizer=actor_optimizer)
        ref_module = FakeModule(params=[("weight", FakeTensor(0x1200))])
        worker = SimpleNamespace(actor=actor, ref_module_fsdp=ref_module)
        _VT.tag_legacy_actor_worker_init(None, worker)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn(unittest.mock.call(0x1100, self._labels("actor", "weight")), calls)
        self.assertIn(unittest.mock.call(0x1200, self._labels("ref", "weight")), calls)
        self.assertEqual(_mod._VERL_ROLES.lookup(actor_module), "actor")
        self.assertEqual(_mod._VERL_ROLES.lookup(ref_module), "ref")

        # 更新: 无 actor 时回退 worker 的 FSDP 属性, 捕获权重+梯度
        weight = FakeTensor(0x2100, grad=FakeTensor(0x2110))
        worker = SimpleNamespace(actor_module_fsdp=FakeModule(params=[("weight", weight)]))
        _mod._describer.reset_mock()
        _VT.tag_legacy_actor_worker_update(None, worker)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn(unittest.mock.call(0x2100, self._labels("actor", "weight")), calls)
        self.assertIn(unittest.mock.call(0x2110, self._labels("actor", "gradient")), calls)

    def test_tag_legacy_critic_worker_init_and_update(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1300))])
        worker = SimpleNamespace(critic_module=module, critic_optimizer=None)
        _VT.tag_legacy_critic_worker_init(None, worker)
        _mod._describer.describe_addr.assert_called_once_with(0x1300, self._labels("critic", "weight"))
        self.assertEqual(_mod._VERL_ROLES.lookup(module), "critic")
        _mod._describer.reset_mock()
        _VT.tag_legacy_critic_worker_update(None, worker)
        _mod._describer.describe_addr.assert_not_called()

    def test_tag_fsdp_reward_init(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1400))])
        worker = SimpleNamespace(reward_module=module)  # 无 optimizer 属性
        _VT.tag_fsdp_reward_init(None, worker)
        _mod._describer.describe_addr.assert_called_once_with(0x1400, self._labels("rm", "weight"))
        self.assertEqual(_mod._VERL_ROLES.lookup(module), "rm")

    def test_tag_loaded_optimizer_registered_and_unregistered(self):
        weight = FakeTensor(0x1100)
        optimizer = FakeOptimizer(state={weight: {"exp_avg": FakeTensor(0x3100)}})
        _mod._VERL_ROLES.register(optimizer, "actor")
        # 已注册: 优化器状态张量打标(seen 缺省)
        _VT.tag_loaded_optimizer(None, optimizer)
        _mod._describer.describe_addr.assert_called_once_with(
            0x3100, self._labels("actor", "optimizer_state")
        )
        # kwargs 形式(optimizer/optimizers)
        _mod._describer.reset_mock()
        _VT.tag_loaded_optimizer(None, optimizers=optimizer)
        _mod._describer.describe_addr.assert_called_once_with(
            0x3100, self._labels("actor", "optimizer_state")
        )
        # 未注册: 告警并跳过
        _mod._describer.reset_mock()
        with redirect_stdout(io.StringIO()) as buffer:
            _VT.tag_loaded_optimizer(None, FakeOptimizer())
        self.assertIn("skipping unregistered VERL optimizer", buffer.getvalue())
        _mod._describer.describe_addr.assert_not_called()

    def test_tag_megatron_reward_init_and_load(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1500))])
        worker = SimpleNamespace(reward_model_module=module)
        _VT.tag_megatron_reward_init(None, worker)
        _mod._describer.describe_addr.assert_called_once_with(0x1500, self._labels("rm", "weight"))
        self.assertEqual(_mod._VERL_ROLES.lookup(module), "rm")
        # 加载: force 清空缓存后重新打标
        _mod._describer.reset_mock()
        _VT.tag_megatron_reward_load(None, worker)
        _mod._describer.describe_addr.assert_called_once_with(0x1500, self._labels("rm", "weight"))

    def test_tag_engine_actor_ref_init(self):
        actor_module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        ref_module = FakeModule(params=[("weight", FakeTensor(0x1200))])
        worker = SimpleNamespace(
            actor=SimpleNamespace(engine=SimpleNamespace(module=actor_module, optimizer=None)),
            ref=SimpleNamespace(engine=SimpleNamespace(module=ref_module, optimizer=None)),
        )
        _VT.tag_engine_actor_ref_init(None, worker)
        calls = _mod._describer.describe_addr.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertIn(unittest.mock.call(0x1100, self._labels("actor", "weight")), calls)
        self.assertIn(unittest.mock.call(0x1200, self._labels("ref", "weight")), calls)
        self.assertEqual(_mod._VERL_ROLES.lookup(actor_module), "actor")
        self.assertEqual(_mod._VERL_ROLES.lookup(ref_module), "ref")
        # worker 缺 actor/ref 引擎或缺 args 时静默跳过
        _VT.tag_engine_actor_ref_init(None, SimpleNamespace())
        _VT.tag_engine_actor_ref_init(None)
        self.assertEqual(_mod._describer.describe_addr.call_count, 2)

    def test_tag_engine_context_enter(self):
        module = FakeModule(params=[("weight", FakeTensor(0x1100))])
        _mod._VERL_ROLES.register(module, "actor")
        _VT.tag_engine_context_enter(
            None, SimpleNamespace(engine=SimpleNamespace(module=module, optimizer=None))
        )
        _mod._describer.describe_addr.assert_called_once_with(0x1100, self._labels("actor", "weight"))

        # 类名含 critic 的引擎: 推断 critic; 无 module 属性 → 告警跳过
        class CriticEngine:
            pass

        _mod._describer.reset_mock()
        with redirect_stdout(io.StringIO()) as buffer:
            _VT.tag_engine_context_enter(None, SimpleNamespace(engine=CriticEngine()))
        self.assertIn("has no module attribute", buffer.getvalue())
        _mod._describer.describe_addr.assert_not_called()

        # forward_only 引擎 → ref
        _mod._describer.reset_mock()
        ref_module = FakeModule(params=[("weight", FakeTensor(0x1600))])
        engine = SimpleNamespace(
            module=ref_module,
            optimizer=None,
            engine_config=SimpleNamespace(forward_only=True),
        )
        _VT.tag_engine_context_enter(None, SimpleNamespace(engine=engine))
        _mod._describer.describe_addr.assert_called_once_with(0x1600, self._labels("ref", "weight"))

        # 引擎缺省/上下文为空: 角色推断为 None, 静默跳过
        _VT.tag_engine_context_enter(None, SimpleNamespace(engine=None))
        _VT.tag_engine_context_enter(None)
        self.assertEqual(_mod._describer.describe_addr.call_count, 1)


if __name__ == "__main__":
    unittest.main()
