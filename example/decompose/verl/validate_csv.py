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
"""Validate VERL decomposition against an independent runtime Tensor oracle."""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path


RESULT_PREFIX = "VERL_REAL_MODEL_VALIDATION_RESULT="
PRESETS = {
    "qwen3-0.6b-fsdp1-ws1": {
        "parameters": 596_049_920,
        "model_class": "Qwen3ForCausalLM",
        "minimum_targets": 100,
        "role": "actor",
        "required_owner_prefixes": ("PTA@fsdp1@activation",),
        "forbidden_owner_prefixes": (),
    }
}
MEMORY_TYPES = ("weight", "gradient", "optimizer_state")


def _attr_value(attr: str, name: str):
    matched = re.search(rf"(?:^|,){re.escape(name)}:([^,}}]+)", attr)
    return matched.group(1) if matched else None


def _load_result(path: Path) -> dict:
    for line in reversed(path.read_text(encoding="utf-8", errors="replace").splitlines()):
        if line.startswith(RESULT_PREFIX):
            return json.loads(line[len(RESULT_PREFIX) :])
    raise ValueError(f"missing {RESULT_PREFIX} in {path}")


def _owner_matches(owner: str, prefix: str) -> bool:
    return owner == prefix or owner.startswith(prefix + "@")


def _read_csv(path: Path):
    owner_counts = Counter()
    owner_stats = {}
    allocations = []
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            attr = row.get("Attr", "")
            owner = _attr_value(attr, "owner")
            size_text = _attr_value(attr, "size")
            size = int(size_text) if size_text is not None else 0
            if owner is not None:
                owner_counts[owner] += 1
                stats = owner_stats.setdefault(owner, {"rows": 0, "ptrs": set(), "bytes": 0})
                stats["rows"] += 1
                stats["bytes"] += size
                if row.get("Ptr") not in (None, "", "N/A"):
                    stats["ptrs"].add(int(row["Ptr"], 16))
            if row.get("Event") == "MALLOC" and row.get("Ptr") not in (None, "", "N/A"):
                timestamp = row.get("Timestamp(ns)")
                allocations.append(
                    {
                        "ptr": int(row["Ptr"], 16),
                        "size": size,
                        "owner": owner or "",
                        "timestamp": int(timestamp) if timestamp else None,
                    }
                )
    return owner_counts, owner_stats, allocations


def _oracle_blocks(result: dict, memory_type: str, failures: list) -> set:
    """Return allocator (block address, block size) pairs derived at runtime."""
    blocks = set()
    matches = result.get("snapshot_matches", {}).get(memory_type, [])
    expected_addresses = {int(value, 16) for value in result.get("expected_addresses", {}).get(memory_type, [])}
    snapshot_tensors = set()
    for item in matches:
        tensor_text = item.get("tensor")
        if tensor_text is None:
            failures.append(f"{memory_type}: allocator snapshot entry has no tensor address")
            continue
        tensor = int(tensor_text, 16)
        snapshot_tensors.add(tensor)
        if item.get("missing") or item.get("block") is None or item.get("block_size") is None:
            failures.append(f"{memory_type}: tensor {tensor_text} is absent from allocator snapshot")
            continue
        if item.get("state") != "active_allocated":
            failures.append(
                f"{memory_type}: tensor {tensor_text} snapshot state is {item.get('state')}, expected active_allocated"
            )
        block = int(item["block"], 16)
        block_size = int(item["block_size"])
        if not (block <= tensor < block + block_size):
            failures.append(
                f"{memory_type}: tensor {tensor_text} is outside snapshot block {item['block']}+{block_size}"
            )
            continue
        blocks.add((block, block_size))
    if snapshot_tensors != expected_addresses:
        failures.append(
            f"{memory_type}: snapshot Tensor set differs from runtime inventory: "
            f"missing={sorted(hex(value) for value in expected_addresses - snapshot_tensors)}, "
            f"unexpected={sorted(hex(value) for value in snapshot_tensors - expected_addresses)}"
        )
    return blocks


def validate(csv_path: Path, result_path: Path, preset_name: str, require_latest_malloc: bool = False) -> dict:
    preset = PRESETS[preset_name]
    result = _load_result(result_path)
    owner_counts, owner_stats, allocations = _read_csv(csv_path)
    failures = []
    actual = {}

    if not result.get("ok"):
        failures.append("real-model runtime oracle is not ok")
    if result.get("parameters") != preset["parameters"]:
        failures.append(f"parameters: expected {preset['parameters']}, got {result.get('parameters')}")
    if result.get("model_class") != preset["model_class"]:
        failures.append(f"model class: expected {preset['model_class']}, got {result.get('model_class')}")
    if result.get("auto_targets_after_activation", 0) < preset["minimum_targets"]:
        failures.append(
            f"targets: expected at least {preset['minimum_targets']}, got {result.get('auto_targets_after_activation')}"
        )

    role = preset["role"]
    latest_allocations = {}
    if require_latest_malloc:
        if any(item["timestamp"] is None for item in allocations):
            failures.append("latest-MALLOC audit requires Timestamp(ns) on every MALLOC row")
        else:
            for item in allocations:
                ptr = item["ptr"]
                if ptr not in latest_allocations or item["timestamp"] > latest_allocations[ptr]["timestamp"]:
                    latest_allocations[ptr] = item
    for memory_type in MEMORY_TYPES:
        expected_addresses = set(result.get("expected_addresses", {}).get(memory_type, []))
        if not expected_addresses:
            failures.append(f"{memory_type}: runtime Tensor inventory is empty")
        match = result.get("matches", {}).get(memory_type, {})
        address_pair = (match.get("matched"), match.get("expected"))
        actual[f"tensor_addresses.{memory_type}"] = address_pair
        if address_pair != (len(expected_addresses), len(expected_addresses)) or match.get("missing"):
            failures.append(
                f"{memory_type}: address callback matched {address_pair}, "
                f"runtime inventory contains {len(expected_addresses)} addresses"
            )

        expected_blocks = _oracle_blocks(result, memory_type, failures)
        owner_prefix = f"PTA@verl@{role}@{memory_type}"
        csv_blocks = {
            (item["ptr"], item["size"]) for item in allocations if _owner_matches(item["owner"], owner_prefix)
        }
        missing_blocks = expected_blocks - csv_blocks
        actual[f"oracle_blocks.{memory_type}"] = {
            "expected": len(expected_blocks),
            "matched": len(expected_blocks & csv_blocks),
            "expected_bytes": sum(size for _, size in expected_blocks),
            "missing": [f"{hex(ptr)}+{size}" for ptr, size in sorted(missing_blocks)],
        }
        if missing_blocks:
            failures.append(
                f"{memory_type}: CSV lacks {len(missing_blocks)} allocator blocks from the runtime oracle: "
                + ", ".join(f"{hex(ptr)}+{size}" for ptr, size in sorted(missing_blocks))
            )
        if require_latest_malloc and latest_allocations:
            wrong_latest = []
            for ptr, size in sorted(expected_blocks):
                latest = latest_allocations.get(ptr)
                if latest is None or latest["size"] != size or not _owner_matches(latest["owner"], owner_prefix):
                    wrong_latest.append(hex(ptr))
            actual[f"latest_malloc.{memory_type}"] = {
                "expected": len(expected_blocks),
                "matched": len(expected_blocks) - len(wrong_latest),
                "wrong": wrong_latest,
            }
            if wrong_latest:
                failures.append(
                    f"{memory_type}: latest MALLOC has wrong size/owner for {len(wrong_latest)} oracle blocks: "
                    + ", ".join(wrong_latest)
                )

    for prefix in preset["required_owner_prefixes"]:
        count = sum(value for owner, value in owner_counts.items() if _owner_matches(owner, prefix))
        actual[f"required_prefix.{prefix}"] = count
        if count == 0:
            failures.append(f"required owner prefix {prefix} has no rows")

    for prefix in preset["forbidden_owner_prefixes"]:
        count = sum(value for owner, value in owner_counts.items() if _owner_matches(owner, prefix))
        actual[f"forbidden_prefix.{prefix}"] = count
        if count:
            failures.append(f"forbidden owner prefix {prefix}: got {count} rows")

    actual["observed_owner_stats"] = {
        owner: {"rows": stats["rows"], "unique_ptrs": len(stats["ptrs"]), "bytes": stats["bytes"]}
        for owner, stats in sorted(owner_stats.items())
        if owner.startswith("PTA@verl@") or owner.startswith("PTA@fsdp")
    }
    return {
        "ok": not failures,
        "preset": preset_name,
        "version": result.get("version"),
        "csv": str(csv_path),
        "result_log": str(result_path),
        "require_latest_malloc": require_latest_malloc,
        "actual": actual,
        "failures": failures,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", required=True, type=Path)
    parser.add_argument("--result-log", required=True, type=Path)
    parser.add_argument("--preset", choices=sorted(PRESETS), default="qwen3-0.6b-fsdp1-ws1")
    parser.add_argument(
        "--require-latest-malloc",
        action="store_true",
        help="also require each oracle block to match the latest MALLOC at that address in the CSV",
    )
    args = parser.parse_args()
    report = validate(args.csv, args.result_log, args.preset, args.require_latest_malloc)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    raise SystemExit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
