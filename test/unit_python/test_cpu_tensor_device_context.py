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
"""Exercise DeviceContext with real torch factories and the real hijacker."""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

try:
    import torch
except ModuleNotFoundError as exc:
    if exc.name != "torch":
        raise
    torch = None


@unittest.skipUnless(torch is not None and hasattr(torch, "device"), "requires real torch")
class TestCpuTensorDeviceContext(unittest.TestCase):
    def test_device_context_during_and_after_registration(self):
        from torch.utils._device import _device_constructors

        package = types.ModuleType("msmemscope")
        package.__path__ = [str(Path(__file__).resolve().parents[2] / "python" / "msmemscope")]
        native = types.ModuleType("msmemscope._msmemscope")
        native._report_cpu_tensor = MagicMock(return_value=True)
        package._msmemscope = native
        modules = {package.__name__: package, native.__name__: native}
        with patch.dict(sys.modules, modules), patch.object(sys, "meta_path", sys.meta_path.copy()):
            from msmemscope import cpu_tensor_collection as collection

            for warm in (False, True):
                with self.subTest(warm=warm):
                    _device_constructors.cache_clear()
                    if warm:
                        _device_constructors()
                    self._check_registration(collection, native._report_cpu_tensor)

    def _check_registration(self, collection, report):
        original = torch.arange
        hijacker = collection.hijacker
        source = torch.ones(2, device="cpu")
        during = []

        def register(**kwargs):
            handler = hijacker(**kwargs)
            # 在 arange 刚被替换时模拟业务调用，避免依赖线程调度。
            if kwargs["function"] == "arange":
                with torch.device("meta"):
                    during.append(torch.arange(2).device.type)
            return handler

        try:
            with patch.object(collection, "hijacker", register):
                collection._register_handlers()
            self.assertIsNot(torch.arange, original)
            self.assertEqual(during, ["meta"])
            with torch.device("meta"):
                self.assertEqual(torch.arange(2).device.type, "meta")
                self.assertEqual(torch.tensor([1]).device.type, "meta")
                self.assertEqual(torch.empty_like(source).device.type, "cpu")
                report.reset_mock()
                cpu = torch.arange(2, device="cpu")
                self.assertEqual(cpu.device.type, "cpu")
                report.assert_called_once()
        finally:
            collection.disable_cpu_tensor_collect()
        self.assertIs(torch.arange, original)
        with torch.device("meta"):
            self.assertEqual(torch.arange(2).device.type, "meta")


if __name__ == "__main__":
    unittest.main()
