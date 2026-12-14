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
aten_collection 单元测试(覆盖 python/msmemscope/aten_collection.py)

运行: cd test/unit_python && python -m unittest -v test_aten_collection

被测模块 import torch/mstx, 且 msmemscope 包 __init__ 依赖 C++ 扩展
_msmemscope, 不能直接 import: 参照 analyzer_loader / test_cpu_tensor_collection
的注入模式, 以 importlib.util.spec_from_file_location 独立加载, 共三次:
1. 主加载: 预注入 fake mstx(mark 调用全部记录), 使用真实 torch, 覆盖
   模块级 import 语句、版本判定、aten_collector 创建与各处理函数;
2. 毒化加载: 预置 sys.modules["torch._subclasses.fake_tensor"]=None, 使模块内
   from import 抛 ImportError, 覆盖 FakeTensor/FunctionalTensor 回退分支;
3. 低版本加载: 注入 __version__="2.2.0" 的完整 fake torch(保留真实
   numpy/packaging), 覆盖 "Pytorch < 2.3 不支持 aten collection" 分支。
后两次加载结束在 finally 中恢复 sys.modules 现场, 避免污染其它用例;
每次加载前先清理 sys.modules 中 msmemscope* 相关键, 但清理前会快照
既有条目并在 restore 时原样写回——单进程 unittest discover 模式下,
其它测试文件(如 test_describe)import 期注入的 msmemscope* mock 不会被
破坏; 主加载完成后同样恢复现场(被测模块以文件级引用存活)。
"""

import contextlib
import gc
import importlib.util
import io
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

import torch

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"


def _purge_msmemscope_modules():
    """清理 sys.modules 中 msmemscope* 相关键, 避免多次加载互相串扰

    只负责删键, 不负责恢复; 调用方(_load_aten_collection)会先快照
    既有的 msmemscope* 条目并在 restore 时原样写回, 因此本函数不会
    永久破坏同进程其它测试文件 import 期注入的 mock。
    """
    for key in [k for k in sys.modules if k == "msmemscope" or k.startswith("msmemscope.")]:
        del sys.modules[key]


def _get_or_create_module(name):
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


def _install_fake_torch(version_str):
    """注入完整 fake torch 模块树(真实 numpy/packaging 保持不动), 模拟 torch < 2.3"""
    torch_mod = types.ModuleType("torch")
    torch_mod.__version__ = version_str

    class _Tensor:
        pass

    class _FunctionSchema:
        pass

    torch_mod.Tensor = _Tensor
    # zip_arguments 的参数注解 torch.FunctionSchema 在模块加载期取值, 必须存在
    torch_mod.FunctionSchema = _FunctionSchema

    utils_mod = types.ModuleType("torch.utils")
    pytree_mod = types.ModuleType("torch.utils._pytree")

    def _tree_map_(func, tree, *rests):
        # < 2.3 分支不会真正执行 parse 逻辑, 这里仅需保证可加载
        return func(tree, *rests)

    pytree_mod.tree_map_ = _tree_map_
    dispatch_mod = types.ModuleType("torch.utils._python_dispatch")

    class _TorchDispatchMode:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

    dispatch_mod.TorchDispatchMode = _TorchDispatchMode
    torch_mod.utils = utils_mod
    utils_mod._pytree = pytree_mod
    utils_mod._python_dispatch = dispatch_mod
    sys.modules.update({
        "torch": torch_mod,
        "torch.utils": utils_mod,
        "torch.utils._pytree": pytree_mod,
        "torch.utils._python_dispatch": dispatch_mod,
    })


def _load_aten_collection(fake_torch_version=None, poison_fake_tensor=False):
    """以独立 spec 加载 aten_collection.py, 返回 (module, marks, restore)

    - fake_torch_version 非 None: 注入该版本号的 fake torch, 走 < 2.3 分支;
    - poison_fake_tensor: 预置 sys.modules["torch._subclasses.fake_tensor"]=None,
      使模块内 from import 抛 ImportError, 走 FakeTensor/FunctionalTensor 回退;
    - marks: fake mstx.mark(msg, stream) 的调用记录列表;
    - restore: 恢复 sys.modules 现场——删除本次加载注入的键(mstx/torch*/
      msmemscope*), 并把快照的原有条目原样写回。
    """
    # 先快照既有的 msmemscope* 条目: 单进程 discover 模式下它们可能是其它
    # 测试文件 import 期注入的 mock(如 test_describe 的 msmemscope._msmemscope),
    # purge 只清键, restore 时必须写回, 否则会破坏后续执行的测试文件。
    ms_snapshot = {
        key: sys.modules[key]
        for key in list(sys.modules)
        if key == "msmemscope" or key.startswith("msmemscope.")
    }
    _purge_msmemscope_modules()
    # 快照本函数可能触碰的所有键(fake mstx / torch 模块树), restore 时原样写回
    snapshot = {
        key: sys.modules[key]
        for key in list(sys.modules)
        if key in ("mstx", "torch") or key.startswith("torch.")
    }

    # 注入 fake mstx: mark 调用记录到 marks
    marks = []
    mstx_mod = types.ModuleType("mstx")
    mstx_mod.mark = lambda msg, stream: marks.append((msg, stream))
    sys.modules["mstx"] = mstx_mod

    if poison_fake_tensor:
        # None 会让 from import 抛 ImportError, 走 FakeTensor/FunctionalTensor 回退
        sys.modules["torch._subclasses.fake_tensor"] = None

    if fake_torch_version is not None:
        for key in [k for k in list(sys.modules) if k == "torch" or k.startswith("torch.")]:
            sys.modules.pop(key, None)
        _install_fake_torch(fake_torch_version)
    else:
        # 单进程 discover 模式下, 先于本用例 import 的测试文件可能已把 fake torch
        # 塞进 sys.modules(其 __version__ 等属性不全); 钉回文件级引用的真实 torch,
        # 保证被测模块加载期的 torch 属性/子模块可用。restore 时仍写回快照原值。
        sys.modules["torch"] = torch

    pkg = _get_or_create_module("msmemscope")
    pkg.__path__ = [str(_SRC)]
    spec = importlib.util.spec_from_file_location(
        "msmemscope.aten_collection", str(_SRC / "aten_collection.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    def restore(restore_torch=True):
        # 删除加载期间注入但快照中不存在的键, 再把快照原样写回。
        # restore_torch=False 供主加载使用: 主加载只毒化/替换 mstx 与
        # msmemscope*, 其加载期真实注册的 torch.* 子模块(torch._subclasses
        # 等)与普通 import 无异, 保留可让后续用例的 from import 命中同一缓存。
        if restore_torch:
            for key in [k for k in list(sys.modules)
                        if k in ("mstx", "torch") or k.startswith("torch.")]:
                if key not in snapshot:
                    del sys.modules[key]
            sys.modules.update(snapshot)
        else:
            if "mstx" in snapshot:
                sys.modules["mstx"] = snapshot["mstx"]
            else:
                sys.modules.pop("mstx", None)
        # msmemscope* 现场恢复: 只影响本次加载注册的键, 其它测试文件
        # import 期注入的 mock 原样写回(单进程 discover 兼容)
        _purge_msmemscope_modules()
        sys.modules.update(ms_snapshot)

    return module, marks, restore


# 主加载: fake mstx + 真实 torch(容器/服务器环境可用)
_mod, _MARKS, _restore_main_load = _load_aten_collection()
# import 期不留 sys.modules 副作用(被测模块/记录列表以文件级引用存活):
# 写回 msmemscope* 现场并移除 fake mstx; discover 单进程模式下不污染其它文件
_restore_main_load(restore_torch=False)


# ---------------------------------------------------------------------------
# fake 算子元数据: Tensor 子类 / schema / func
# ---------------------------------------------------------------------------

class FakeNpuTensor(torch.Tensor):
    """is_npu=True 的 Tensor 子类(torch.Tensor 本身没有 is_npu 属性)"""
    is_npu = True


class FakePlainTensor(torch.Tensor):
    """is_npu=False 的 Tensor 子类"""
    is_npu = False


def _npu_tensor():
    return torch.zeros(4).as_subclass(FakeNpuTensor)


class _AliasInfo:
    """fake schema 别名信息: is_write 为 True/False"""

    def __init__(self, is_write):
        self.is_write = is_write


class _Argument:
    """fake schema 入参: name + alias_info(alias_info 可为 None)"""

    def __init__(self, name, alias_info=None):
        self.name = name
        self.alias_info = alias_info


class _Return:
    """fake schema 出参: alias_info 可为 None/写/只读"""

    def __init__(self, alias_info=None):
        self.alias_info = alias_info


class _FakeSchema:
    def __init__(self, name="aten.add", arguments=None, returns=None):
        self.name = name
        self.arguments = arguments if arguments is not None else []
        self.returns = returns if returns is not None else []


class _FakeFunc:
    """带 _schema/__name__/__module__ 且可调用的 fake aten 算子"""

    def __init__(self, schema, name="add", module="aten", result=None):
        self._schema = schema
        self.__name__ = name
        self.__module__ = module
        self.result = result
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


class _AtenTestCase(unittest.TestCase):
    """公共 setUp/tearDown: 清空 mark 记录; 给 torch.Tensor 打 is_npu=False 补丁

    源码 is_npu_tensor 直接读取 value.is_npu, 而 CPU 版 torch.Tensor 没有该属性,
    用 property monkeypatch 让普通 CPU tensor 判定为 False(类属性优先级更高,
    FakeNpuTensor 子类仍为 True), tearDown 恢复原状。
    """

    def setUp(self):
        _MARKS.clear()
        self._had_is_npu = hasattr(torch.Tensor, "is_npu")
        if not self._had_is_npu:
            torch.Tensor.is_npu = property(lambda self: False)

    def tearDown(self):
        if not self._had_is_npu:
            del torch.Tensor.is_npu
        _MARKS.clear()


class TestModuleLoad(_AtenTestCase):
    """模块级加载: import 语句 / FakeTensor 回退 / torch 版本分支"""

    def test_main_load_with_real_torch(self):
        # 主加载: 真实 torch(> 2.3) -> is_version_support=True, 创建 aten_collector
        self.assertTrue(_mod.is_version_support)
        from torch._subclasses.fake_tensor import FakeTensor
        from torch._subclasses.functional_tensor import FunctionalTensor
        self.assertIs(_mod.FakeTensor, FakeTensor)
        self.assertIs(_mod.FunctionalTensor, FunctionalTensor)
        self.assertIsInstance(_mod.aten_collector, _mod.AtenCollector)
        self.assertFalse(_mod.aten_collector.enabled)
        self.assertTrue(callable(_mod.enable_aten_collector))
        self.assertTrue(callable(_mod.disable_aten_collector))

    def test_fake_tensor_import_fallback(self):
        # 毒化 torch._subclasses.fake_tensor -> from import 抛 ImportError 走回退
        original = sys.modules.get("torch._subclasses.fake_tensor")
        original_torch = sys.modules.get("torch")
        module, marks, restore = _load_aten_collection(poison_fake_tensor=True)
        try:
            self.assertTrue(module.is_version_support)
            self.assertIs(module.FakeTensor, torch.Tensor)
            self.assertIs(module.FunctionalTensor, torch.Tensor)
            # 回退后 FakeTensor 即 torch.Tensor, 所有 tensor 都被 isinstance 排除
            self.assertFalse(module.is_npu_tensor(_npu_tensor()))
            self.assertFalse(module.is_npu_tensor(42))
            self.assertIsInstance(module.aten_collector, module.AtenCollector)
            self.assertEqual(marks, [])
        finally:
            restore()
        # sys.modules 现场恢复: 原模块对象归位(torch 用调用前快照比对,
        # discover 单进程模式下可能是其它文件注入的 fake torch)
        self.assertIs(sys.modules.get("torch._subclasses.fake_tensor"), original)
        self.assertIs(sys.modules.get("torch"), original_torch)

    def test_low_torch_version_fallback(self):
        # __version__="2.2.0" 的 fake torch -> 打印版本告警, 不支持 aten collection
        original_torch = sys.modules.get("torch")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            module, marks, restore = _load_aten_collection(fake_torch_version="2.2.0")
        try:
            self.assertFalse(module.is_version_support)
            self.assertIn(
                "[msmemscope]: Current Pytorch's version 2.2.0 < 2.3",
                buffer.getvalue())
            # is_npu_tensor 恒为 False
            self.assertFalse(module.is_npu_tensor(_npu_tensor()))
            self.assertFalse(module.is_npu_tensor(object()))
            # 版本不支持时不创建 aten_collector 与模块级 API
            self.assertFalse(hasattr(module, "aten_collector"))
            self.assertFalse(hasattr(module, "enable_aten_collector"))
            self.assertFalse(hasattr(module, "disable_aten_collector"))
            # FakeTensor 回退为 fake torch.Tensor
            self.assertIs(module.FakeTensor, sys.modules["torch"].Tensor)
            self.assertEqual(marks, [])
        finally:
            restore()
        # torch 现场恢复(快照比对, 兼容 discover 单进程模式下的 fake torch)
        self.assertIs(sys.modules.get("torch"), original_torch)


class TestIsNpuTensor(_AtenTestCase):
    """is_npu_tensor 判定"""

    def test_npu_tensor_true(self):
        self.assertTrue(_mod.is_npu_tensor(_npu_tensor()))
        self.assertTrue(_mod.is_npu_tensor(torch.zeros(2).as_subclass(FakeNpuTensor)))

    def test_not_npu_false(self):
        # 普通 CPU tensor(property 补丁) / is_npu=False 子类 / 非 tensor
        self.assertFalse(_mod.is_npu_tensor(torch.zeros(4)))
        self.assertFalse(_mod.is_npu_tensor(torch.zeros(4).as_subclass(FakePlainTensor)))
        self.assertFalse(_mod.is_npu_tensor(42))
        self.assertFalse(_mod.is_npu_tensor(None))
        self.assertFalse(_mod.is_npu_tensor([_npu_tensor()]))


class TestCalculateTensorSize(_AtenTestCase):
    """calculate_tensor_size: 具体形状计算字节数, 符号形状回退 0"""

    def test_concrete_tensor_size(self):
        tensor = torch.zeros(4, dtype=torch.float32)
        self.assertEqual(_mod.calculate_tensor_size(tensor), 16)
        tensor2 = torch.zeros(2, 3, dtype=torch.float64)
        self.assertEqual(_mod.calculate_tensor_size(tensor2), 48)

    def test_symbolic_shape_returns_zero(self):
        # 符号化 shape 无法转成字节数 -> 显式返回 0
        class SymbolicTensor:
            shape = ("NestedIntNode",)
            itemsize = 2

        self.assertEqual(_mod.calculate_tensor_size(SymbolicTensor()), 0)

    def test_object_without_shape_returns_zero(self):
        self.assertEqual(_mod.calculate_tensor_size(object()), 0)

    def test_wrapper_subclass_uses_underlying_storage(self):
        # HiFloat8 风格 wrapper: 对外 itemsize 跟随名义 dtype, 真实数据在 _data
        class Wrapper:
            shape = (1024,)
            itemsize = 4
            _data = torch.zeros(1024, dtype=torch.uint8)

        self.assertEqual(_mod.calculate_tensor_size(Wrapper()), 1024)

    def test_wrapper_with_non_tensor_data_falls_back(self):
        # _data 不是 Tensor 时回退原逻辑, 不误当底层存储
        class Wrapper:
            shape = (10,)
            itemsize = 4
            _data = object()

        self.assertEqual(_mod.calculate_tensor_size(Wrapper()), 40)


class TestZipArguments(_AtenTestCase):
    """zip_arguments: schema 参数与 args/kwargs 按名配对"""

    def test_args_and_kwargs(self):
        schema = _FakeSchema(arguments=[
            _Argument("self"), _Argument("other"), _Argument("alpha"), _Argument("out")])
        paired = list(_mod.zip_arguments(schema, (1, 2), {"alpha": 3}))
        self.assertEqual([(arg.name, value) for arg, value in paired],
                         [("self", 1), ("other", 2), ("alpha", 3)])

    def test_kwargs_not_in_schema_skipped(self):
        schema = _FakeSchema(arguments=[_Argument("self"), _Argument("beta")])
        paired = list(_mod.zip_arguments(schema, (1,), {"unknown": 9}))
        self.assertEqual([(arg.name, value) for arg, value in paired], [("self", 1)])

    def test_kwargs_only(self):
        schema = _FakeSchema(arguments=[_Argument("self")])
        paired = list(_mod.zip_arguments(schema, (), {"self": 7}))
        self.assertEqual([(arg.name, value) for arg, value in paired], [("self", 7)])


class TestArgumentHandler(_AtenTestCase):
    """ArgumentHandler._handle_argument / _handle_tensor: mark 字段与分支"""

    @staticmethod
    def _func(name="add"):
        return _FakeFunc(_FakeSchema(), name=name)

    def _handle(self, value, *, is_write, is_factory, metadata_only, is_output=False,
                name="add"):
        _mod.ArgumentHandler._handle_argument(
            self._func(name), value, is_write=is_write, is_factory=is_factory,
            metadata_only=metadata_only, is_output=is_output)

    def test_normal_write_mark_content(self):
        # 正常写 tensor: is_write=True, is_read=False, mark 字段完整
        tensor = _npu_tensor()
        self._handle(tensor, is_write=True, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)
        message, stream = _MARKS[0]
        self.assertIsNone(stream)
        self.assertEqual(message, (
            f"memscope-aten-ac:ptr={tensor.data_ptr()};"
            "is_write=True;is_read=False;is_output=False;name=aten.add;"
            "shape=torch.Size([4]);dtype=torch.float32;tensor_size=16;device=cpu"))

    def test_read_mark(self):
        # 非 metadata_only 且非写 -> is_read=True
        self._handle(_npu_tensor(), is_write=False, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=False;is_read=True;is_output=False", _MARKS[0][0])

    def test_wrapper_uses_underlying_storage(self):
        # HiF8 风格 wrapper: 采集地址与字段改用底层 _data, 不再用 wrapper 自身的 data_ptr()
        class WrapperTensor(FakeNpuTensor):
            pass

        wrapper = torch.zeros(4).as_subclass(WrapperTensor)
        wrapper._data = torch.zeros(4, dtype=torch.uint8)
        self._handle(wrapper, is_write=False, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)
        message = _MARKS[0][0]
        self.assertIn(f"ptr={wrapper._data.data_ptr()};", message)
        self.assertIn("shape=torch.Size([4])", message)
        self.assertIn("dtype=torch.uint8", message)
        self.assertIn("tensor_size=4", message)

    def test_metadata_factory_output_marks_write(self):
        # metadata_only 的 FACTORY FUNC 输出 -> is_write=True 打 mark
        self._handle(_npu_tensor(), name="new_zeros",
                     is_write=False, is_factory=True, metadata_only=True, is_output=True)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=True;is_read=False;is_output=True", _MARKS[0][0])
        self.assertIn("name=aten.new_zeros", _MARKS[0][0])

    def test_metadata_factory_output_empty_like_no_mark(self):
        # empty_like 未初始化不涉及写内存 -> 不打 mark
        self._handle(_npu_tensor(), name="empty_like",
                     is_write=False, is_factory=True, metadata_only=True, is_output=True)
        self.assertEqual(_MARKS, [])

    def test_metadata_view_func_no_mark(self):
        # metadata_only 非 factory(VIEW FUNC)不访问显存 -> 不打 mark
        self._handle(_npu_tensor(), name="view",
                     is_write=False, is_factory=False, metadata_only=True, is_output=False)
        self.assertEqual(_MARKS, [])

    def test_list_tuple_flat_expansion(self):
        # list/tuple 只做单层展开, 嵌套容器不是 npu tensor, 其元素被跳过
        t1, t2 = _npu_tensor(), _npu_tensor()
        self._handle([t1, 42, t2], is_write=True, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 2)
        self.assertIn(f"ptr={t1.data_ptr()};", _MARKS[0][0])
        self.assertIn(f"ptr={t2.data_ptr()};", _MARKS[1][0])

        _MARKS.clear()
        t3 = _npu_tensor()
        self._handle((t3, "x", (_npu_tensor(),)),
                     is_write=True, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn(f"ptr={t3.data_ptr()};", _MARKS[0][0])

    def test_single_tensor_and_ignored_values(self):
        # 单个 npu tensor 打一条 mark; 非 tensor / CPU tensor 不打 mark
        self._handle(_npu_tensor(), is_write=False, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)
        self._handle(42, is_write=False, is_factory=False, metadata_only=False)
        self._handle(torch.zeros(4), is_write=False, is_factory=False, metadata_only=False)
        self._handle([torch.zeros(4), "x"],
                     is_write=False, is_factory=False, metadata_only=False)
        self._handle(None, is_write=False, is_factory=False, metadata_only=False)
        self.assertEqual(len(_MARKS), 1)


class TestParseInputs(_AtenTestCase):
    """ArgumentHandler.parse_inputs: schema 别名信息 + 真实 pytree.tree_map_"""

    def test_mixed_args_and_kwargs(self):
        schema = _FakeSchema(arguments=[
            _Argument("self", _AliasInfo(True)),    # 写入参数 -> 打 mark
            _Argument("other", _AliasInfo(False)),  # 只读别名 -> VIEW FUNC 不打 mark
            _Argument("alpha", None),               # 非 tensor 值不打 mark
            _Argument("beta", None),                # 未传入(kwargs 未命中被跳过)
        ])
        func = _FakeFunc(schema, name="add")
        t1, t2 = _npu_tensor(), _npu_tensor()
        _mod.ArgumentHandler().parse_inputs(
            func, (t1,), {"other": t2, "alpha": 0.5}, is_factory=False)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=True;is_read=False;is_output=False", _MARKS[0][0])
        self.assertIn(f"ptr={t1.data_ptr()};", _MARKS[0][0])

    def test_list_args_expansion(self):
        # tree_map_ 把整个 value 原样传给 handler, 由 handler 单层展开
        schema = _FakeSchema(arguments=[_Argument("self", _AliasInfo(True))])
        func = _FakeFunc(schema, name="add")
        t1, t2 = _npu_tensor(), _npu_tensor()
        _mod.ArgumentHandler().parse_inputs(func, ([t1, 42, t2],), {}, is_factory=False)
        self.assertEqual(len(_MARKS), 2)
        self.assertIn(f"ptr={t1.data_ptr()};", _MARKS[0][0])
        self.assertIn(f"ptr={t2.data_ptr()};", _MARKS[1][0])

    def test_factory_inputs_no_mark(self):
        # is_factory=True: 入参 metadata_only 且非输出 -> VIEW FUNC 不打 mark
        schema = _FakeSchema(arguments=[_Argument("self", _AliasInfo(True))])
        func = _FakeFunc(schema, name="zeros_like")
        _mod.ArgumentHandler().parse_inputs(func, (_npu_tensor(),), {}, is_factory=True)
        self.assertEqual(_MARKS, [])


class TestParseOutputs(_AtenTestCase):
    """ArgumentHandler.parse_outputs: returns 别名信息三态(None/写/只读)"""

    def test_output_marks_write(self):
        # alias_info=None -> is_write=True, is_output=True
        schema = _FakeSchema(returns=[_Return(None)])
        func = _FakeFunc(schema, name="add")
        _mod.ArgumentHandler().parse_outputs(func, _npu_tensor(), is_factory=False)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=True;is_read=False;is_output=True", _MARKS[0][0])

    def test_output_alias_write_marks(self):
        # alias_info.is_write=True -> 非只读输出正常打 mark
        schema = _FakeSchema(returns=[_Return(_AliasInfo(True))])
        func = _FakeFunc(schema, name="copy")
        _mod.ArgumentHandler().parse_outputs(func, _npu_tensor(), is_factory=False)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=True;is_read=False;is_output=True", _MARKS[0][0])

    def test_output_alias_read_only_no_mark(self):
        # alias_info.is_write=False -> metadata_only(VIEW FUNC)不打 mark
        schema = _FakeSchema(returns=[_Return(_AliasInfo(False))])
        func = _FakeFunc(schema, name="clone")
        _mod.ArgumentHandler().parse_outputs(func, _npu_tensor(), is_factory=False)
        self.assertEqual(_MARKS, [])

    def test_output_factory_marks_write(self):
        # factory 输出: metadata_only + is_factory + is_output -> is_write=True
        schema = _FakeSchema(returns=[_Return(None)])
        func = _FakeFunc(schema, name="zeros")
        _mod.ArgumentHandler().parse_outputs(func, _npu_tensor(), is_factory=True)
        self.assertEqual(len(_MARKS), 1)
        self.assertIn("is_write=True;is_read=False;is_output=True", _MARKS[0][0])

    def test_output_list_expansion(self):
        schema = _FakeSchema(returns=[_Return(None)])
        func = _FakeFunc(schema, name="split")
        t1, t2 = _npu_tensor(), _npu_tensor()
        _mod.ArgumentHandler().parse_outputs(func, [t1, t2], is_factory=False)
        self.assertEqual(len(_MARKS), 2)
        self.assertIn(f"ptr={t1.data_ptr()};", _MARKS[0][0])
        self.assertIn(f"ptr={t2.data_ptr()};", _MARKS[1][0])


class TestMemoryDispatchMode(_AtenTestCase):
    """MemoryDispatchMode.__torch_dispatch__: 前后 mark + 算子透传执行"""

    def test_dispatch_normal_op(self):
        # kwargs=None -> 置空(:170-171); 非工厂算子; 输入/输出均打 ac mark
        schema = _FakeSchema(
            name="aten.add",
            arguments=[_Argument("self", _AliasInfo(True)), _Argument("other", None)],
            returns=[_Return(None)])
        t_in, t_out = _npu_tensor(), _npu_tensor()
        func = _FakeFunc(schema, name="add", result=t_out)
        mode = _mod.MemoryDispatchMode()

        outputs = mode.__torch_dispatch__(func, [FakeNpuTensor], args=(t_in, 42), kwargs=None)

        self.assertIs(outputs, t_out)  # 原样返回算子执行结果
        self.assertEqual(func.calls, [((t_in, 42), {})])  # 原样透传 args
        messages = [message for message, _ in _MARKS]
        self.assertEqual(len(messages), 4)
        self.assertEqual(messages[0], "memscope-aten-b: name=aten.add")
        self.assertEqual(messages[3], "memscope-aten-e: name=aten.add")
        self.assertTrue(messages[1].startswith("memscope-aten-ac:ptr="))
        self.assertIn("is_write=True;is_read=False;is_output=False", messages[1])
        self.assertTrue(messages[2].startswith("memscope-aten-ac:ptr="))
        self.assertIn("is_write=True;is_read=False;is_output=True", messages[2])

    def test_dispatch_factory_by_new_prefix(self):
        # schema.name 以 "new_" 开头判定为工厂函数: 入参不打 mark, 输出 is_write=True
        schema = _FakeSchema(
            name="aten.new_zeros",
            arguments=[_Argument("size", None)],
            returns=[_Return(None)])
        t_out = _npu_tensor()
        func = _FakeFunc(schema, name="new_zeros", result=t_out)
        mode = _mod.MemoryDispatchMode()

        outputs = mode.__torch_dispatch__(func, [FakeNpuTensor], args=((4,),), kwargs=None)

        self.assertIs(outputs, t_out)
        messages = [message for message, _ in _MARKS]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0], "memscope-aten-b: name=aten.new_zeros")
        self.assertEqual(messages[2], "memscope-aten-e: name=aten.new_zeros")
        self.assertIn("is_write=True;is_read=False;is_output=True", messages[1])

    def test_dispatch_factory_by_like_suffix(self):
        # schema.name 以 "_like" 结尾判定为工厂函数
        schema = _FakeSchema(
            name="aten.zeros_like",
            arguments=[_Argument("self", _AliasInfo(True))],
            returns=[_Return(None)])
        t_out = _npu_tensor()
        func = _FakeFunc(schema, name="zeros_like", result=t_out)
        mode = _mod.MemoryDispatchMode()

        outputs = mode.__torch_dispatch__(func, [FakeNpuTensor], args=(_npu_tensor(),),
                                          kwargs=None)

        self.assertIs(outputs, t_out)
        messages = [message for message, _ in _MARKS]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0], "memscope-aten-b: name=aten.zeros_like")
        self.assertEqual(messages[2], "memscope-aten-e: name=aten.zeros_like")
        self.assertIn("is_write=True;is_read=False;is_output=True", messages[1])

    def test_dispatch_with_kwargs(self):
        # kwargs 非 None 时原样透传给算子
        schema = _FakeSchema(
            name="aten.add_scalar",
            arguments=[_Argument("self", _AliasInfo(True)),
                       _Argument("other", None),
                       _Argument("alpha", None)],
            returns=[_Return(None)])
        t_in = _npu_tensor()
        func = _FakeFunc(schema, name="add_scalar", result=_npu_tensor())
        mode = _mod.MemoryDispatchMode()

        mode.__torch_dispatch__(func, [FakeNpuTensor], args=(t_in,), kwargs={"alpha": 1.5})

        self.assertEqual(func.calls, [((t_in,), {"alpha": 1.5})])
        messages = [message for message, _ in _MARKS]
        self.assertTrue(messages[0].startswith("memscope-aten-b:"))
        self.assertTrue(messages[-1].startswith("memscope-aten-e:"))


class TestAtenCollector(_AtenTestCase):
    """AtenCollector 生命周期: enable 幂等 / disable 幂等 / __del__ 自动 disable"""

    def test_init_state(self):
        collector = _mod.AtenCollector()
        self.assertIsInstance(collector.dispatch, _mod.MemoryDispatchMode)
        self.assertFalse(collector.enabled)

    def test_enable_idempotent(self):
        # 二次 enable 不重复 enter_context(提前 return)
        collector = _mod.AtenCollector()
        entered = []
        original_enter = collector._context.enter_context

        def enter_spy(mode):
            entered.append(mode)
            return original_enter(mode)

        collector._context.enter_context = enter_spy
        try:
            collector.enable()
            self.assertTrue(collector.enabled)
            collector.enable()
            self.assertEqual(len(entered), 1)
            self.assertIs(entered[0], collector.dispatch)
        finally:
            collector.disable()
        self.assertFalse(collector.enabled)

    def test_disable_idempotent_and_lifecycle(self):
        # 未 enable 时 disable 直接返回; enable -> disable -> enable -> disable 生命周期
        collector = _mod.AtenCollector()
        closed = []
        original_close = collector._context.close

        def close_spy():
            closed.append(True)
            original_close()

        collector._context.close = close_spy
        collector.disable()  # 未 enable: 幂等, 不 close
        self.assertEqual(closed, [])
        collector.enable()
        collector.disable()
        self.assertEqual(closed, [True])
        collector.enable()
        self.assertTrue(collector.enabled)
        collector.disable()
        collector.disable()  # 重复 disable 幂等
        self.assertEqual(closed, [True, True])
        self.assertFalse(collector.enabled)

    def test_del_disables_when_not_finalizing(self):
        # 解释器未收尾时 __del__ 自动 disable
        collector = _mod.AtenCollector()
        try:
            collector.enable()
            self.assertTrue(collector.enabled)
            closed = []
            original_close = collector._context.close
            collector._context.close = lambda: (closed.append(True), original_close())
            with mock.patch.object(sys, "is_finalizing", return_value=False):
                collector.__del__()
                self.assertFalse(collector.enabled)
                self.assertEqual(closed, [True])
                collector = None  # 释放引用触发真实析构: 已 disable 不会重复 close
                gc.collect()
                self.assertEqual(closed, [True])
        finally:
            if collector is not None and collector.enabled:
                collector.disable()

    def test_del_skips_disable_when_finalizing(self):
        # 解释器收尾时 __del__ 不 disable
        collector = _mod.AtenCollector()
        try:
            collector.enable()
            closed = []
            original_close = collector._context.close
            collector._context.close = lambda: (closed.append(True), original_close())
            with mock.patch.object(sys, "is_finalizing", return_value=True):
                collector.__del__()
            self.assertTrue(collector.enabled)  # 保持 enabled
            self.assertEqual(closed, [])
        finally:
            if collector.enabled:
                collector.disable()


class TestModuleLevelAPI(_AtenTestCase):
    """模块级 enable_aten_collector / disable_aten_collector"""

    def test_enable_disable_aten_collector(self):
        collector = _mod.aten_collector
        self.assertFalse(collector.enabled)
        try:
            _mod.enable_aten_collector()
            self.assertTrue(collector.enabled)
            _mod.enable_aten_collector()  # 幂等
            self.assertTrue(collector.enabled)
            _mod.disable_aten_collector()
            self.assertFalse(collector.enabled)
            _mod.disable_aten_collector()  # 幂等
        finally:
            if collector.enabled:
                collector.disable()
        self.assertFalse(collector.enabled)  # 恢复初始 disabled 状态


if __name__ == "__main__":
    unittest.main()
