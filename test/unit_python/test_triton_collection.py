# -------------------------------------------------------------------------
# This file is part of the MindStudio project.
# Copyright (c) 2025 Huawei Technologies Co.,Ltd.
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
"""Slim CPU UT for Triton ACCESS (no NPU)."""
import contextlib
import importlib.util
import io
import sys
import types as pytypes
import unittest
from pathlib import Path
from unittest import mock

_SRC = Path(__file__).resolve().parents[2] / "python" / "msmemscope"


def _mod(name):
    m = sys.modules.get(name)
    if m is None:
        m = pytypes.ModuleType(name)
        sys.modules[name] = m
    return m


def _load_tc():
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
    tp = _SRC / "triton_collection.py"
    ts = importlib.util.spec_from_file_location("msmemscope.triton_collection", tp)
    tm = importlib.util.module_from_spec(ts)
    sys.modules[ts.name] = tm
    ts.loader.exec_module(tm)
    return tm


tc = _load_tc()
_DRV = tc._NPU_LAUNCHER_MODULE


def _pkg(name):
    m = _mod(name)
    if not hasattr(m, "__path__"):
        m.__path__ = []
    return m


@contextlib.contextmanager
def _fake_driver(launcher_cls):
    saved = {k: sys.modules.pop(k) for k in list(sys.modules) if k == "triton" or k.startswith("triton.")}
    try:
        for n in ("triton", "triton.backends", "triton.backends.ascend", "triton.runtime"):
            _pkg(n)
        driver = pytypes.ModuleType(_DRV)
        driver.NPULauncher = launcher_cls
        sys.modules[_DRV] = driver
        rd = pytypes.ModuleType("triton.runtime.driver")
        rd.active = pytypes.SimpleNamespace(launcher_cls=launcher_cls)
        sys.modules["triton.runtime.driver"] = rd
        with mock.patch.object(tc.TritonCollector, "_active_launcher_targets", return_value=[(_DRV, "NPULauncher")]):
            yield
    finally:
        for k in list(sys.modules):
            if k == "triton" or k.startswith("triton."):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


def _args(tensor, name="unit_k", kinds=None):
    kinds = kinds or [1]
    return (1, 1, 1, None, None, {"tensor_kinds": kinds, "name": name}, {"name": name}, None, None, tensor)


class FakeTensor:
    def __init__(self, ptr, shape, itemsize=4):
        self._ptr, self.shape, self.itemsize = ptr, shape, itemsize
        self.dtype, self.device, self.is_npu = "torch.float32", "npu:0", True

    def data_ptr(self):
        return self._ptr

    def numel(self):
        n = 1
        for d in self.shape:
            n *= int(d)
        return n

    def element_size(self):
        return self.itemsize


class TestCore(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(tc.kind_to_access_flags(0), (True, False, False))
        self.assertEqual(tc.kind_to_access_flags(1), (False, True, True))
        self.assertIsNone(tc.kind_to_access_flags(99))

    def test_kinds_missing_emits_unknown(self):
        t, marks = FakeTensor(0x20, (4,)), []
        with mock.patch.object(tc, "is_npu_tensor", side_effect=lambda v: isinstance(v, FakeTensor)):
            out = tc.emit_triton_access_events("triton.unk", (t,), None, mark_fn=marks.append)
        ac = [m for m in out if m.startswith("memscope-aten-ac:")]
        self.assertEqual(len(ac), 1)
        self.assertIn("is_write=False", ac[0])
        self.assertIn("is_read=False", ac[0])

    def test_enable_emits_be(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c, marks = tc.TritonCollector(), []
        with _fake_driver(L):
            with mock.patch.object(tc, "_ensure_mstx", return_value=True):
                c.enable()
            with mock.patch.object(tc, "is_npu_tensor", side_effect=lambda v: isinstance(v, FakeTensor)):
                with mock.patch.object(tc, "_default_mark", side_effect=marks.append):
                    self.assertEqual(L()(*_args(FakeTensor(0x10, (2,)))), "ok")
            self.assertTrue(any(m.startswith("memscope-aten-b:") for m in marks))
            self.assertTrue(any(m.startswith("memscope-aten-e:") for m in marks))
            c.disable()

    def test_pre_raise_pairs_end(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c, marks = tc.TritonCollector(), []

        def flaky(*a, **k):
            marks.append(tc.build_begin_mark("triton.unit_k"))
            raise RuntimeError("mid")

        buf = io.StringIO()
        with _fake_driver(L):
            with mock.patch.object(tc, "_ensure_mstx", return_value=True):
                c.enable()
            with mock.patch.object(tc, "emit_triton_access_events", side_effect=flaky):
                with mock.patch.object(tc, "_default_mark", side_effect=marks.append):
                    with contextlib.redirect_stderr(buf):
                        self.assertEqual(L()(*_args(FakeTensor(0x10, (2,)))), "ok")
            c.disable()
        self.assertTrue(any(m.startswith("memscope-aten-e:") for m in marks))
        self.assertIn("ACCESS collection failed", buf.getvalue())
        self.assertGreaterEqual(c.stats.get("emit_failed", 0), 1)

# ---------------------------------------------------------------------------
# Extended coverage block (PR2): isolated sys.modules/module-global fixtures
# plus focused cases for the remaining uncovered lines of triton_collection.
# Every test restores sys.modules and module globals, so test order never
# matters and the suite runs identically with or without real triton/torch.
# ---------------------------------------------------------------------------

_MISSING = object()


@contextlib.contextmanager
def _sysmod(entries):
    """Temporarily install ``sys.modules`` entries (a None value blocks an import)."""
    saved = {}
    for key, value in entries.items():
        saved[key] = sys.modules.pop(key, _MISSING)
        sys.modules[key] = value
    try:
        yield entries
    finally:
        for key in entries:
            sys.modules.pop(key, None)
        for key, value in saved.items():
            if value is not _MISSING:
                sys.modules[key] = value


@contextlib.contextmanager
def _no_triton_modules():
    """Run the body with every ``triton*`` module absent from sys.modules."""
    saved = {}
    for key in list(sys.modules):
        if key == "triton" or key.startswith("triton."):
            saved[key] = sys.modules.pop(key)
    try:
        yield
    finally:
        for key in list(sys.modules):
            if (key == "triton" or key.startswith("triton.")) and key not in saved:
                sys.modules.pop(key, None)
        sys.modules.update(saved)


@contextlib.contextmanager
def _triton_env(driver_cls=_MISSING, active_launcher_cls=_MISSING):
    """Fake triton package tree with optional driver/runtime-driver pieces.

    ``driver_cls``: _MISSING -> no driver module entry; None -> driver module
    without NPULauncher; a class -> driver module exposing it as NPULauncher.
    ``active_launcher_cls``: when given, exposed as
    ``triton.runtime.driver.active.launcher_cls``.
    """
    saved = {}
    for key in list(sys.modules):
        if key == "triton" or key.startswith("triton."):
            saved[key] = sys.modules.pop(key)
    try:
        for name in ("triton", "triton.backends", "triton.backends.ascend", "triton.runtime"):
            sys.modules[name] = _pkg(name)
        sys.modules["triton"].backends = sys.modules["triton.backends"]
        sys.modules["triton.backends"].ascend = sys.modules["triton.backends.ascend"]
        sys.modules["triton"].runtime = sys.modules["triton.runtime"]
        if driver_cls is not _MISSING:
            driver = pytypes.ModuleType(_DRV)
            if driver_cls is not None:
                driver.NPULauncher = driver_cls
            sys.modules[_DRV] = driver
            sys.modules["triton.backends.ascend"].driver = driver
        if active_launcher_cls is not _MISSING:
            runtime_driver = pytypes.ModuleType("triton.runtime.driver")
            runtime_driver.active = pytypes.SimpleNamespace(launcher_cls=active_launcher_cls)
            sys.modules["triton.runtime.driver"] = runtime_driver
            sys.modules["triton.runtime"].driver = runtime_driver
        yield
    finally:
        for key in list(sys.modules):
            if (key == "triton" or key.startswith("triton.")) and key not in saved:
                sys.modules.pop(key, None)
        sys.modules.update(saved)


def _reset_module_caches():
    tc._SKIP_ACCESS_WARNED.clear()
    tc._MSTX_UNAVAILABLE_WARNED = False
    tc._EXCLUDED_TENSOR_SUBCLASSES = None
    tc._EXCLUDED_TENSOR_SUBCLASSES_RESOLVED = False


class _TcGuard(unittest.TestCase):
    """Reset triton_collection module globals around every test."""

    def setUp(self):
        self._mstx_saved = tc.mstx
        tc.mstx = None
        _reset_module_caches()

    def tearDown(self):
        tc.mstx = self._mstx_saved
        _reset_module_caches()


class _RaisingMod(pytypes.ModuleType):
    def __getattr__(self, name):
        raise RuntimeError(f"no attribute {name}")


class _BlockHost:
    def __setattr__(self, name, value):
        raise RuntimeError("read-only host")


class _GetNoArg:
    def get(self, *args):
        if not args:
            return {"name": "getdict"}
        raise AssertionError("unexpected keyed get")


class _GetTypeKeyOk:
    def get(self, key=None):
        if key is None:
            raise TypeError("key required")
        return "typed"


class _GetTypeKeyNone:
    def get(self, key=None):
        if key is None:
            raise TypeError("key required")
        return None


class _GetTypeKeyBoom:
    def get(self, key=None):
        if key is None:
            raise TypeError("key required")
        raise RuntimeError("boom")


class _GetOtherError:
    def get(self, *args):
        raise ValueError("unsupported")


class _GetKindsValue:
    def __init__(self, value):
        self._value = value

    def get(self, key):
        return self._value


class _GetKindsBoom:
    def get(self, key):
        raise RuntimeError("no kinds")


class _StrWithGet(str):
    def get(self, key=None):
        return None


class TestPureHelpers(_TcGuard):
    """_excluded_tensor_subclasses / calculate_tensor_size / is_npu_tensor / pure helpers."""

    @staticmethod
    def _torch_subclass_entries(fake_cls, func_cls):
        torch_pkg = pytypes.ModuleType("torch")
        torch_pkg.__path__ = []
        sub_pkg = pytypes.ModuleType("torch._subclasses")
        sub_pkg.__path__ = []
        fake_mod = pytypes.ModuleType("torch._subclasses.fake_tensor")
        fake_mod.FakeTensor = fake_cls
        func_mod = pytypes.ModuleType("torch._subclasses.functional_tensor")
        func_mod.FunctionalTensor = func_cls
        return {
            "torch": torch_pkg,
            "torch._subclasses": sub_pkg,
            "torch._subclasses.fake_tensor": fake_mod,
            "torch._subclasses.functional_tensor": func_mod,
        }

    def test_excluded_tensor_subclasses_empty_without_subclasses(self):
        blocked = {
            "torch._subclasses.fake_tensor": None,
            "torch._subclasses.functional_tensor": None,
        }
        with _sysmod(blocked):
            self.assertEqual(tc._excluded_tensor_subclasses(), ())  # :69-86 both imports fail
            self.assertFalse(tc._EXCLUDED_TENSOR_SUBCLASSES_RESOLVED)
            self.assertIsNone(tc._EXCLUDED_TENSOR_SUBCLASSES)
            self.assertEqual(tc._excluded_tensor_subclasses(), ())  # unresolved -> re-probe

    def test_excluded_tensor_subclasses_resolves_and_caches(self):
        class FakeT:
            pass

        class FuncT:
            pass

        entries = self._torch_subclass_entries(FakeT, FuncT)
        with _sysmod(entries):
            resolved = tc._excluded_tensor_subclasses()  # :70-73, :76-79, :82-85
            self.assertEqual(resolved, (FakeT, FuncT))
            self.assertTrue(tc._EXCLUDED_TENSOR_SUBCLASSES_RESOLVED)
            self.assertIs(tc._excluded_tensor_subclasses(), resolved)  # :67-68 cache hit
            self.assertEqual(tc._excluded_tensor_subclasses(), tc._EXCLUDED_TENSOR_SUBCLASSES)

    def test_excluded_tensor_subclasses_partial(self):
        class FakeT:
            pass

        entries = self._torch_subclass_entries(FakeT, None)
        entries["torch._subclasses.functional_tensor"] = None
        with _sysmod(entries):
            self.assertEqual(tc._excluded_tensor_subclasses(), (FakeT,))  # :73 without :79
            self.assertTrue(tc._EXCLUDED_TENSOR_SUBCLASSES_RESOLVED)

    def test_calculate_tensor_size_paths(self):
        good = FakeTensor(0x40, (2, 3), itemsize=4)
        self.assertEqual(tc.calculate_tensor_size(good), 24)  # numel * element_size

        class BadNumel(FakeTensor):
            def numel(self):
                raise RuntimeError("numel failed")

        self.assertEqual(tc.calculate_tensor_size(BadNumel(0x41, (2, 2), itemsize=8)), 32)  # :95-100
        plain = pytypes.SimpleNamespace(shape=(2, 2), itemsize=8)
        self.assertEqual(tc.calculate_tensor_size(plain), 32)  # no numel attr -> fallback

    def test_calculate_tensor_size_wrapper_uses_underlying_storage(self):
        # HiF8 风格 wrapper: 对外 element_size 跟随名义 dtype, 真实数据在 _data(1B/元素)
        class Wrapper(FakeTensor):
            _data = FakeTensor(0x60, (1000,), itemsize=1)

        with mock.patch.object(tc, "torch", pytypes.SimpleNamespace(Tensor=FakeTensor)):
            self.assertEqual(tc.calculate_tensor_size(Wrapper(0x50, (1000,), itemsize=4)), 1000)

    def test_append_access_mark_wrapper_uses_underlying_storage(self):
        # HiF8 风格 wrapper: 事件地址/字段/尺寸都用 _data, 避免 wrapper.data_ptr()==0 被丢弃
        class Base(FakeTensor):
            def __init__(self):
                super().__init__(0x61, (1000,), itemsize=1)
                self.dtype = "torch.uint8"

        class Wrapper(FakeTensor):
            _data = Base()

        marks = []
        notes = []
        with mock.patch.object(tc, "torch", pytypes.SimpleNamespace(Tensor=FakeTensor)):
            tc._append_access_mark(
                marks, notes.append, Wrapper(0x50, (1000,), itemsize=4),
                "triton.k", is_read=True, is_write=False, is_output=False)
        self.assertEqual(len(marks), 1)
        self.assertEqual(len(notes), 1)
        self.assertIn("ptr=97;", marks[0])  # 0x61
        self.assertIn("dtype=torch.uint8", marks[0])
        self.assertIn("shape=(1000,)", marks[0])
        self.assertIn("tensor_size=1000", marks[0])

    def test_is_npu_tensor_torch_branch(self):
        tmod = pytypes.ModuleType("torch")

        class TBase:
            pass

        class NpuTen(TBase):
            is_npu = True

            def data_ptr(self):
                return 8

        class ExcludedTen(TBase):
            is_npu = True

            def data_ptr(self):
                return 8

        tmod.Tensor = TBase
        blocked = {
            "torch._subclasses.fake_tensor": None,
            "torch._subclasses.functional_tensor": None,
        }
        with mock.patch.object(tc, "torch", tmod):
            with _sysmod(blocked):
                self.assertTrue(tc.is_npu_tensor(NpuTen()))  # :104-108, excluded empty
                self.assertFalse(tc.is_npu_tensor(TBase()))  # isinstance ok, is_npu False
                self.assertTrue(tc.is_npu_tensor(FakeTensor(1, (1,))))  # not torch.Tensor -> :109-110
                self.assertFalse(tc.is_npu_tensor(object()))  # not torch.Tensor, no is_npu -> :111
            entries = self._torch_subclass_entries(ExcludedTen, ExcludedTen)
            with _sysmod(entries):
                self.assertFalse(tc.is_npu_tensor(ExcludedTen()))  # :105-107 excluded subclass
                self.assertTrue(tc.is_npu_tensor(NpuTen()))  # not excluded -> :108

    def test_is_npu_tensor_without_torch(self):
        with mock.patch.object(tc, "torch", None):
            self.assertTrue(tc.is_npu_tensor(FakeTensor(0x10, (2,))))  # :109-110
            self.assertFalse(tc.is_npu_tensor(pytypes.SimpleNamespace(is_npu=False, data_ptr=lambda: 1)))  # :111
            self.assertFalse(tc.is_npu_tensor(pytypes.SimpleNamespace(is_npu=True)))  # data_ptr missing
            self.assertFalse(tc.is_npu_tensor(object()))

    def test_kind_to_access_flags_inout(self):
        self.assertEqual(tc.kind_to_access_flags(tc.TENSOR_KIND_INOUT), (True, True, True))  # :124
        self.assertEqual(tc.kind_to_access_flags(2), (True, True, True))
        self.assertIsNone(tc.kind_to_access_flags(None))

    def test_extract_tensor_kinds_matrix(self):
        self.assertIsNone(tc.extract_tensor_kinds(None))  # :130
        self.assertIsNone(tc.extract_tensor_kinds({}))  # :141-142 missing key
        self.assertEqual(tc.extract_tensor_kinds({"tensor_kinds": [0, 2]}), [0, 2])
        self.assertEqual(tc.extract_tensor_kinds(pytypes.SimpleNamespace(tensor_kinds=[1])), [1])  # :135
        self.assertEqual(tc.extract_tensor_kinds(_GetKindsValue([2])), [2])  # :136-138 via .get()
        self.assertIsNone(tc.extract_tensor_kinds(_GetKindsBoom()))  # :139-140 -> :142
        self.assertIsNone(tc.extract_tensor_kinds({"tensor_kinds": ["x"]}))  # :145-146 int() fails
        self.assertIsNone(tc.extract_tensor_kinds({"tensor_kinds": 3}))  # non-iterable kind

    def test_extract_kernel_name_matrix(self):
        self.assertEqual(tc.extract_kernel_name({"name": "dictk"}), "triton.dictk")
        self.assertEqual(
            tc.extract_kernel_name(pytypes.SimpleNamespace(data={"name": "datak"})), "triton.datak"  # :153-160
        )
        self.assertEqual(
            tc.extract_kernel_name(pytypes.SimpleNamespace(data={"grid": 1})), "triton.unknown"  # data w/o name
        )
        self.assertEqual(tc.extract_kernel_name(_GetNoArg()), "triton.getdict")  # :161-165
        self.assertEqual(tc.extract_kernel_name(_GetTypeKeyOk()), "triton.typed")  # :166-170
        self.assertEqual(
            tc.extract_kernel_name(_GetTypeKeyNone(), pytypes.SimpleNamespace(name="attrn")), "triton.attrn"  # :168-169, :179
        )
        self.assertEqual(
            tc.extract_kernel_name(_GetTypeKeyBoom(), {"kernel_name": "keyk"}), "triton.keyk"  # :171-172, :176-177
        )
        self.assertEqual(
            tc.extract_kernel_name(_GetOtherError(), {"name": "packedk"}), "triton.packedk"  # :173-174, :176-177
        )
        self.assertEqual(
            tc.extract_kernel_name(None, pytypes.SimpleNamespace(kernel_name="attrkn")), "triton.attrkn"  # :179
        )
        self.assertEqual(tc.extract_kernel_name(None, {"kernel_name": "kn"}), "triton.kn")
        self.assertEqual(tc.extract_kernel_name(None, None), "triton.unknown")  # :180-181
        self.assertEqual(tc.extract_kernel_name(None, None, fallback="custom"), "triton.custom")
        self.assertEqual(tc.extract_kernel_name({"name": ""}), "triton.unknown")  # falsy -> fallback
        self.assertEqual(tc.extract_kernel_name({"name": 123}), "triton.123")  # str() coercion
        self.assertEqual(tc.extract_kernel_name({"name": "triton.kept"}), "triton.kept")  # prefix kept

    def test_is_packed_metadata_matrix(self):
        self.assertFalse(tc._is_packed_metadata(None))  # :217
        self.assertTrue(tc._is_packed_metadata({"tensor_kinds": [0]}))
        self.assertTrue(tc._is_packed_metadata({"tensor_kinds": (0,)}))
        self.assertTrue(tc._is_packed_metadata({"kernel_name": "k"}))  # :222-223
        self.assertTrue(tc._is_packed_metadata({"hash": "h"}))
        self.assertFalse(tc._is_packed_metadata({"other": 1}))  # :223
        self.assertTrue(tc._is_packed_metadata(pytypes.SimpleNamespace(tensor_kinds=[1])))  # :223-225
        self.assertTrue(tc._is_packed_metadata(pytypes.SimpleNamespace(kernel_name="k")))  # :226-227
        self.assertTrue(tc._is_packed_metadata(pytypes.SimpleNamespace(hash="h")))
        self.assertFalse(tc._is_packed_metadata(pytypes.SimpleNamespace()))  # :228
        self.assertFalse(tc._is_packed_metadata(object()))

    def test_is_launch_metadata_matrix(self):
        self.assertFalse(tc._is_launch_metadata(None))  # :232-233
        self.assertTrue(tc._is_launch_metadata({"name": "k"}))
        self.assertTrue(tc._is_launch_metadata({"grid": (1,)}))  # :235-236 grid fallback
        self.assertFalse(tc._is_launch_metadata({"name": ""}))  # empty name, no grid
        self.assertFalse(tc._is_launch_metadata({"name": 5}))  # non-str name
        self.assertFalse(tc._is_launch_metadata({}))
        self.assertTrue(tc._is_launch_metadata(pytypes.SimpleNamespace(data={"name": "k"})))  # :237-241
        self.assertFalse(tc._is_launch_metadata(pytypes.SimpleNamespace(data={"zz": 1})))  # :241 False
        self.assertFalse(tc._is_launch_metadata(object()))  # :238-240 getattr error
        self.assertTrue(tc._is_launch_metadata(pytypes.SimpleNamespace(get=lambda k=None: None)))  # :242-244
        self.assertFalse(tc._is_launch_metadata(_StrWithGet("s")))  # :243 str excluded
        self.assertFalse(tc._is_launch_metadata("plain"))
        self.assertFalse(tc._is_launch_metadata([1]))
        self.assertFalse(tc._is_launch_metadata((1, 2)))
        self.assertFalse(tc._is_launch_metadata(b"bytes"))

    def test_iter_tensor_args_with_kinds(self):
        t1, t2 = FakeTensor(0x21, (1,)), FakeTensor(0x22, (1,))
        got = list(tc.iter_tensor_args_with_kinds((t1, "pad", 2), [0]))
        self.assertEqual(got, [(t1, 0, False)])  # :260 non-npu args skipped
        got = list(tc.iter_tensor_args_with_kinds((t1, t2), [0]))
        self.assertEqual(got, [(t1, 0, False), (t2, None, True)])  # kinds exhausted
        got = list(tc.iter_tensor_args_with_kinds((t1,), None))
        self.assertEqual(got, [(t1, None, True)])

    def test_kinds_usable_branches(self):
        self.assertEqual(tc._kinds_usable(1, [0]), (True, ""))
        self.assertEqual(tc._kinds_usable(2, [0]), (False, "length_mismatch"))  # :274
        self.assertEqual(tc._kinds_usable(1, [9]), (False, "unknown_kind"))  # :277
        self.assertEqual(tc._kinds_usable(0, None), (False, "missing"))

    def test_metadata_summary(self):
        self.assertEqual(tc._metadata_summary({"a": 1}), "keys=['a']")  # :282-283
        self.assertEqual(tc._metadata_summary(pytypes.SimpleNamespace()), "type=SimpleNamespace")  # :284

    def test_append_access_mark_guards(self):
        marks = []
        called = []
        tc._append_access_mark(
            marks, called.append, FakeTensor(0x70, (2,)), "triton.ok", is_read=True, is_write=False, is_output=False
        )
        self.assertEqual(len(marks), 1)
        self.assertEqual(len(called), 1)

        class Boom(FakeTensor):
            def data_ptr(self):
                raise RuntimeError("no ptr")

        tc._append_access_mark(
            marks, called.append, Boom(0x71, (1,)), "triton.boom", is_read=True, is_write=True, is_output=True
        )
        self.assertEqual(len(marks), 1)  # :300-301 data_ptr raised -> return

        tc._append_access_mark(
            marks, called.append, FakeTensor(0, (1,)), "triton.zero", is_read=True, is_write=True, is_output=True
        )
        self.assertEqual(len(marks), 1)  # :302-303 null data_ptr -> return
        self.assertEqual(len(called), 1)


class TestEmitEvents(_TcGuard):
    """emit_triton_access_events / _default_mark / _ensure_mstx."""

    def test_skip_access_returns_begin_only_and_warns_once(self):
        marks, diags = [], []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            first = tc.emit_triton_access_events(
                "triton.sk", (), None, mark_fn=marks.append, skip_access=True, skip_access_reason="gated"
            )
            second = tc.emit_triton_access_events(
                "triton.sk", (), None, mark_fn=marks.append, skip_access=True, skip_access_reason="gated"
            )
        self.assertEqual(first, [tc.build_begin_mark("triton.sk")])  # :345 begin only
        self.assertEqual(second, first)
        self.assertEqual(marks, [first[0], first[0]])
        self.assertEqual(len([d for d in diags if "gated" in d]), 1)  # :338-341 dedup
        self.assertIn("triton.sk|gated", tc._SKIP_ACCESS_WARNED)

    def test_skip_access_preseeded_key_does_not_warn(self):
        tc._SKIP_ACCESS_WARNED.add("triton.pk|gated")
        diags = []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            out = tc.emit_triton_access_events(
                "triton.pk", (), None, mark_fn=lambda m: None, skip_access=True, skip_access_reason="gated"
            )
        self.assertEqual(out, [tc.build_begin_mark("triton.pk")])
        self.assertEqual([d for d in diags if "gated" in d], [])

    def test_kinds_length_mismatch_emits_unknown(self):
        t = FakeTensor(0x50, (2,))
        marks, diags = [], []
        packed = pytypes.SimpleNamespace(tag=1)
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            out = tc.emit_triton_access_events("triton.mm", (t,), [0, 1], mark_fn=marks.append, packed_metadata=packed)
            tc.emit_triton_access_events("triton.mm", (t,), [0, 1], mark_fn=marks.append, packed_metadata=packed)
        ac = [m for m in out if m.startswith("memscope-aten-ac:")]
        self.assertEqual(len(ac), 1)  # :369-370 unknown-direction mark
        self.assertIn("is_read=False", ac[0])
        self.assertIn("is_write=False", ac[0])
        mismatch = [d for d in diags if "length mismatch" in d]  # :354-355
        self.assertEqual(len(mismatch), 1)  # warned once
        self.assertIn("type=SimpleNamespace", mismatch[0])  # :284 via meta hint
        self.assertIn("kinds=2", mismatch[0])
        self.assertIn("tensors=1", mismatch[0])
        self.assertEqual(len([m for m in marks if m.startswith("memscope-aten-ac:")]), 2)

    def test_unknown_kind_emits_unknown(self):
        t = FakeTensor(0x51, (2,))
        diags = []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            out = tc.emit_triton_access_events(
                "triton.uk", (t,), [9], mark_fn=lambda m: None, packed_metadata={"kk": 1}
            )
        ac = [m for m in out if m.startswith("memscope-aten-ac:")]
        self.assertEqual(len(ac), 1)
        unknown = [d for d in diags if "unknown tensor_kinds value(s)" in d]  # :361
        self.assertEqual(len(unknown), 1)
        self.assertIn("keys=['kk']", unknown[0])  # :282-283 via meta hint

    def test_kind_missing_marks_unknown_direction(self):
        # _kinds_usable normally prevents kind exhaustion inside emit(); a
        # stateful is_npu_tensor (differs between counting and iteration)
        # drives the defensive kind_missing branch through the real iterator.
        t1, t2 = FakeTensor(0x30, (2,)), FakeTensor(0x31, (2,))
        marks = []
        seen = {}

        def flaky_is_npu(value):
            count = seen.get(id(value), 0)
            seen[id(value)] = count + 1
            if id(value) == id(t2):
                return count == 1  # non-NPU while counting, NPU while iterating
            return id(value) == id(t1)

        with mock.patch.object(tc, "is_npu_tensor", side_effect=flaky_is_npu):
            out = tc.emit_triton_access_events("triton.km", (t1, "pad", t2), [0], mark_fn=marks.append)
        ac = [m for m in out if m.startswith("memscope-aten-ac:")]
        self.assertEqual(len(ac), 2)
        self.assertIn("is_read=True", ac[0])  # kind 0 -> INPUT flags
        self.assertIn("is_read=False", ac[1])  # :376-377 kind_missing -> UNKNOWN

    def test_default_mark_without_mstx_returns(self):
        with mock.patch.object(tc, "mstx", None):
            self.assertIsNone(tc._default_mark("memscope-aten-b: name=x"))  # :394-395

    def test_default_mark_calls_mstx_mark(self):
        fake_mstx = mock.Mock()
        with mock.patch.object(tc, "mstx", fake_mstx):
            tc._default_mark("memscope-aten-e: name=y")  # :396
        fake_mstx.mark.assert_called_once_with("memscope-aten-e: name=y", None)

    def test_ensure_mstx_when_already_available(self):
        sentinel = mock.Mock()
        tc.mstx = sentinel
        self.assertTrue(tc._ensure_mstx())  # :401-402
        self.assertIs(tc.mstx, sentinel)

    def test_ensure_mstx_imports_fake_module(self):
        fake_mstx = pytypes.ModuleType("mstx")
        with _sysmod({"mstx": fake_mstx}):
            self.assertTrue(tc._ensure_mstx())  # :403-406
            self.assertIs(tc.mstx, fake_mstx)

    def test_ensure_mstx_unavailable_warns_once(self):
        diags = []
        with _sysmod({"mstx": None}):  # None in sys.modules blocks the import
            with mock.patch.object(tc, "_diag", side_effect=diags.append):
                self.assertFalse(tc._ensure_mstx())  # :407-411
                self.assertTrue(tc._MSTX_UNAVAILABLE_WARNED)
                before = len(diags)
                self.assertFalse(tc._ensure_mstx())  # :414, no second warning
                self.assertEqual(len(diags), before)
        self.assertTrue(any("mstx is unavailable" in d for d in diags))


class TestParseLaunchArgs(_TcGuard):
    PK = {"tensor_kinds": [1], "name": "unit_k"}
    META = {"name": "unit_k"}

    def test_standard_layout(self):
        t = FakeTensor(0x10, (2,))
        parsed = tc._parse_launch_args((1, 1, 1, None, None, self.PK, self.META, None, None, t))
        self.assertEqual(parsed, (self.PK, self.META, (t,), False))

    def test_scan_layout_kernel_args_in_range(self):
        t1, t2 = FakeTensor(0x11, (2,)), FakeTensor(0x12, (2,))
        parsed = tc._parse_launch_args((self.PK, self.META, None, None, t1, t2))  # :428-435
        self.assertEqual(parsed, (self.PK, self.META, (t1, t2), False))

    def test_scan_layout_short_with_launch_meta(self):
        t = FakeTensor(0x13, (2,))
        parsed = tc._parse_launch_args((7, 7, self.PK, self.META, t))  # :437-439, :442-444
        self.assertEqual(parsed, (self.PK, self.META, (t,), False))

    def test_scan_layout_short_none_meta(self):
        t = FakeTensor(0x14, (2,))
        parsed = tc._parse_launch_args((7, 7, self.PK, None, t))  # :440-441
        self.assertEqual(parsed, (self.PK, None, (t,), False))

    def test_scan_layout_strips_leading_nones(self):
        parsed = tc._parse_launch_args((7, 7, self.PK, self.META, None))  # :442-443
        self.assertEqual(parsed, (self.PK, self.META, (), False))

    def test_scan_layout_keeps_non_meta_head(self):
        t = FakeTensor(0x15, (2,))
        parsed = tc._parse_launch_args((7, 7, self.PK, "junk", t))
        self.assertEqual(parsed, (self.PK, None, ("junk", t), False))

    def test_no_packed_metadata_returns_none(self):
        self.assertIsNone(tc._parse_launch_args((1, 2, 3)))  # :447-448
        self.assertIsNone(tc._parse_launch_args(()))

    def test_kwargs_npu_flag(self):
        t = FakeTensor(0x16, (2,))
        args = (1, 1, 1, None, None, self.PK, self.META, None, None, t)
        parsed = tc._parse_launch_args(args, {"opt": FakeTensor(0x17, (2,))})
        self.assertEqual(parsed[3], True)  # :450-455
        self.assertEqual(tc._parse_launch_args(args, {"opt": 5})[3], False)
        self.assertEqual(tc._parse_launch_args(args, {})[3], False)
        self.assertIsNone(tc._parse_launch_args((1, 2), {"opt": FakeTensor(0x18, (2,))}))


class TestCollectorLifecycle(_TcGuard):
    """__del__ / enable early-return / import hooks."""

    def test_del_disables_when_not_finalizing(self):
        c = tc.TritonCollector()
        c.enabled = True
        c.__del__()  # :486-489
        self.assertFalse(c.enabled)

    def test_del_swallows_disable_error(self):
        c = tc.TritonCollector()
        c.enabled = True
        try:
            with mock.patch.object(c, "disable", side_effect=RuntimeError("boom")):
                c.__del__()  # :490-491
            self.assertTrue(c.enabled)
        finally:
            c.enabled = False
            c.disable()

    def test_del_skips_when_finalizing(self):
        c = tc.TritonCollector()
        c.enabled = True
        try:
            with mock.patch.object(sys, "is_finalizing", return_value=True):
                c.__del__()  # :487 False branch
            self.assertTrue(c.enabled)
        finally:
            c.enabled = False
            c.disable()

    def test_enable_without_mstx_uninstalls_and_returns(self):
        c = tc.TritonCollector()
        self.addCleanup(c.disable)
        diags = []
        with _no_triton_modules():
            with _sysmod({"mstx": None}):
                with mock.patch.object(tc, "_diag", side_effect=diags.append):
                    c.enable()
                    c.enable()  # repeated enable -> enable_calls accumulates
        self.assertTrue(c.enabled)
        self.assertEqual(c.stats["enable_calls"], 2)
        self.assertFalse(c._hooked)
        self.assertEqual(c._handlers, [])
        self.assertEqual(c._import_hooks, [])  # :500-501 returned before hook setup
        self.assertEqual(len([d for d in diags if "mstx is unavailable" in d]), 1)

    def test_on_driver_imported_triggers_install_when_enabled(self):
        c = tc.TritonCollector()
        with mock.patch.object(tc, "mstx", mock.Mock()):
            with mock.patch.object(c, "_try_install_hijacks") as install:
                c.enabled = True
                c._on_driver_imported(pytypes.ModuleType("m"))  # :523
                install.assert_called_once()
                c.enabled = False
                c._on_driver_imported(pytypes.ModuleType("m"))
                install.assert_called_once()  # disabled -> no install
        with mock.patch.object(tc, "mstx", None):
            with mock.patch.object(c, "_try_install_hijacks") as install2:
                c.enabled = True
                c._on_driver_imported(pytypes.ModuleType("m"))
                install2.assert_not_called()  # mstx None -> no install

    def test_ensure_import_hooks_with_existing_hook(self):
        c = tc.TritonCollector()
        sentinel = object()
        c._import_hooks = [sentinel]
        c._ensure_import_hooks()  # :527 early return
        self.assertEqual(c._import_hooks, [sentinel])
        c._import_hooks = []

    def test_ensure_import_hooks_failure_warns(self):
        c = tc.TritonCollector()
        diags = []
        with mock.patch.object(tc, "hijacker", side_effect=RuntimeError("boom")):
            with mock.patch.object(tc, "_diag", side_effect=diags.append):
                c._ensure_import_hooks()  # :537-538
        self.assertEqual(c._import_hooks, [])
        self.assertTrue(any("failed to register Triton driver import hook" in d for d in diags))

    def test_uninstall_import_hooks_swallows_release_error(self):
        c = tc.TritonCollector()
        c._import_hooks = [object()]  # release() raises TypeError for non-HijackHandler
        c._uninstall_import_hooks()  # :544-545
        self.assertEqual(c._import_hooks, [])


class TestActiveLauncherTargets(_TcGuard):
    """TritonCollector._active_launcher_targets full branch matrix."""

    def test_base_targets_without_triton(self):
        c = tc.TritonCollector()
        with _no_triton_modules():
            self.assertEqual(c._active_launcher_targets(), [(_DRV, "NPULauncher")])  # :550-572

    def test_seen_cls_from_driver_module(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        drv = pytypes.ModuleType(_DRV)
        drv.NPULauncher = L
        with _no_triton_modules():
            with _sysmod({_DRV: drv}):
                self.assertEqual(c._active_launcher_targets(), [(_DRV, "NPULauncher")])  # :553-558

    def test_driver_module_getattr_error_swallowed(self):
        c = tc.TritonCollector()
        with _no_triton_modules():
            with _sysmod({_DRV: _RaisingMod(_DRV)}):
                self.assertEqual(c._active_launcher_targets(), [(_DRV, "NPULauncher")])  # :559-560

    def test_active_cls_same_as_driver_returns_base(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        with _triton_env(driver_cls=L, active_launcher_cls=L):
            self.assertEqual(c._active_launcher_targets(), [(_DRV, "NPULauncher")])  # :562-572

    def test_active_cls_import_failure_returns_base(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        with _triton_env(driver_cls=L):  # no triton.runtime.driver entry
            self.assertEqual(c._active_launcher_targets(), [(_DRV, "NPULauncher")])  # :563-572

    def test_active_cls_hosted_on_new_module(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        x_cls = pytypes.new_class("XLauncher")
        x_cls.__module__ = "fake_ascend_host"
        c = tc.TritonCollector()
        try:
            with _triton_env(driver_cls=L, active_launcher_cls=x_cls):
                targets = c._active_launcher_targets()  # :574-589
            self.assertEqual(targets, [(_DRV, "NPULauncher"), ("fake_ascend_host", "XLauncher")])
            self.assertIs(sys.modules["fake_ascend_host"].XLauncher, x_cls)  # :578-582
        finally:
            sys.modules.pop("fake_ascend_host", None)

    def test_active_cls_host_setattr_failure_warns(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        x_cls = pytypes.new_class("XLauncher")
        x_cls.__module__ = "blocked_host_mod"
        c = tc.TritonCollector()
        diags = []
        with _sysmod({"blocked_host_mod": _BlockHost()}):
            with _triton_env(driver_cls=L, active_launcher_cls=x_cls):
                with mock.patch.object(tc, "_diag", side_effect=diags.append):
                    targets = c._active_launcher_targets()  # :582-585
        self.assertEqual(targets, [(_DRV, "NPULauncher")])
        self.assertTrue(any("cannot host active launcher blocked_host_mod.XLauncher" in d for d in diags))

    def test_active_cls_attr_already_hosted(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        x_cls = pytypes.new_class("XLauncher")
        x_cls.__module__ = "pre_host_mod"
        host = pytypes.ModuleType("pre_host_mod")
        host.XLauncher = x_cls
        c = tc.TritonCollector()
        with _sysmod({"pre_host_mod": host}):
            with _triton_env(driver_cls=L, active_launcher_cls=x_cls):
                targets = c._active_launcher_targets()  # :580 False, :586-588
        self.assertEqual(targets, [(_DRV, "NPULauncher"), ("pre_host_mod", "XLauncher")])

    def test_active_cls_key_already_seen_returns_base(self):
        x_cls = pytypes.new_class("NPULauncher")
        x_cls.__module__ = _DRV
        drv = pytypes.ModuleType(_DRV)  # no NPULauncher attr -> seen_cls stays empty
        c = tc.TritonCollector()
        with _triton_env(active_launcher_cls=x_cls):
            with _sysmod({_DRV: drv}):
                targets = c._active_launcher_targets()  # :586-587 key in seen_keys
        self.assertEqual(targets, [(_DRV, "NPULauncher")])

    def test_active_cls_plain_object_hosts_on_ascend(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        launcher = object()  # no __module__/__name__ -> "ascend"/"NPULauncher" fallbacks
        c = tc.TritonCollector()
        saved_ascend = sys.modules.pop("ascend", _MISSING)
        try:
            with _triton_env(driver_cls=L, active_launcher_cls=launcher):
                targets = c._active_launcher_targets()  # :574-575, :577-579
                self.assertEqual(targets, [(_DRV, "NPULauncher"), ("ascend", "NPULauncher")])
                self.assertIs(sys.modules["ascend"].NPULauncher, launcher)
        finally:
            sys.modules.pop("ascend", None)
            if saved_ascend is not _MISSING:
                sys.modules["ascend"] = saved_ascend


class TestTryInstallHijacks(_TcGuard):
    """_try_install_hijacks / _uninstall_hijacks."""

    def test_early_return_without_driver_or_triton(self):
        c = tc.TritonCollector()
        with _no_triton_modules():
            c._try_install_hijacks()  # :592-593
        self.assertFalse(c._hooked)
        self.assertEqual(c._handlers, [])
        self.assertEqual(c._hooked_targets, set())

    def test_empty_targets_returns(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        with _triton_env(driver_cls=L):
            with mock.patch.object(tc.TritonCollector, "_active_launcher_targets", return_value=[]):
                c._try_install_hijacks()  # :595-596
        self.assertFalse(c._hooked)
        self.assertEqual(c._handlers, [])

    def test_reinstall_when_targets_change(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        self.addCleanup(c.disable)
        with _triton_env(driver_cls=L, active_launcher_cls=L):
            with mock.patch.object(tc, "_ensure_mstx", return_value=True):
                c.enable()
            self.assertTrue(c._hooked)
            self.assertEqual(c._hooked_targets, {(_DRV, "NPULauncher")})
            self.assertEqual(len(c._handlers), 2)
            c._try_install_hijacks()  # :597-599 same targets -> early return
            self.assertEqual(len(c._handlers), 2)
            with mock.patch.object(
                tc.TritonCollector, "_active_launcher_targets", return_value=[("m_alt_mod", "AltLauncher")]
            ):
                c._try_install_hijacks()  # :598 False -> :600 uninstall + reinstall
            self.assertEqual(c._hooked_targets, {("m_alt_mod", "AltLauncher")})
            self.assertEqual(len(c._handlers), 2)
            c.disable()
        self.assertFalse(c._hooked)

    def test_missing_driver_module_target_skipped(self):
        c = tc.TritonCollector()
        with _no_triton_modules():
            with _sysmod({"triton": pytypes.ModuleType("triton")}):
                c._try_install_hijacks()  # :605-607 driver target absent -> continue
        self.assertFalse(c._hooked)
        self.assertEqual(c._handlers, [])
        self.assertEqual(c._hooked_targets, set())

    def test_hijacker_failure_releases_partial_handlers(self):
        class L:
            def __call__(self, *a, **k):
                return "ok"

        c = tc.TritonCollector()
        first = mock.Mock()
        diags = []
        released = []

        def booming_release(handler):
            released.append(handler)
            raise RuntimeError("release boom")

        with _triton_env(driver_cls=L):
            with mock.patch.object(tc, "hijacker", side_effect=[first, RuntimeError("boom")]):
                with mock.patch.object(tc, "release", side_effect=booming_release):
                    with mock.patch.object(tc, "_diag", side_effect=diags.append):
                        c._try_install_hijacks()  # :625-634
        self.assertEqual(released, [first])
        self.assertFalse(c._hooked)
        self.assertEqual(c._handlers, [])
        self.assertEqual(c._hooked_targets, set())
        self.assertTrue(any("failed to register Triton NPULauncher hijack" in d for d in diags))

    def test_uninstall_hijacks_release_error_warns(self):
        c = tc.TritonCollector()
        diags = []
        c._handlers = [object()]  # release() raises TypeError for non-HijackHandler
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            c._uninstall_hijacks()  # :640-641
        self.assertEqual(c._handlers, [])
        self.assertFalse(c._hooked)
        self.assertEqual(c._hooked_targets, set())
        self.assertTrue(any("failed to release Triton NPULauncher hijack" in d for d in diags))


class TestPrePostLauncherHooks(_TcGuard):
    """_pre_npu_launcher / _post_npu_launcher."""

    def test_pre_disabled_passthrough(self):
        c = tc.TritonCollector()
        args = (1, 2, 3)
        self.assertEqual(c._pre_npu_launcher(c, *args), ((c, *args), {}))  # :653-656
        self.assertEqual(c.stats["kernels_seen"], 0)

    def test_pre_unparseable_args_return(self):
        c = tc.TritonCollector()
        c.enabled = True
        self.addCleanup(c.disable)
        args = (1, 2, 3)
        self.assertEqual(c._pre_npu_launcher(c, *args), ((c, *args), {}))  # :658-661
        self.assertEqual(c.stats["kernels_seen"], 0)
        c.disable()

    def test_pre_flags_off_returns(self):
        c = tc.TritonCollector()
        c.enabled = True
        c.collect_launch = False
        c.collect_access = False
        self.addCleanup(c.disable)
        args = _args(FakeTensor(0x10, (2,)))
        self.assertEqual(c._pre_npu_launcher(c, *args), ((c, *args), {}))  # :666-669
        self.assertEqual(c.stats["kernels_seen"], 1)
        self.assertEqual(c.stats["launch_with_access"], 0)
        c.disable()

    def test_pre_access_gated_marks_begin_only(self):
        c = tc.TritonCollector()
        c.enabled = True
        c.collect_launch = True
        c.collect_access = False
        self.addCleanup(c.disable)
        marks = []
        with mock.patch.object(tc, "_default_mark", side_effect=marks.append):
            c._pre_npu_launcher(c, *_args(FakeTensor(0x20, (2,))))  # :670-677
        self.assertEqual(marks, [tc.build_begin_mark("triton.unit_k")])  # :674
        self.assertEqual(c.stats["access_gated"], 1)  # :675
        self.assertEqual(c.stats["access_skipped"], 1)  # :676
        self.assertEqual(c.stats["launch_with_access"], 0)
        self.assertTrue(c._tls.need_end)
        c.disable()

    def test_pre_kwargs_npu_skips_access(self):
        c = tc.TritonCollector()
        c.enabled = True
        self.addCleanup(c.disable)
        diags = []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            c._pre_npu_launcher(c, *_args(FakeTensor(0x21, (2,))), opt=FakeTensor(0x22, (2,)))  # :679-690
        self.assertEqual(c.stats["skip_kwargs"], 1)  # :688
        self.assertEqual(c.stats["access_skipped"], 1)  # :689
        self.assertEqual(c.stats["kernels_seen"], 1)
        reason = "NPU tensor(s) passed via kwargs; order vs tensor_kinds untrusted"
        self.assertIn("triton.unit_k|" + reason, tc._SKIP_ACCESS_WARNED)
        self.assertTrue(any("kwargs" in d for d in diags))
        c.disable()

    def test_pre_no_tensor_counts_no_tensor(self):
        c = tc.TritonCollector()
        c.enabled = True
        self.addCleanup(c.disable)
        diags = []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            c._pre_npu_launcher(c, *_args(1234))  # kernel arg is not an NPU tensor
        self.assertEqual(c.stats["no_tensor"], 1)  # :703-704
        self.assertEqual(c.stats["access_skipped"], 1)
        self.assertEqual(c.stats["launch_with_access"], 0)
        self.assertTrue(any("length mismatch" in d for d in diags))
        c.disable()

    def test_pre_unknown_kind_counts_unknown_access(self):
        c = tc.TritonCollector()
        c.enabled = True
        self.addCleanup(c.disable)
        diags = []
        with mock.patch.object(tc, "_diag", side_effect=diags.append):
            c._pre_npu_launcher(c, *_args(FakeTensor(0x23, (2,)), kinds=[9]))  # :705-707
        self.assertEqual(c.stats["launch_with_unknown_access"], 1)  # :706
        self.assertEqual(c.stats["access_emitted"], 1)  # :707
        self.assertEqual(c.stats["launch_with_access"], 0)
        self.assertTrue(any("unknown tensor_kinds value(s)" in d for d in diags))
        c.disable()

    def test_pre_known_kind_counts_launch_with_access(self):
        c = tc.TritonCollector()
        c.enabled = True
        self.addCleanup(c.disable)
        marks = []
        with mock.patch.object(tc, "_default_mark", side_effect=marks.append):
            c._pre_npu_launcher(c, *_args(FakeTensor(0x24, (2,)), kinds=[0]))  # :709-710
        self.assertEqual(c.stats["launch_with_access"], 1)
        self.assertEqual(c.stats["access_emitted"], 1)
        ac = [m for m in marks if m.startswith("memscope-aten-ac:")]
        self.assertEqual(len(ac), 1)
        self.assertIn("is_read=True", ac[0])
        self.assertEqual(c._tls.kernel_name, "triton.unit_k")
        c.disable()

    def test_post_end_event_exception_swallowed(self):
        c = tc.TritonCollector()
        c.enabled = True
        c.collect_launch = True
        c._tls.need_end = True
        c._tls.kernel_name = "triton.pk"
        with mock.patch.object(tc, "emit_triton_end_event", side_effect=RuntimeError("boom")):
            self.assertEqual(c._post_npu_launcher("ret"), "ret")  # :728-729
        self.assertFalse(hasattr(c._tls, "need_end"))  # finally cleared

    def test_post_end_event_emitted(self):
        c = tc.TritonCollector()
        c.enabled = True
        c.collect_launch = True
        c._tls.need_end = True
        c._tls.kernel_name = "triton.pk"
        marks = []
        with mock.patch.object(tc, "emit_triton_end_event", side_effect=lambda name, **kw: marks.append(name)):
            self.assertEqual(c._post_npu_launcher("ret"), "ret")
        self.assertEqual(marks, ["triton.pk"])

    def test_post_disabled_does_not_emit(self):
        c = tc.TritonCollector()
        c.enabled = False
        c._tls.need_end = True
        marks = []
        with mock.patch.object(tc, "emit_triton_end_event", side_effect=lambda name, **kw: marks.append(name)):
            self.assertEqual(c._post_npu_launcher("ret"), "ret")
        self.assertEqual(marks, [])
        self.assertFalse(hasattr(c._tls, "need_end"))


class TestModuleApi(_TcGuard):
    """Module-level enable/disable/stats API on the triton_collector singleton."""

    def test_module_level_api_functions(self):
        tcol = tc.triton_collector
        tcol.disable()
        self.addCleanup(tcol.disable)
        diags = []
        with _no_triton_modules():
            with _sysmod({"mstx": None}):
                with mock.patch.object(tc, "_diag", side_effect=diags.append):
                    tc.enable_triton_collector()  # :739
                    self.assertTrue(tcol.enabled)
                    self.assertTrue(tcol.collect_access)
                    tc.enable_triton_collector_with_access()  # :743
                    tc.enable_triton_collector_launch_only()  # :747
                    self.assertFalse(tcol.collect_access)
                    self.assertTrue(tcol.collect_launch)
                    stats = tc.get_triton_collector_stats()  # :755-756
                    self.assertIsInstance(stats, dict)
                    self.assertEqual(stats["enable_calls"], 3)
                    self.assertEqual(len([d for d in diags if "mstx is unavailable" in d]), 1)
                    tc.disable_triton_collector()  # :751
                    self.assertFalse(tcol.enabled)
        self.assertEqual(tcol._import_hooks, [])
        self.assertEqual(tc._MSTX_UNAVAILABLE_WARNED, False)  # disable resets the flag


def _real_triton_available():
    try:
        return importlib.util.find_spec("triton") is not None
    except Exception:
        return False


class TestZRealTriton(_TcGuard):
    """Cases needing a real triton install (skipped in slim local environments)."""

    @unittest.skipUnless(_real_triton_available(), "real triton is required")
    def test_active_targets_with_real_triton_and_fake_driver(self):
        c = tc.TritonCollector()
        saved = {k: v for k, v in sys.modules.items() if k == "triton" or k.startswith("triton.")}
        try:
            import triton  # noqa: F401  pylint: disable=unused-import

            class L:
                def __call__(self, *a, **k):
                    return "ok"

            fake_driver = pytypes.ModuleType(_DRV)
            fake_driver.NPULauncher = L
            sys.modules[_DRV] = fake_driver
            try:
                targets = c._active_launcher_targets()  # :563-589 against real triton
            finally:
                sys.modules.pop(_DRV, None)
                if _DRV in saved:
                    sys.modules[_DRV] = saved[_DRV]
            self.assertEqual(targets[0], (_DRV, "NPULauncher"))
            for entry in targets:
                self.assertIsInstance(entry, tuple)
                self.assertEqual(len(entry), 2)
                self.assertTrue(all(isinstance(part, str) for part in entry))
        finally:
            for key in list(sys.modules):
                if (key == "triton" or key.startswith("triton.")) and key not in saved:
                    sys.modules.pop(key, None)
            for key, value in saved.items():
                sys.modules[key] = value


if __name__ == "__main__":
    unittest.main()
