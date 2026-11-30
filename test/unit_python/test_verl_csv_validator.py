#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This file is a part of the MindStudio Project.
# Licensed under Mulan PSL v2.
"""Tests for the VERL real-model CSV validator."""

import csv
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path


_VALIDATOR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "..",
    "example",
    "decompose",
    "verl",
    "validate_csv.py",
)
_SPEC = importlib.util.spec_from_file_location("verl_csv_validator", _VALIDATOR)
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


class VerlCsvValidatorTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.csv_path = Path(self.temp_dir.name) / "memory.csv"
        self.result_path = Path(self.temp_dir.name) / "result.log"
        self.result = {
            "ok": True,
            "version": "0.7.0",
            "model_class": "Qwen3ForCausalLM",
            "parameters": 596_049_920,
            "auto_targets_after_activation": 104,
            "expected_addresses": {
                "weight": ["0x1100"],
                "gradient": ["0x2100"],
                "optimizer_state": ["0x3100"],
            },
            "matches": {
                memory_type: {"matched": 1, "expected": 1, "missing": []}
                for memory_type in _MODULE.MEMORY_TYPES
            },
            "snapshot_matches": {
                "weight": [self._snapshot("0x1100", "0x1000", 512)],
                "gradient": [self._snapshot("0x2100", "0x2000", 512)],
                "optimizer_state": [self._snapshot("0x3100", "0x3000", 512)],
            },
        }

    @staticmethod
    def _snapshot(tensor, block, block_size):
        return {
            "tensor": tensor,
            "block": block,
            "block_size": block_size,
            "state": "active_allocated",
        }

    def _write_result(self):
        self.result_path.write_text(
            _MODULE.RESULT_PREFIX + json.dumps(self.result) + "\n",
            encoding="utf-8",
        )

    def _write_csv(self, include_optimizer=True):
        rows = [
            ("0x1000", "PTA@verl@actor@weight"),
            ("0x2000", "PTA@verl@actor@gradient"),
            ("0x4000", "PTA@fsdp1@activation"),
            ("0x5000", "PTA@fsdp1@backward"),
        ]
        if include_optimizer:
            rows.append(("0x3000", "PTA@verl@actor@optimizer_state"))
        with self.csv_path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=("Event", "Ptr", "Attr", "Timestamp(ns)"))
            writer.writeheader()
            for timestamp, (ptr, owner) in enumerate(rows, 1):
                writer.writerow(
                    {"Event": "MALLOC", "Ptr": ptr, "Attr": f"owner:{owner},size:512", "Timestamp(ns)": timestamp}
                )

    def test_accepts_exact_runtime_oracle_blocks(self):
        self._write_result()
        self._write_csv()

        report = _MODULE.validate(self.csv_path, self.result_path, "qwen3-0.6b-fsdp1-ws1")

        self.assertTrue(report["ok"], report["failures"])

    def test_rejects_missing_runtime_oracle_block(self):
        self._write_result()
        self._write_csv(include_optimizer=False)

        report = _MODULE.validate(self.csv_path, self.result_path, "qwen3-0.6b-fsdp1-ws1")

        self.assertFalse(report["ok"])
        self.assertTrue(any("optimizer_state: CSV lacks 1 allocator blocks" in item for item in report["failures"]))

    def test_latest_malloc_audit_rejects_reused_address_with_wrong_owner(self):
        self._write_result()
        self._write_csv()
        with self.csv_path.open("a", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=("Event", "Ptr", "Attr", "Timestamp(ns)"))
            writer.writerow(
                {
                    "Event": "MALLOC",
                    "Ptr": "0x1000",
                    "Attr": "owner:PTA@ops,size:512",
                    "Timestamp(ns)": 99,
                }
            )

        historical = _MODULE.validate(self.csv_path, self.result_path, "qwen3-0.6b-fsdp1-ws1")
        latest = _MODULE.validate(self.csv_path, self.result_path, "qwen3-0.6b-fsdp1-ws1", True)

        self.assertTrue(historical["ok"], historical["failures"])
        self.assertFalse(latest["ok"])
        self.assertTrue(any("weight: latest MALLOC has wrong size/owner" in item for item in latest["failures"]))

    def test_latest_malloc_audit_accepts_matching_oracle_blocks(self):
        self._write_result()
        self._write_csv()

        report = _MODULE.validate(self.csv_path, self.result_path, "qwen3-0.6b-fsdp1-ws1", True)

        self.assertTrue(report["ok"], report["failures"])
        self.assertEqual(report["actual"]["latest_malloc.weight"]["matched"], 1)


if __name__ == "__main__":
    unittest.main()
