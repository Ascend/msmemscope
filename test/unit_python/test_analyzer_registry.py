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
analyzer/__init__.py 单元测试: 分析器注册表与对外 analyze/list/config 接口

运行: cd test/unit_python && python -m unittest -v test_analyzer_registry
不依赖 _msmemscope 编译产物(经由 analyzer_loader 按需加载)
"""

import contextlib
import io
import os
import tempfile
import unittest

from analyzer_loader import load_analyzer_package

_MINIMAL_LEAKS_CSV = (
    "ID,Device Id,Event,Event Type\n"
    "1,d0,MALLOC,HAL\n"
)


def _write_csv(content, suffix=".csv"):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return path


class TestAnalyzerRegistry(unittest.TestCase):
    def setUp(self):
        self.pkg = load_analyzer_package()

    def test_list_analyzers(self):
        self.assertEqual(self.pkg.list_analyzers(), ["leaks", "inefficient"])

    def test_get_analyzer_config_for_leaks(self):
        info = self.pkg.get_analyzer_config("leaks")
        self.assertEqual(info["config_class"], "LeaksConfig")
        self.assertEqual(info["parameters"], ["input_path", "mstx_info", "start_index"])

    def test_get_analyzer_config_for_inefficient(self):
        info = self.pkg.get_analyzer_config("inefficient")
        self.assertEqual(info["config_class"], "InefficientConfig")
        self.assertEqual(info["parameters"], ["input_path", "mem_size", "inefficient_type", "idle_threshold"])

    def test_get_analyzer_config_unknown_type_raises(self):
        with self.assertRaises(ValueError):
            self.pkg.get_analyzer_config("unknown")

    def test_analyze_unknown_type_raises(self):
        with self.assertRaises(ValueError):
            self.pkg.analyze("unknown")

    def test_analyze_leaks_end_to_end(self):
        path = _write_csv(_MINIMAL_LEAKS_CSV)
        self.addCleanup(os.unlink, path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = self.pkg.analyze("leaks", input_path=path, mstx_info="mark", start_index=0)
        self.assertIsNone(result)
        self.assertIn("fewer than 3 data points", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
