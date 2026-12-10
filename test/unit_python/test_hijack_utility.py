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
hijack_utility 单元测试: 劫持参数校验 / 包装对象状态机 / 模块导入劫持 / 管理器与加载器

覆盖 hijacker/hijack_utility.py 的全部分支:
  - release: 非法 handler 的 TypeError 分支
  - HijackerUnit._check_para_valid: 9 类非法参数组合
  - HiJackerWrapperObj: 抽象基类缺省实现 / REPLACE 单元增删 / 模块前/后置钩子
  - HiJackerWrapperFunction: modify_module 类链缺失提前返回 / deactivate 各分支 /
    wrapper 的 ori_obj 缺失与前置钩子返回非 tuple 分支
  - HiJackerPathFinder: find_spec / find_module 的未关注/委托/未命中分支
  - HiJackerManager: remove_unit 未知 handler 与孤儿 unit / get_module_wrapper
  - HiJackerLoader: create_module / load_module / exec_module(有无模块包装器)

运行: cd test/unit_python && python -m unittest -v test_hijack_utility
不依赖 torch/mstx/_msmemscope 编译产物(参照 test_triton_collection._load_tc 的注入方式加载真实源码)
"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"


def _mod(name):
    m = sys.modules.get(name)
    if m is None:
        m = types.ModuleType(name)
        sys.modules[name] = m
    return m


def _load_utility():
    """参照 test_triton_collection._load_tc 注入: msmemscope 包 __path__ 指向源码目录,
    fake msmemscope._msmemscope, 再以 spec_from_file_location 加载真实 hijack_utility"""
    pkg = _mod("msmemscope")
    pkg.__path__ = [str(_SRC)]
    hp = _mod("msmemscope.hijacker")
    hp.__path__ = [str(_SRC / "hijacker")]
    _mod("msmemscope._msmemscope")
    up = _SRC / "hijacker" / "hijack_utility.py"
    us = importlib.util.spec_from_file_location("msmemscope.hijacker.hijack_utility", up)
    um = importlib.util.module_from_spec(us)
    sys.modules[us.name] = um
    us.loader.exec_module(um)
    return um


_U = _load_utility()


class _PlainLoader:
    """create_module 返回 None 的原始 loader: module_from_spec 回退新建模块"""

    def __init__(self):
        self.execed = []

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        self.execed.append(module)


class _CreatingLoader(_PlainLoader):
    """带 create_module 的 loader: module_from_spec 优先采用其返回值"""

    def __init__(self):
        super().__init__()
        self.created = types.ModuleType("hju_created_by_ori_loader")

    def create_module(self, spec):
        return self.created


class _LoadModuleLoader:
    """仅实现旧式 load_module 的 loader"""

    def __init__(self, module):
        self.module = module
        self.fullnames = []

    def load_module(self, fullname):
        self.fullnames.append(fullname)
        return self.module


class _FakeSpecFinder:
    """meta_path 中的假 finder: 固定返回预置 spec(find_spec 协议)"""

    def __init__(self, spec):
        self.spec = spec
        self.calls = []

    def find_spec(self, fullname, path, target=None):
        self.calls.append(fullname)
        return self.spec


class _FakeModuleFinder:
    """meta_path 中的假 finder: 固定返回预置 loader(旧式 find_module 协议)"""

    def __init__(self, loader):
        self.loader = loader
        self.calls = []

    def find_module(self, fullname, path=None):
        self.calls.append(fullname)
        return self.loader


class _ConcreteWrapper(_U.HiJackerWrapperObj):
    """仅用于触发抽象基类 activate/deactivate 的缺省实现(line 169/173)"""

    def activate(self):
        return super().activate()

    def deactivate(self):
        return super().deactivate()


class HijackUtilityTestCase(unittest.TestCase):
    """公共复位: HiJackerManager/HiJackerPathFinder 是类级单例, 每个用例前后保存并恢复其状态与 sys 全局,
    避免用例间或与其他测试文件(各自持有独立模块副本)互相污染"""

    def setUp(self):
        self._modules_of_interest = set(_U.HiJackerPathFinder._modules_of_interest)
        self._units = dict(_U.HiJackerManager._hijacker_units)
        self._wrappers = dict(_U.HiJackerManager._hijacker_wrappers)
        self._meta_path = list(sys.meta_path)

    def tearDown(self):
        _U.HiJackerPathFinder._modules_of_interest.clear()
        _U.HiJackerPathFinder._modules_of_interest.update(self._modules_of_interest)
        _U.HiJackerManager._hijacker_units.clear()
        _U.HiJackerManager._hijacker_units.update(self._units)
        _U.HiJackerManager._hijacker_wrappers.clear()
        _U.HiJackerManager._hijacker_wrappers.update(self._wrappers)
        sys.meta_path[:] = self._meta_path


class TestRelease(HijackUtilityTestCase):
    """release: 非法 handler 的类型校验"""

    def test_release_invalid_handler_raises_typeerror(self):
        # line 113: handler 非 HijackHandler 实例 → TypeError
        with self.assertRaises(TypeError) as ctx:
            _U.release("not-a-handler")
        self.assertIn("HijackHandler", str(ctx.exception))
        with self.assertRaises(TypeError):
            _U.release(None)


class TestCheckParaValid(HijackUtilityTestCase):
    """HijackerUnit._check_para_valid: 9 类非法参数组合各一条分支"""

    def _make_unit(self, **overrides):
        params = dict(
            stub=lambda *args, **kwargs: None,
            module="hju_para_mod",
            cls="",
            function="f",
            action=_U.PRE_HOOK,
            priority=100,
        )
        params.update(overrides)
        return _U.HijackerUnit(**params)

    def test_stub_not_callable(self):
        # line 132
        with self.assertRaises(TypeError) as ctx:
            self._make_unit(stub="not-callable")
        self.assertIn("stub", str(ctx.exception))

    def test_module_empty(self):
        # line 134
        with self.assertRaises(ValueError) as ctx:
            self._make_unit(module="")
        self.assertIn("module", str(ctx.exception))

    def test_module_not_string(self):
        # line 136
        with self.assertRaises(TypeError) as ctx:
            self._make_unit(module=12345)
        self.assertIn("module", str(ctx.exception))

    def test_cls_not_string(self):
        # line 138
        with self.assertRaises(TypeError) as ctx:
            self._make_unit(cls=object, function="f")
        self.assertIn("cls", str(ctx.exception))

    def test_cls_without_function(self):
        # line 140
        with self.assertRaises(ValueError) as ctx:
            self._make_unit(cls="SomeClass", function="")
        self.assertIn("function", str(ctx.exception))

    def test_function_not_string(self):
        # line 142
        with self.assertRaises(TypeError) as ctx:
            self._make_unit(function=99)
        self.assertIn("function", str(ctx.exception))

    def test_action_invalid(self):
        # line 144
        with self.assertRaises(ValueError) as ctx:
            self._make_unit(action=42)
        self.assertIn("action", str(ctx.exception))

    def test_whole_module_replace_not_supported(self):
        # line 146: 仅指定 module 且 action 为 REPLACE → 不支持整模块替换
        with self.assertRaises(ValueError) as ctx:
            self._make_unit(cls="", function="", action=_U.REPLACE)
        self.assertIn("module", str(ctx.exception))

    def test_priority_not_int(self):
        # line 148
        with self.assertRaises(TypeError) as ctx:
            self._make_unit(priority="high")
        self.assertIn("priority", str(ctx.exception))

    def test_valid_params_constructible(self):
        # 合法参数回归: 三种 action 均可构造
        for action in (_U.REPLACE, _U.PRE_HOOK, _U.POST_HOOK):
            unit = self._make_unit(action=action)
            self.assertEqual(unit.target, "hju_para_mod--f")


class TestWrapperObjBasics(HijackUtilityTestCase):
    """HiJackerWrapperObj: 抽象基类缺省实现与 REPLACE/PRE/POST 单元的增删"""

    def test_abstract_activate_deactivate_default_bodies(self):
        # line 169/173: 子类 super() 调用触发抽象方法缺省实现
        wrapper = _ConcreteWrapper("hju_abs--")
        self.assertIsNone(wrapper.activate())
        self.assertIsNone(wrapper.deactivate())

    def test_add_replace_unit_sorted_by_priority(self):
        # line 177-178: REPLACE 单元加入 replacement 并按 priority 升序排序
        wrapper = _ConcreteWrapper("hju_repl--")
        low = _U.HijackerUnit(lambda *args, **kwargs: "low", "hju_repl", "C", "f", _U.REPLACE, 50)
        high = _U.HijackerUnit(lambda *args, **kwargs: "high", "hju_repl", "C", "f", _U.REPLACE, 10)
        wrapper.add_unit(low)
        wrapper.add_unit(high)
        self.assertEqual(wrapper.replacement, [high, low])
        self.assertFalse(wrapper.is_empty)

    def test_remove_replace_unit(self):
        # line 188: remove_unit 按对象身份移除 REPLACE 单元
        wrapper = _ConcreteWrapper("hju_repl--")
        unit = _U.HijackerUnit(lambda *args, **kwargs: None, "hju_repl", "C", "f", _U.REPLACE, 10)
        wrapper.add_unit(unit)
        self.assertEqual(wrapper.replacement, [unit])
        wrapper.remove_unit(unit)
        self.assertEqual(wrapper.replacement, [])
        self.assertTrue(wrapper.is_empty)

    def test_add_pre_and_post_units(self):
        # 回归: PRE/POST 单元分别进入对应列表, 移除后 wrapper 变空
        wrapper = _ConcreteWrapper("hju_hooks--")
        pre = _U.HijackerUnit(lambda *args, **kwargs: None, "hju_hooks", "C", "f", _U.PRE_HOOK, 5)
        post = _U.HijackerUnit(lambda *args, **kwargs: None, "hju_hooks", "C", "f", _U.POST_HOOK, 5)
        wrapper.add_unit(pre)
        wrapper.add_unit(post)
        self.assertEqual(wrapper.pre_hooks, [pre])
        self.assertEqual(wrapper.post_hooks, [post])
        wrapper.remove_unit(pre)
        wrapper.remove_unit(post)
        self.assertTrue(wrapper.is_empty)


class TestModuleWrapperHooks(HijackUtilityTestCase):
    """HiJackerWrapperModule: 模块导入前/后置钩子执行"""

    def test_exec_pre_hook_runs_each_stub(self):
        # line 202-203: 遍历 pre_hooks 并以无参调用 stub
        wrapper = _U.HiJackerWrapperModule("hju_hookmod--")
        calls = []
        wrapper.add_unit(_U.HijackerUnit(lambda: calls.append("pre"), "hju_hookmod", "", "", _U.PRE_HOOK, 1))
        wrapper.exec_pre_hook()
        self.assertEqual(calls, ["pre"])

    def test_exec_post_hook_sets_ori_obj_and_runs_stubs(self):
        # line 206-208: 先保存模块对象为 ori_obj, 再以模块为参调用 post stub
        wrapper = _U.HiJackerWrapperModule("hju_hookmod--")
        calls = []
        wrapper.add_unit(_U.HijackerUnit(lambda m: calls.append(m), "hju_hookmod", "", "", _U.POST_HOOK, 1))
        m = types.ModuleType("hju_hookmod")
        wrapper.exec_post_hook(m)
        self.assertEqual(calls, [m])
        self.assertIs(wrapper.ori_obj, m)


class TestFunctionWrapper(HijackUtilityTestCase):
    """HiJackerWrapperFunction: 闭包替换/还原与 wrapper 的错误分支"""

    def test_modify_module_class_chain_missing_early_return(self):
        # line 235: 模块后置钩子 modify_module 中类链属性缺失 → 提前返回, 不替换任何函数
        wrapper = _U.HiJackerWrapperFunction("hju_mm_mod-NoSuch.Attr-f")
        wrapper.activate()  # 经真实 hijacker 在 hju_mm_mod 上注册模块级后置钩子
        try:
            stub = wrapper.mod_hijacker.unit.stub
            m = types.ModuleType("hju_mm_mod")
            stub(m)  # m 缺少类链首属性 "NoSuch" → 直接返回
            self.assertIsNone(wrapper.ori_obj)
            self.assertFalse(hasattr(m, "NoSuch"))
        finally:
            wrapper.deactivate()
        self.assertIsNone(wrapper.mod_hijacker)

    def test_modify_module_replaces_and_deactivate_restores(self):
        # line 237-241 回归: 类链存在时保存原函数并替换为 wrapper; deactivate 还原
        mod_name = "hju_mm2_mod"
        wrapper = _U.HiJackerWrapperFunction(f"{mod_name}-hju_mm2_Cls-f")
        wrapper.activate()
        m = types.ModuleType(mod_name)
        sys.modules[mod_name] = m
        self.addCleanup(sys.modules.pop, mod_name, None)

        class Cls:
            def f(self, *args, **kwargs):
                return "original"

        m.hju_mm2_Cls = Cls
        original = Cls.f
        try:
            wrapper.mod_hijacker.unit.stub(m)  # 手动触发模块后置钩子(模拟模块导入完成)
            self.assertIs(wrapper.ori_obj, original)
            self.assertIsNot(Cls.f, original)  # 已被 wrapper 替换
        finally:
            wrapper.deactivate()
        self.assertIs(Cls.f, original)
        self.assertIsNone(wrapper.ori_obj)

    def test_deactivate_module_present_without_ori_obj(self):
        # line 262: 模块已导入但 ori_obj 为 None(未发生替换) → 直接返回
        mod_name = "hju_deact_a_mod"
        sys.modules[mod_name] = types.ModuleType(mod_name)
        self.addCleanup(sys.modules.pop, mod_name, None)
        wrapper = _U.HiJackerWrapperFunction(f"{mod_name}--f")
        wrapper.deactivate()
        self.assertIsNone(wrapper.ori_obj)

    def test_deactivate_class_chain_missing_resets_ori_obj(self):
        # line 267-268: 还原时类链属性缺失 → ori_obj 置 None 并返回
        mod_name = "hju_deact_b_mod"
        sys.modules[mod_name] = types.ModuleType(mod_name)
        self.addCleanup(sys.modules.pop, mod_name, None)
        wrapper = _U.HiJackerWrapperFunction(f"{mod_name}-No.Such.Cls-f")
        wrapper.ori_obj = lambda *args, **kwargs: None
        wrapper.deactivate()
        self.assertIsNone(wrapper.ori_obj)

    def test_wrapper_without_ori_obj_raises(self):
        # line 278: 未激活(ori_obj 为 None)即调用 wrapper → RuntimeError
        wrapper = _U.HiJackerWrapperFunction("hju_fn_mod-C-f")
        wrapper_fn = wrapper._get_wrapper()
        with self.assertRaises(RuntimeError) as ctx:
            wrapper_fn(1, 2)
        self.assertIn("activate()", str(ctx.exception))

    def test_wrapper_prehook_non_tuple_raises(self):
        # line 287: 前置钩子返回非 tuple → TypeError
        wrapper = _U.HiJackerWrapperFunction("hju_fn_mod-C-f")
        wrapper.ori_obj = lambda *args, **kwargs: "ret"
        wrapper.add_unit(
            _U.HijackerUnit(lambda *args, **kwargs: 42, "hju_fn_mod", "C", "f", _U.PRE_HOOK, 1))
        wrapper_fn = wrapper._get_wrapper()
        with self.assertRaises(TypeError) as ctx:
            wrapper_fn(1, 2)
        self.assertIn("tuple", str(ctx.exception))


class TestPathFinder(HijackUtilityTestCase):
    """HiJackerPathFinder: meta_path 拦截的未关注/委托包装/未命中分支"""

    def test_find_spec_not_watched_returns_none(self):
        # line 314-315: 未关注模块直接返回 None, 不遍历 meta_path
        finder = _U.HiJackerPathFinder()
        self.assertIsNone(finder.find_spec("hju_pf_unwatched_mod", None))

    def test_find_spec_delegates_and_wraps_loader(self):
        # line 316-322: 跳过同类 finder; 未命中 finder 继续; 命中后包装为 HiJackerLoader
        finder = _U.HiJackerPathFinder()
        mod = "hju_pf_spec_mod"
        _U.HiJackerPathFinder._modules_of_interest.add(mod)
        self.addCleanup(_U.HiJackerPathFinder._modules_of_interest.discard, mod)
        miss = _FakeSpecFinder(None)
        inner_spec = importlib.util.spec_from_loader(mod, _PlainLoader())
        hit = _FakeSpecFinder(inner_spec)
        saved = sys.meta_path
        sys.meta_path = [finder, miss, hit]
        try:
            spec = finder.find_spec(mod, None)
        finally:
            sys.meta_path = saved
        self.assertIsNotNone(spec)
        self.assertEqual(spec.name, mod)
        self.assertIsInstance(spec.loader, _U.HiJackerLoader)
        self.assertIs(spec.loader.ori_spec, inner_spec)
        # finder 自身被跳过, miss 与 hit 均被依次询问
        self.assertEqual(miss.calls, [mod])
        self.assertEqual(hit.calls, [mod])

    def test_find_spec_no_finder_matches_returns_none(self):
        # line 323: 所有 finder 都未命中 → 返回 None
        finder = _U.HiJackerPathFinder()
        mod = "hju_pf_spec_miss_mod"
        _U.HiJackerPathFinder._modules_of_interest.add(mod)
        self.addCleanup(_U.HiJackerPathFinder._modules_of_interest.discard, mod)
        miss = _FakeSpecFinder(None)
        saved = sys.meta_path
        sys.meta_path = [finder, miss]
        try:
            self.assertIsNone(finder.find_spec(mod, None))
        finally:
            sys.meta_path = saved
        self.assertEqual(miss.calls, [mod])

    def test_find_module_not_watched_returns_none(self):
        # line 326-327: 未关注模块直接返回 None
        finder = _U.HiJackerPathFinder()
        self.assertIsNone(finder.find_module("hju_pf_unwatched_mod"))

    def test_find_module_delegates_and_wraps_loader(self):
        # line 328-334: 委托非同类 finder 的旧式 find_module, 未命中继续, 命中后包装
        finder = _U.HiJackerPathFinder()
        mod = "hju_pf_findmod_mod"
        _U.HiJackerPathFinder._modules_of_interest.add(mod)
        self.addCleanup(_U.HiJackerPathFinder._modules_of_interest.discard, mod)
        miss = _FakeModuleFinder(None)
        loader_obj = _PlainLoader()
        hit = _FakeModuleFinder(loader_obj)
        saved = sys.meta_path
        sys.meta_path = [finder, miss, hit]
        try:
            result = finder.find_module(mod, None)
        finally:
            sys.meta_path = saved
        self.assertIsInstance(result, _U.HiJackerLoader)
        self.assertEqual(result.ori_spec.name, mod)
        self.assertIs(result.ori_spec.loader, loader_obj)
        self.assertEqual(miss.calls, [mod])
        self.assertEqual(hit.calls, [mod])

    def test_find_module_no_finder_matches_returns_none(self):
        # line 335: 所有 finder 都返回 None → 返回 None
        finder = _U.HiJackerPathFinder()
        mod = "hju_pf_findmod_miss_mod"
        _U.HiJackerPathFinder._modules_of_interest.add(mod)
        self.addCleanup(_U.HiJackerPathFinder._modules_of_interest.discard, mod)
        miss = _FakeModuleFinder(None)
        saved = sys.meta_path
        sys.meta_path = [finder, miss]
        try:
            self.assertIsNone(finder.find_module(mod, None))
        finally:
            sys.meta_path = saved
        self.assertEqual(miss.calls, [mod])


class TestManager(HijackUtilityTestCase):
    """HiJackerManager: remove_unit / get_module_wrapper 的缺省与孤儿分支"""

    def test_remove_unit_unknown_handler_is_noop(self):
        # line 368: handler 不在注册表 → 直接返回
        _U.HiJackerManager.remove_unit("hju_unknown_handler")
        self.assertNotIn("hju_unknown_handler", _U.HiJackerManager._hijacker_units)

    def test_remove_unit_without_wrapper_deletes_unit_only(self):
        # line 371-372: unit 存在但对应 wrapper 已缺失 → 仅删除注册表项后返回
        unit = _U.HijackerUnit(lambda *args, **kwargs: None, "hju_rm_mod", "C", "f", _U.PRE_HOOK, 1)
        _U.HiJackerManager._hijacker_units["hju_orphan_handler"] = unit
        _U.HiJackerManager.remove_unit("hju_orphan_handler")
        self.assertNotIn("hju_orphan_handler", _U.HiJackerManager._hijacker_units)
        self.assertNotIn("hju_rm_mod-C-f", _U.HiJackerManager._hijacker_wrappers)

    def test_get_module_wrapper_miss_and_reuse(self):
        # line 381: wrapper 不存在时返回 None, 存在时复用同一实例
        self.assertIsNone(_U.HiJackerManager.get_module_wrapper("hju_gw_mod"))
        wrapper = _U.HiJackerWrapperModule("hju_gw_mod--")
        _U.HiJackerManager._hijacker_wrappers["hju_gw_mod--"] = wrapper
        self.assertIs(_U.HiJackerManager.get_module_wrapper("hju_gw_mod"), wrapper)


class TestLoader(HijackUtilityTestCase):
    """HiJackerLoader: 包装原 loader 的 create/load/exec 三段式流程"""

    def test_init_keeps_ori_spec(self):
        # line 393: __init__ 保存原始 spec
        spec = importlib.util.spec_from_loader("hju_init_mod", _PlainLoader())
        loader = _U.HiJackerLoader(spec)
        self.assertIs(loader.ori_spec, spec)

    def test_create_module_falls_back_to_new_module(self):
        # line 396-397: 原 loader 无 create_module → module_from_spec 回退新建同名模块
        plain = _PlainLoader()
        spec = importlib.util.spec_from_loader("hju_cm_plain_mod", plain)
        loader = _U.HiJackerLoader(spec)
        module = loader.create_module(None)
        self.assertIsInstance(module, types.ModuleType)
        self.assertEqual(module.__name__, "hju_cm_plain_mod")

    def test_create_module_uses_ori_loader_created_module(self):
        # line 396-397: 原 loader 带 create_module → 直接采用其返回值
        creating = _CreatingLoader()
        spec = importlib.util.spec_from_loader("hju_cm_created_mod", creating)
        loader = _U.HiJackerLoader(spec)
        module = loader.create_module(None)
        self.assertIs(module, creating.created)

    def test_load_module_delegates_to_ori_loader(self):
        # line 400-401: load_module 委托原 loader 并透传返回值
        loaded = types.ModuleType("hju_loaded_by_ori")
        ori = _LoadModuleLoader(loaded)
        spec = importlib.util.spec_from_loader("hju_lm_mod", ori)
        loader = _U.HiJackerLoader(spec)
        result = loader.load_module("hju_lm_mod")
        self.assertIs(result, loaded)
        self.assertEqual(ori.fullnames, ["hju_lm_mod"])

    def test_exec_module_without_wrapper_passthrough(self):
        # line 404-405/407-408: 无模块 wrapper → 直通原 loader, 不执行任何钩子
        plain = _PlainLoader()
        spec = importlib.util.spec_from_loader("hju_exec_plain_mod", plain)
        loader = _U.HiJackerLoader(spec)
        module = types.ModuleType("hju_exec_plain_mod")
        loader.exec_module(module)
        self.assertEqual(plain.execed, [module])

    def test_exec_module_with_wrapper_pre_post_hooks(self):
        # line 404-409: 有模块 wrapper → 先 pre hook, 再 exec 原 loader, 最后 post hook
        plain = _PlainLoader()
        spec = importlib.util.spec_from_loader("hju_exec_wrapped_mod", plain)
        loader = _U.HiJackerLoader(spec)
        wrapper = _U.HiJackerWrapperModule("hju_exec_wrapped_mod--")
        pre_calls, post_calls = [], []
        wrapper.add_unit(_U.HijackerUnit(
            lambda: pre_calls.append("pre"), "hju_exec_wrapped_mod", "", "", _U.PRE_HOOK, 1))
        wrapper.add_unit(_U.HijackerUnit(
            lambda m: post_calls.append(m), "hju_exec_wrapped_mod", "", "", _U.POST_HOOK, 1))
        _U.HiJackerManager._hijacker_wrappers["hju_exec_wrapped_mod--"] = wrapper
        module = types.ModuleType("hju_exec_wrapped_mod")
        loader.exec_module(module)
        self.assertEqual(pre_calls, ["pre"])
        self.assertEqual(plain.execed, [module])
        self.assertEqual(post_calls, [module])
        self.assertIs(wrapper.ori_obj, module)


if __name__ == "__main__":
    unittest.main()
