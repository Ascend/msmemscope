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
"""输入文件大小上限环境变量测试 + 输入路径公共校验测试。"""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analyzer_loader import load_analyzer

GIB = 1024 ** 3


def _write_temp_file(suffix=".csv", content=""):
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return path


def _stat_with_uid(path, uid):
    """返回真实 stat 结果, 仅替换 st_uid 字段"""
    st = os.stat(path)
    return os.stat_result((
        st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid, st.st_gid,
        st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
    ))


@contextlib.contextmanager
def _patched_getuid(base, uid):
    with mock.patch.object(base.os, "getuid", create=True, return_value=uid):
        yield


class TestMaxFileSize(unittest.TestCase):
    def setUp(self):
        self.base = load_analyzer("base")
        self.env = self.base.MAX_FILE_SIZE_ENV

    def test_default_limit(self):
        with mock.patch.dict(os.environ, {self.env: ""}):
            self.assertEqual(self.base._get_max_file_size_bytes(), 8 * GIB)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {self.env: "2"}):
            self.assertEqual(self.base._get_max_file_size_bytes(), 2 * GIB)

    def test_invalid_env_fallback(self):
        with mock.patch.dict(os.environ, {self.env: "invalid"}):
            self.assertEqual(self.base._get_max_file_size_bytes(), 8 * GIB)


class TestAnalysisConfigPostInit(unittest.TestCase):
    def setUp(self):
        self.base = load_analyzer("base")
        self.path = _write_temp_file(content="ID\n")
        self.addCleanup(os.unlink, self.path)

    def _config(self):
        return self.base.AnalysisConfig(self.path)

    def test_init_sets_input_path(self):
        with _patched_getuid(self.base, os.stat(self.path).st_uid):
            self.assertEqual(self._config().input_path, self.path)

    def test_valid_file_passes(self):
        with _patched_getuid(self.base, os.stat(self.path).st_uid):
            self._config().__post_init__()

    def test_warns_when_running_as_root_and_not_owner(self):
        fake_stat = _stat_with_uid(self.path, 12345)
        buf = io.StringIO()
        with mock.patch.object(Path, "stat", return_value=fake_stat), \
                _patched_getuid(self.base, 0), \
                contextlib.redirect_stdout(buf):
            self._config().__post_init__()
        self.assertIn("running as user root", buf.getvalue())

    def test_warns_when_not_owner(self):
        fake_stat = _stat_with_uid(self.path, 12345)
        buf = io.StringIO()
        with mock.patch.object(Path, "stat", return_value=fake_stat), \
                _patched_getuid(self.base, 999), \
                contextlib.redirect_stdout(buf):
            self._config().__post_init__()
        self.assertIn("not owned by the current user", buf.getvalue())

    def test_missing_or_non_regular_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            with _patched_getuid(self.base, os.stat(tmp_dir).st_uid):
                with self.assertRaises(FileNotFoundError):
                    self.base.AnalysisConfig(tmp_dir).__post_init__()

    def test_unreadable_file_raises_permission_error(self):
        with _patched_getuid(self.base, os.stat(self.path).st_uid):
            with mock.patch.object(self.base.os, "access", return_value=False):
                with self.assertRaises(PermissionError):
                    self._config().__post_init__()

    def test_oversized_file_raises_value_error(self):
        with _patched_getuid(self.base, os.stat(self.path).st_uid):
            with mock.patch.object(self.base, "_get_max_file_size_bytes", return_value=0):
                with self.assertRaises(ValueError) as ctx:
                    self._config().__post_init__()
        self.assertIn("exceeding the maximum allowed size", str(ctx.exception))

    def test_too_long_path_raises_value_error(self):
        with _patched_getuid(self.base, os.stat(self.path).st_uid):
            with mock.patch.object(self.base, "INPUT_STR_MAX_LEN", 4):
                with self.assertRaises(ValueError) as ctx:
                    self._config().__post_init__()
        self.assertIn("Max allowed length", str(ctx.exception))

    def test_unsupported_extension_raises_value_error(self):
        txt_path = _write_temp_file(suffix=".txt")
        self.addCleanup(os.unlink, txt_path)
        with _patched_getuid(self.base, os.stat(txt_path).st_uid):
            with self.assertRaises(ValueError) as ctx:
                self.base.AnalysisConfig(txt_path).__post_init__()
        self.assertIn("Unsupported file type", str(ctx.exception))

    def test_base_analyzer_abstract_body_is_noop(self):
        self.assertIsNone(self.base.BaseAnalyzer.analyze(object(), None))


if __name__ == "__main__":
    unittest.main()
