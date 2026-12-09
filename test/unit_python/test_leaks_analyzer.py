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
leaks.py 单元测试: CSV 读取校验/配置校验/泄漏分析/打印

运行: cd test/unit_python && python -m unittest -v test_leaks_analyzer
不依赖 _msmemscope 编译产物(经由 analyzer_loader 按需加载)
"""

import contextlib
import csv
import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from analyzer_loader import load_analyzer

_LEAK_HEADERS = ["ID", "Device Id", "Event", "Event Type", "Name", "Ptr", "Attr"]

_MARK_ROWS = [
    (1, "d0", "MSTX", "Mark", "markA", "", ""),
    (2, "d0", "MALLOC", "HAL", "", "0x100", "size:1048576"),
    (2, "d0", "IGNORED", "PTA", "", "0x1", ""),
    (3, "d0", "MSTX", "Mark", "markA", "", ""),
    (3, "d0", "MALLOC", "HAL", "", "0x777", "bad_attr"),
    (4, "d0", "FREE", "HAL", "", "0x999", ""),
    (5, "d0", "MSTX", "Mark", "markA", "", ""),
    (6, "d0", "MALLOC", "HAL", "", "0x200", "size:1"),
    # d1: 分配后正常释放, 无泄漏
    (1, "d1", "MSTX", "Mark", "markA", "", ""),
    (2, "d1", "MALLOC", "HAL", "", "0x300", "size:1"),
    (3, "d1", "MSTX", "Mark", "markA", "", ""),
    (4, "d1", "FREE", "HAL", "", "0x300", ""),
    (5, "d1", "MSTX", "Mark", "markA", "", ""),
    # d2: MSTX 打点不足 3 个
    (1, "d2", "MSTX", "Mark", "markA", "", ""),
    (2, "d2", "MALLOC", "HAL", "", "0x400", "size:1"),
    # N/A 设备直接跳过
    (1, "N/A", "MSTX", "Mark", "markA", "", ""),
    (2, "N/A", "MALLOC", "HAL", "", "0x500", "size:1"),
]


def _write_csv(content, suffix=".csv"):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return path


def _write_rows(rows, headers=_LEAK_HEADERS):
    fd, path = tempfile.mkstemp(suffix=".csv")
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


class TestLeaksReadFile(unittest.TestCase):
    def setUp(self):
        self.leaks = load_analyzer("leaks")

    def _analyzer(self, header, rows):
        """构造带 input_path 配置的 LeaksAnalyzer, 捕获 stdout"""
        path = _write_csv(header + "\n" + "".join(rows))
        analyzer = self.leaks.LeaksAnalyzer()
        analyzer.config = SimpleNamespace(input_path=path)
        self.addCleanup(os.unlink, path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = analyzer.read_file()
        return analyzer, ok, buf.getvalue()

    def test_missing_id_header_rejected(self):
        analyzer, ok, _ = self._analyzer("Device Id,Event", ["d0,MALLOC\n"])
        self.assertFalse(ok)
        self.assertIn("missing headers ['ID']", analyzer.error)

    def test_missing_device_id_header_rejected(self):
        analyzer, ok, _ = self._analyzer("ID,Event", ["1,MALLOC\n"])
        self.assertFalse(ok)
        self.assertIn("missing headers ['Device Id']", analyzer.error)

    def test_empty_file_rejected_without_crash(self):
        analyzer, ok, _ = self._analyzer("", [])
        self.assertFalse(ok)
        self.assertIn("missing headers", analyzer.error)

    def test_dirty_id_row_skipped_with_warning(self):
        analyzer, ok, output = self._analyzer(
            "Device Id,ID,Event",
            ["d0,1,MALLOC\n", "d0,abc,FREE\n", "d0,3,MALLOC\n"],
        )
        self.assertTrue(ok)
        self.assertEqual(len(analyzer.device_events["d0"]), 2)
        self.assertIn("WARNING: Cannot convert", output)
        self.assertIn("line 3, device d0", output)

    def test_rows_grouped_by_device(self):
        analyzer, ok, _ = self._analyzer(
            "Device Id,ID,Event",
            ["d0,1,MALLOC\n", "d1,5,MALLOC\n", "d0,6,FREE\n"],
        )
        self.assertTrue(ok)
        self.assertEqual(len(analyzer.device_events["d0"]), 2)
        self.assertEqual(len(analyzer.device_events["d1"]), 1)

    def test_missing_file_reports_file_not_found(self):
        analyzer = self.leaks.LeaksAnalyzer()
        analyzer.config = SimpleNamespace(input_path="/nonexistent/unit_leaks.csv")
        self.assertFalse(analyzer.read_file())
        self.assertIn("File not found", analyzer.error)

    def test_permission_error_reported(self):
        analyzer = self.leaks.LeaksAnalyzer()
        analyzer.config = SimpleNamespace(input_path="/nonexistent/unit_leaks.csv")
        with mock.patch("builtins.open", side_effect=PermissionError):
            self.assertFalse(analyzer.read_file())
        self.assertIn("Permission denied", analyzer.error)

    def test_csv_parsing_error_reported(self):
        path = _write_csv("ID,Device Id\n1,d0\n")
        self.addCleanup(os.unlink, path)
        analyzer = self.leaks.LeaksAnalyzer()
        analyzer.config = SimpleNamespace(input_path=path)
        with mock.patch.object(self.leaks.csv, "DictReader", side_effect=csv.Error("bad")):
            self.assertFalse(analyzer.read_file())
        self.assertIn("CSV parsing error", analyzer.error)

    def test_unexpected_error_reported(self):
        analyzer = self.leaks.LeaksAnalyzer()
        analyzer.config = SimpleNamespace(input_path="/nonexistent/unit_leaks.csv")
        with mock.patch("builtins.open", side_effect=RuntimeError("boom")):
            self.assertFalse(analyzer.read_file())
        self.assertIn("Unexpected error", analyzer.error)


class TestLeaksConfig(unittest.TestCase):
    def setUp(self):
        self.leaks = load_analyzer("leaks")
        self.path = _write_csv("ID,Device Id\n1,d0\n")
        self.addCleanup(os.unlink, self.path)

    def test_valid_config(self):
        config = self.leaks.LeaksConfig(self.path, "mark", 1)
        self.assertEqual(config.mstx_info, "mark")
        self.assertEqual(config.start_index, 1)

    def test_non_csv_rejected(self):
        db_path = _write_csv("ID,Device Id\n1,d0\n", suffix=".db")
        self.addCleanup(os.unlink, db_path)
        with self.assertRaises(ValueError):
            self.leaks.LeaksConfig(db_path, "mark", 0)

    def test_non_string_mstx_rejected(self):
        with self.assertRaises(TypeError):
            self.leaks.LeaksConfig(self.path, 123, 0)

    def test_blank_mstx_rejected(self):
        with self.assertRaises(ValueError):
            self.leaks.LeaksConfig(self.path, "   ", 0)

    def test_invalid_start_index_rejected(self):
        for value in (-1, 1.5, "0"):
            with self.assertRaises(ValueError):
                self.leaks.LeaksConfig(self.path, "mark", value)


class TestLeaksAnalyze(unittest.TestCase):
    def setUp(self):
        self.leaks = load_analyzer("leaks")

    def test_analyze_reports_leak_and_no_leak_devices(self):
        path = _write_rows(_MARK_ROWS)
        self.addCleanup(os.unlink, path)
        analyzer = self.leaks.LeaksAnalyzer()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.analyze(self.leaks.LeaksConfig(path, "markA", 0))

        output = buf.getvalue()
        self.assertIn("Detected memory leaks on device d0", output)
        self.assertIn("Direct Hal memory leak of 1.0 Mb(s) at 0x100", output)
        self.assertIn("No hal memory leaks detected on device d1.", output)
        self.assertIn("Device d2 has fewer than 3 data points", output)
        self.assertNotIn("device N/A", output)
        self.assertIn("Malformed HAL MALLOC Attr for event 3", output)

    def test_start_index_out_of_bounds_is_reported(self):
        path = _write_rows([
            (1, "d0", "MSTX", "Mark", "markA", "", ""),
            (2, "d0", "MSTX", "Mark", "markA", "", ""),
            (3, "d0", "MSTX", "Mark", "markA", "", ""),
        ])
        self.addCleanup(os.unlink, path)
        analyzer = self.leaks.LeaksAnalyzer()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.analyze(self.leaks.LeaksConfig(path, "markA", 5))
        self.assertIn("is out of bounds", buf.getvalue())

    def test_analyze_returns_when_read_file_fails(self):
        analyzer = self.leaks.LeaksAnalyzer()
        config = mock.Mock()
        config.input_path = "/nonexistent/unit_leaks.csv"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.analyze(config)
        self.assertIn("Initialization failed", buf.getvalue())

    def test_print_leaks_result_without_leaks_prints_nothing(self):
        analyzer = self.leaks.LeaksAnalyzer()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.print_leaks_result()
        self.assertEqual(buf.getvalue(), "")

    def test_check_leaks_convenience(self):
        path = _write_csv(
            "ID,Device Id,Event,Event Type,Name,Ptr,Attr\n"
            "1,d0,MSTX,Mark,markA,,\n"
            "2,d0,MSTX,Mark,markA,,\n"
            "3,d0,MSTX,Mark,markA,,\n"
        )
        self.addCleanup(os.unlink, path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertIsNone(self.leaks.check_leaks(path, "markA", 0))
        self.assertIn("No hal memory leaks detected on device d0.", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
