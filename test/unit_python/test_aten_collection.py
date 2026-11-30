#!/usr/bin/env python3
"""Regression tests for symbolic Tensor metadata in the ATEN collector."""

import ast
import types
import unittest
from pathlib import Path

import numpy as np


_SOURCE = Path(__file__).parents[2] / "python" / "msmemscope" / "aten_collection.py"
_TREE = ast.parse(_SOURCE.read_text(encoding="utf-8"))
_FUNCTION = next(node for node in _TREE.body if isinstance(node, ast.FunctionDef) and node.name == "calculate_tensor_size")
_NAMESPACE = {"np": np, "torch": types.SimpleNamespace(Tensor=object)}
exec(compile(ast.Module(body=[_FUNCTION], type_ignores=[]), str(_SOURCE), "exec"), _NAMESPACE)
calculate_tensor_size = _NAMESPACE["calculate_tensor_size"]


class AtenTensorSizeTest(unittest.TestCase):
    def test_concrete_tensor_size(self):
        class Tensor:
            shape = (12,)
            itemsize = 2

        self.assertEqual(calculate_tensor_size(Tensor()), 24)

    def test_symbolic_tensor_size_is_zero_without_raising(self):
        class SymbolicTensor:
            shape = ("NestedIntNode",)
            itemsize = 2

        self.assertEqual(calculate_tensor_size(SymbolicTensor()), 0)


if __name__ == "__main__":
    unittest.main()
