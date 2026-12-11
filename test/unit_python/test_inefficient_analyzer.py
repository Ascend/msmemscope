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
inefficient.py 单元测试: 文件读取/配置校验/事件流/三类低效识别/CSV&DB 回写

运行: cd test/unit_python && python -m unittest -v test_inefficient_analyzer
不依赖 _msmemscope 编译产物(经由 analyzer_loader 按需加载)
"""

import contextlib
import csv
import importlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analyzer_loader import load_analyzer

_HEADERS = [
    "ID", "Event", "Event Type", "Name", "Timestamp(ns)",
    "Process Id", "Thread Id", "Device Id", "Ptr", "Attr",
    "Call Stack(Python)", "Call Stack(C)",
]

_VALID_ROW_1 = "1,MALLOC,PTA,x,100,1,1,d0,0x10,size:1024,py,cpp"
_DIRTY_ROW = "abc,MALLOC,PTA,y,200,1,1,d0,0x20,size:2048,py,cpp"
_VALID_ROW_3 = "3,FREE,ATB,z,300,1,1,d0,0x10,,,"


def _write_csv(rows, headers=True, suffix=".csv"):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if headers:
            writer.writerow(_HEADERS)
        writer.writerows(rows)
    return path


def _row(event_id, event, event_type, attr="", pid=1, ptr="0x0", name=""):
    return [event_id, event, event_type, name, "0", pid, "1", "d0", ptr, attr, "", ""]


def _attr(allocation_id, size, access_type="PTA"):
    return f"{{allocation_id:{allocation_id},size:{size},type:{access_type}}}"


def _create_db(path, columns=None, rows=None, table="memscope_dump"):
    conn = sqlite3.connect(path)
    if columns is not None:
        cols = ",".join(f'"{c}" TEXT' for c in columns)
        conn.execute(f"CREATE TABLE {table} ({cols})")
        if rows:
            placeholders = ",".join("?" * len(columns))
            conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", rows)
    conn.commit()
    conn.close()


def _read_csv_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.reader(f))


class TestInefficientFileReading(unittest.TestCase):
    def setUp(self):
        self.ineff = load_analyzer("inefficient")
        self.analyzer = self.ineff.InefficientAnalyzer()

    def test_csv_dirty_rows_skipped_and_row_num_kept(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(",".join(_HEADERS) + "\n")
            f.write(_VALID_ROW_1 + "\n")
            f.write(_DIRTY_ROW + "\n")
            f.write(_VALID_ROW_3 + "\n")
        self.addCleanup(os.unlink, path)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            events = self.analyzer._read_csv_file(path)

        # 脏行(物理第3行)被跳过, 剩余行保持原始物理行号
        self.assertEqual([e.event_id for e in events], [1, 3])
        self.assertEqual([e.row_num for e in events], [2, 4])
        self.assertTrue(all(isinstance(e.event_id, int) for e in events))
        self.assertIn("WARNING: Cannot convert", buf.getvalue())
        self.assertIn("line 3", buf.getvalue())

    def test_csv_all_valid_rows_loaded(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(",".join(_HEADERS) + "\n")
            f.write(_VALID_ROW_1 + "\n")
            f.write(_VALID_ROW_3 + "\n")
        self.addCleanup(os.unlink, path)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            events = self.analyzer._read_csv_file(path)

        self.assertEqual([e.row_num for e in events], [2, 3])

    def test_csv_missing_headers_raises(self):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write("ID,Event\n1,MALLOC\n")
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ValueError) as ctx:
            self.analyzer._read_csv_file(path)
        self.assertIn("missing headers", str(ctx.exception))

    def test_file_to_events_rejects_unknown_suffix(self):
        fd, path = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        with self.assertRaises(ValueError):
            self.analyzer.file_to_events(Path(path))

    def test_db_dirty_rows_skipped_and_row_num_kept(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, _HEADERS, [tuple(_VALID_ROW_1.split(",")),
                                    tuple(_DIRTY_ROW.split(",")),
                                    tuple(_VALID_ROW_3.split(","))])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            # 与 _read_db_file 的 Path 类型约定保持一致(file_to_events 中即传入 Path)
            events = self.analyzer._read_db_file(Path(path))

        # DB 无表头, 行号从 1 开始; 脏行(第2行)被跳过
        self.assertEqual([e.event_id for e in events], [1, 3])
        self.assertEqual([e.row_num for e in events], [1, 3])
        self.assertTrue(all(isinstance(e.event_id, int) for e in events))
        self.assertIn("WARNING: Cannot convert", buf.getvalue())

    def test_db_all_valid_rows_loaded(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, _HEADERS, [tuple(_VALID_ROW_1.split(",")),
                                    tuple(_VALID_ROW_3.split(","))])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            events = self.analyzer._read_db_file(Path(path))

        self.assertEqual([e.row_num for e in events], [1, 2])

    def test_db_missing_table_returns_empty(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, None, table="other")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            events = self.analyzer._read_db_file(Path(path))
        self.assertEqual(events, [])
        self.assertIn("Failed to read database", buf.getvalue())

    def test_db_missing_headers_returns_empty(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, ["ID"], [("1",)])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            events = self.analyzer._read_db_file(Path(path))
        self.assertEqual(events, [])
        self.assertIn("missing headers", buf.getvalue())

    def test_db_operational_error_is_safe(self):
        buf = io.StringIO()
        with mock.patch.object(self.ineff.sqlite3, "connect",
                               side_effect=sqlite3.OperationalError("boom")), \
                contextlib.redirect_stdout(buf):
            events = self.analyzer._read_db_file(Path("unit.db"))
        self.assertEqual(events, [])
        self.assertIn("Database operation failed", buf.getvalue())

    def test_db_unexpected_error_is_safe(self):
        buf = io.StringIO()
        with mock.patch.object(self.ineff.sqlite3, "connect", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(buf):
            events = self.analyzer._read_db_file(Path("unit.db"))
        self.assertEqual(events, [])
        self.assertIn("Failed to read database", buf.getvalue())


class TestInefficientConfig(unittest.TestCase):
    def setUp(self):
        self.ineff = load_analyzer("inefficient")
        fd, self.path = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        self.addCleanup(os.unlink, self.path)

    def test_defaults(self):
        config = self.ineff.InefficientConfig(self.path)
        self.assertEqual(config.mem_size, 0)
        self.assertEqual(config.idle_threshold, 3000)
        self.assertEqual(
            config.inefficient_type,
            ["early_allocation", "late_deallocation", "temporary_idleness"],
        )

    def test_custom_values_and_single_string_type(self):
        config = self.ineff.InefficientConfig(
            self.path, mem_size=128, inefficient_type="early_allocation", idle_threshold=5)
        self.assertEqual(config.mem_size, 128)
        self.assertEqual(config.inefficient_type, ["early_allocation"])
        self.assertEqual(config.idle_threshold, 5)

    def test_invalid_mem_size(self):
        for value in (-1, 1.5, "1"):
            with self.assertRaises(ValueError):
                self.ineff.InefficientConfig(self.path, mem_size=value)

    def test_invalid_inefficient_type(self):
        for value in ([], "", "unknown_type", 42):
            with self.assertRaises(ValueError):
                self.ineff.InefficientConfig(self.path, inefficient_type=value)

    def test_invalid_idle_threshold(self):
        for value in (0, -1, "1"):
            with self.assertRaises(ValueError):
                self.ineff.InefficientConfig(self.path, idle_threshold=value)

    def test_write_permission_denied(self):
        def _access(_path, mode):
            return mode != os.W_OK

        with mock.patch.object(self.ineff.os, "access", side_effect=_access):
            with self.assertRaises(PermissionError):
                self.ineff.InefficientConfig(self.path)

    def test_import_error_branch_on_reload(self):
        buf = io.StringIO()
        with mock.patch("importlib.import_module", side_effect=ImportError("missing")), \
                contextlib.redirect_stdout(buf):
            reloaded = importlib.reload(self.ineff)
        self.assertIn("ERROR: Msleaks import sqlite3 failed", buf.getvalue())
        # 恢复正常模块状态, 避免影响同进程其他用例
        importlib.reload(reloaded)


class TestInefficientAnalyzeCsv(unittest.TestCase):
    """构造完整事件流, 端到端覆盖三类低效识别与 CSV 回写"""

    def setUp(self):
        self.ineff = load_analyzer("inefficient")
        self.rows = [
            _row(1, "MALLOC", "PTA", _attr(1, 100)),
            _row(2, "FREE", "PTA", _attr(1, 100)),
            _row(3, "ACCESS", "PTA", _attr(1, 100)),
            _row(4, "MALLOC", "PTA", _attr(2, 50)),
            _row(5, "ACCESS", "PTA", _attr(2, 50)),
            _row(6, "MALLOC", "PTA", _attr(3, 10)),
            _row(7, "FREE", "PTA", _attr(2, 50)),
            _row(8, "MALLOC", "PTA", _attr(4, 20)),
            _row(9, "ACCESS", "PTA", _attr(4, 20)),
            _row(10, "OP_LAUNCH", "ATEN_START"),
            _row(11, "OP_LAUNCH", "ATEN_END"),
            _row(12, "ACCESS", "PTA", _attr(4, 20)),
            # 过滤分支: 非 PTA/ATB 内存事件直接返回
            _row(13, "MALLOC", "OTHER", _attr(5, 1)),
            # Attr 缺失/非数字容错分支
            _row(14, "MALLOC", "PTA", ""),
            _row(15, "MALLOC", "PTA", "{allocation_id:abc,size:xyz,type:PTA}"),
        ]
        self.path = _write_csv(self.rows)
        self.addCleanup(os.unlink, self.path)

    def test_analyze_detects_three_inefficient_types_and_writes_back(self):
        analyzer = self.ineff.InefficientAnalyzer()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.analyze(self.ineff.InefficientConfig(self.path, idle_threshold=1))

        self.assertEqual(analyzer.data_format, "csv")
        self.assertEqual(analyzer.inefficient_results["2_1_1"], ["early_allocation"])
        self.assertEqual(analyzer.inefficient_results["5_1_4"], ["late_deallocation"])
        self.assertEqual(analyzer.inefficient_results["9_1_8"], ["temporary_idleness"])

        data = _read_csv_rows(self.path)
        attrs = {row[0]: row[9] for row in data[1:]}
        self.assertIn("inefficient_type:early_allocation", attrs["1"])
        self.assertIn("inefficient_type:late_deallocation", attrs["4"])
        self.assertIn("inefficient_type:temporary_idleness", attrs["8"])
        self.assertIn("written to csv", buf.getvalue())

    def test_check_inefficient_defaults(self):
        path = _write_csv([
            _row(1, "MALLOC", "PTA", _attr(1, 100)),
            _row(2, "FREE", "PTA", _attr(1, 100)),
            _row(3, "ACCESS", "PTA", _attr(1, 100)),
        ])
        self.addCleanup(os.unlink, path)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(self.ineff.check_inefficient(path))


class TestInefficientAnalyzeDb(unittest.TestCase):
    def setUp(self):
        self.ineff = load_analyzer("inefficient")

    def _make_db(self, rows):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, _HEADERS, rows)
        return path

    def test_analyze_db_detects_and_writes_back(self):
        attr = '{"allocation_id":"1","size":"100","type":"PTA"}'
        path = self._make_db([
            (1, "MALLOC", "PTA", "x", "0", 1, 1, "d0", "0x10", attr, "", ""),
            (2, "FREE", "PTA", "x", "0", 1, 1, "d0", "0x10", attr, "", ""),
            (3, "ACCESS", "PTA", "x", "0", 1, 1, "d0", "0x10", attr, "", ""),
        ])
        analyzer = self.ineff.InefficientAnalyzer()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            analyzer.analyze(self.ineff.InefficientConfig(path))

        self.assertEqual(analyzer.data_format, "db")
        self.assertEqual(analyzer.inefficient_results["1_1_1"], ["early_allocation"])
        self.assertIn("written to database", buf.getvalue())

        conn = sqlite3.connect(path)
        try:
            updated = conn.execute("SELECT Attr FROM memscope_dump WHERE ID = '1'").fetchone()[0]
        finally:
            conn.close()
        self.assertIn('"inefficient_type":"early_allocation"', updated)

    def test_analyze_db_with_atb_events_and_inflight_memory(self):
        """ATB 事件走 atb_pid_states; 操作进行中的内存事件命中 else 分支"""
        attr = "{allocation_id:1,size:100,type:ATB}"
        path = self._make_db([
            (1, "OP_LAUNCH", "ATB_START", "x", "0", 1, 1, "d0", "", "", "", ""),
            (2, "MALLOC", "ATB", "x", "0", 1, 1, "d0", "0x10", attr, "", ""),
            (3, "OP_LAUNCH", "ATB_END", "x", "0", 1, 1, "d0", "", "", "", ""),
            (4, "FREE", "ATB", "x", "0", 1, 1, "d0", "0x10", attr, "", ""),
        ])
        analyzer = self.ineff.InefficientAnalyzer()
        with contextlib.redirect_stdout(io.StringIO()):
            analyzer.analyze(self.ineff.InefficientConfig(path))
        self.assertIn("1_1", analyzer.memory_state)


class TestInefficientInternals(unittest.TestCase):
    def setUp(self):
        self.ineff = load_analyzer("inefficient")
        self.analyzer = self.ineff.InefficientAnalyzer()
        self.analyzer.config = mock.Mock(mem_size=0, idle_threshold=1,
                                         inefficient_type=["early_allocation",
                                                           "late_deallocation",
                                                           "temporary_idleness"])
        self.analyzer.data_format = "csv"

    def _event(self, **kwargs):
        values = dict(event_id=1, event="MALLOC", event_type="PTA", name="", pid=1,
                      allocation_id=1, size=100, api_id=0, inefficient_type=[],
                      row_num=1, access_type="")
        values.update(kwargs)
        return self.ineff.IneffEvent(**values)

    def _state(self, **kwargs):
        values = dict(api_tmp=[], api_id=0, malloc_api_tmp_id=self.ineff.MAX_UINT64,
                      free_api_tmp_id=self.ineff.MAX_UINT64, is_operation_started=False)
        values.update(kwargs)
        return self.ineff.PidState(**values)

    def test_analysis_ignores_allocation_not_started_with_malloc(self):
        event = self._event(event="FREE")
        self.analyzer.memory_state["1_1"] = [self._event(event="FREE")]
        self.assertIsNone(self.analyzer._inefficient_analysis(event, {}))

    def test_analysis_access_without_free_returns_early(self):
        event = self._event(event="ACCESS", api_id=2)
        self.analyzer.memory_state["1_1"] = [self._event(api_id=1), event]
        pid_states = {1: self._state(api_id=2)}
        self.assertIsNone(self.analyzer._inefficient_analysis(event, pid_states))

    def test_early_allocation_skips_marked_state(self):
        event = self._event(event="ACCESS", api_id=2)
        self.analyzer.memory_state["1_1"] = [self._event(inefficient_type=["early_allocation"]), event]
        self.analyzer._early_allocation(event, {})

    def test_early_allocation_returns_without_cross_api_access(self):
        event = self._event(event="ACCESS", api_id=1)
        self.analyzer.memory_state["1_1"] = [self._event(api_id=1), event]
        pid_states = {1: self._state(api_id=1, free_api_tmp_id=2)}
        self.analyzer._early_allocation(event, pid_states)

    def test_late_deallocation_returns_without_last_access(self):
        event = self._event(event="FREE", api_id=2)
        self.analyzer.memory_state["1_1"] = [self._event(api_id=1), event]
        pid_states = {1: self._state(api_id=2, malloc_api_tmp_id=1)}
        self.analyzer._late_deallocation(event, pid_states)

    def test_late_deallocation_returns_when_last_access_in_current_api(self):
        event = self._event(event="FREE", api_id=2)
        access = self._event(event="ACCESS", api_id=2)
        self.analyzer.memory_state["1_1"] = [self._event(api_id=1), access, event]
        pid_states = {1: self._state(api_id=2, malloc_api_tmp_id=1)}
        self.analyzer._late_deallocation(event, pid_states)

    def test_temporary_idleness_skips_marked_state(self):
        event = self._event(event="ACCESS", api_id=2)
        self.analyzer.memory_state["1_1"] = [
            self._event(inefficient_type=["temporary_idleness"]),
            self._event(event="ACCESS", api_id=1),
            event,
        ]
        self.analyzer._temporary_idleness(event)

    def test_temporary_idleness_requires_two_access_events(self):
        event = self._event(event="ACCESS", api_id=2)
        self.analyzer.memory_state["1_1"] = [self._event(api_id=1), event]
        self.analyzer._temporary_idleness(event)

    def test_update_attr_with_and_without_braces(self):
        self.assertEqual(
            self.analyzer._update_attr("{size:1}", ["early_allocation"]),
            "{size:1,inefficient_type:early_allocation}",
        )
        self.assertEqual(
            self.analyzer._update_attr("size:1", ["late_deallocation"]),
            "{size:1,inefficient_type:late_deallocation}",
        )
        self.assertEqual(
            self.analyzer._update_attr("", ["temporary_idleness"]),
            "{inefficient_type:temporary_idleness}",
        )

    def test_write_back_db_invalid_table_raises(self):
        with self.assertRaises(ValueError):
            self.analyzer._write_back_db(Path("unit.db"), db_table="memscope_dump")

    def test_write_back_db_missing_record_warns(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        _create_db(path, _HEADERS, [(1, "MALLOC", "PTA", "x", "0", 1, 1, "d0", "", "", "", "")])
        self.analyzer.data_format = "db"
        self.analyzer.inefficient_results["1_1_999"] = ["early_allocation"]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.analyzer._write_back_db(Path(path))
        self.assertIn("No record with ID=999", buf.getvalue())

    def _conn_with_execute_error(self, exc):
        conn = mock.MagicMock()
        conn.cursor.return_value.execute.side_effect = exc
        return conn

    def test_write_back_db_operational_error_rolls_back(self):
        conn = self._conn_with_execute_error(sqlite3.OperationalError("boom"))
        buf = io.StringIO()
        with mock.patch.object(self.ineff.sqlite3, "connect", return_value=conn), \
                contextlib.redirect_stdout(buf):
            self.analyzer._write_back_db(Path("unit.db"))
        self.assertIn("Database operation failed", buf.getvalue())
        conn.rollback.assert_called_once()

    def test_write_back_db_generic_error_rolls_back(self):
        conn = self._conn_with_execute_error(RuntimeError("boom"))
        buf = io.StringIO()
        with mock.patch.object(self.ineff.sqlite3, "connect", return_value=conn), \
                contextlib.redirect_stdout(buf):
            self.analyzer._write_back_db(Path("unit.db"))
        self.assertIn("Failed to write to database", buf.getvalue())
        conn.rollback.assert_called_once()


class TestShadowEventSkipped(unittest.TestCase):
    """影子事件(shadow:true)不参与离线低效显存判定(对齐在线EventRouter跳过语义)"""

    def setUp(self):
        self.ineff = load_analyzer("inefficient")

    def _base_rows(self, free_attr):
        return [
            [1, "MALLOC", "PTA", "m", 100, 1, 1, 0, "0x10", "{allocation_id:1,size:1024}", "", ""],
            [2, "ACCESS", "PTA", "a", 200, 1, 1, 0, "0x10", "{allocation_id:1,size:1024}", "", ""],
            [3, "MALLOC", "PTA", "m2", 300, 1, 1, 0, "0x20", "{allocation_id:2,size:1024}", "", ""],
            [4, "FREE", "PTA", "f", 400, 1, 1, 0, "0x10", free_attr, "", ""],
        ]

    def _analyze_csv(self, rows):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(_HEADERS)
            writer.writerows(rows)
        self.addCleanup(os.unlink, path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.ineff.check_inefficient(input_path=path)
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def test_csv_shadow_free_not_late_deallocation(self):
        content = self._analyze_csv(self._base_rows("{allocation_id:1,size:1024,shadow:true}"))
        self.assertNotIn("late_deallocation", content)

    def test_csv_real_free_still_late_deallocation(self):
        content = self._analyze_csv(self._base_rows("{allocation_id:1,size:1024}"))
        self.assertIn("late_deallocation", content)

    def test_db_shadow_free_not_late_deallocation(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        conn = sqlite3.connect(path)
        self.addCleanup(conn.close)
        conn.execute(
            "CREATE TABLE memscope_dump (%s)" % ",".join(f'"{h}" TEXT' for h in _HEADERS))
        conn.executemany(
            "INSERT INTO memscope_dump VALUES (%s)" % ",".join("?" * len(_HEADERS)),
            self._base_rows('{"allocation_id":"1","size":"1024","shadow":"true"}'))
        conn.commit()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.ineff.check_inefficient(input_path=path)
        attrs = [str(row[0]) for row in conn.execute("SELECT Attr FROM memscope_dump")]
        self.assertNotIn("late_deallocation", " ".join(attrs))


if __name__ == "__main__":
    unittest.main()
