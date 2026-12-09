"""Evaluate an Agent-supplied numeric model without embedding circuit formulas.

This executes arithmetic, not engineering validation. Units and reference frames
must be normalized and reviewed before invocation. Only the standard library is
used; expressions cannot access Python objects, files, imports or attributes.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import math
import operator
import re
import sys
from pathlib import Path


class CalculationError(ValueError):
    """Invalid model, unsupported expression, or numeric evaluation failure."""


FUNCTIONS = {name: getattr(math, name) for name in
             ("sqrt", "log", "log10", "exp", "sin", "cos", "tan", "atan")}
FUNCTIONS.update({"abs": abs, "min": min, "max": max})
CONSTANTS = {"pi": math.pi, "e": math.e}
BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
          ast.Div: operator.truediv, ast.Pow: operator.pow}
SOURCE_KINDS = {"requirement", "datasheet", "assumption", "rule", "user", "calculation"}


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalculationError("Expected a finite number (not a boolean)")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise CalculationError("Number is outside the supported float range") from exc
    if not math.isfinite(number):
        raise CalculationError("Non-finite numeric value")
    return number


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CalculationError(f"{label} must be a non-empty string")
    return value


def _expression(expression: str, names: set[str]) -> ast.Expression:
    if len(expression) > 2048:
        raise CalculationError("Expression exceeds 2048 characters")
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise CalculationError("Invalid expression syntax") from exc
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise CalculationError("Expression exceeds 128 AST nodes")
    used: set[str] = set()

    def visit(node: ast.AST, depth: int = 0) -> None:
        if depth > 32:
            raise CalculationError("Expression nesting exceeds 32 levels")
        if isinstance(node, ast.Expression):
            visit(node.body, depth + 1)
        elif isinstance(node, ast.Constant):
            _number(node.value)
        elif isinstance(node, ast.Name) and node.id in names | CONSTANTS.keys():
            if node.id in names:
                used.add(node.id)
        elif isinstance(node, ast.BinOp) and type(node.op) in BINARY:
            visit(node.left, depth + 1)
            visit(node.right, depth + 1)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            visit(node.operand, depth + 1)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id in FUNCTIONS and not node.keywords and 1 <= len(node.args) <= 16):
            for arg in node.args:
                visit(arg, depth + 1)
        else:
            raise CalculationError(f"Unsupported expression element: {ast.dump(node)}")

    visit(tree)
    if names - used:
        raise CalculationError(f"Unused inputs: {', '.join(sorted(names - used))}")
    return tree


def _evaluate(node: ast.AST, values: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        result = _evaluate(node.body, values)
    elif isinstance(node, ast.Constant):
        result = _number(node.value)
    elif isinstance(node, ast.Name):
        result = values[node.id] if node.id in values else CONSTANTS[node.id]
    elif isinstance(node, ast.BinOp):
        result = BINARY[type(node.op)](_evaluate(node.left, values), _evaluate(node.right, values))
    elif isinstance(node, ast.UnaryOp):
        value = _evaluate(node.operand, values)
        result = -value if isinstance(node.op, ast.USub) else value
    else:  # validated Call; no eval(), attribute access, or Python execution
        result = FUNCTIONS[node.func.id](*[_evaluate(arg, values) for arg in node.args])
    return _number(result)


def evaluate_spec(spec: dict) -> dict:
    """Return a calculation@1-compatible PROPOSED record; missing values BLOCK.

    Invalid syntax, metadata or numeric domains raise CalculationError. Neither
    complete metadata nor successful arithmetic confers VERIFIED status.
    """
    if not isinstance(spec, dict):
        raise CalculationError("Spec must be an object")
    spec = copy.deepcopy(spec)
    calc_id = _text(spec.get("calc_id"), "calc_id")
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,47}", calc_id):
        raise CalculationError("calc_id must match [a-z][a-z0-9-]{1,47}")
    expression = _text(spec.get("expression"), "expression")
    result_unit = _text(spec.get("result_unit"), "result_unit")
    model = spec.get("model")
    if not isinstance(model, dict):
        raise CalculationError("model must describe quantity, reference_frame, derivation and applicability")
    for key in ("quantity", "reference_frame", "derivation", "applicability"):
        _text(model.get(key), f"model.{key}")
    conditions = spec.get("conditions")
    assumptions = spec.get("assumptions", [])
    for label, items in (("conditions", conditions), ("assumptions", assumptions)):
        if not isinstance(items, list) or (label == "conditions" and not items):
            raise CalculationError(f"{label} must be a list; conditions cannot be empty")
        for item in items:
            _text(item, label)
    inputs = spec.get("inputs")
    if not isinstance(inputs, list) or len(inputs) > 64:
        raise CalculationError("inputs must be a list with at most 64 entries")
    values: dict[str, float] = {}
    names: set[str] = set()
    missing: list[str] = []
    for item in inputs:
        if not isinstance(item, dict):
            raise CalculationError("Each input must be an object")
        name = _text(item.get("name"), "input.name")
        if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name)
                or name in names or name in FUNCTIONS or name in CONSTANTS):
            raise CalculationError(f"Duplicate, reserved or invalid input name: {name}")
        names.add(name)
        _text(item.get("unit"), f"{name}.unit")
        source = item.get("source")
        if not isinstance(source, dict) or source.get("kind") not in SOURCE_KINDS:
            raise CalculationError(f"{name}.source requires a supported kind and ref")
        _text(source.get("ref"), f"{name}.source.ref")
        if "value" not in item:
            raise CalculationError(f"{name}.value must be explicit; use null for missing data")
        if item["value"] is None:
            missing.append(name)
        else:
            values[name] = _number(item["value"])
    tree = _expression(expression, names)
    try:
        digest = hashlib.sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        result = None if missing else {"value": _evaluate(tree, values), "unit": result_unit}
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise CalculationError(f"Evaluation failed: {exc}") from exc
    return {
        "schema_version": "hardbuddy/calculation@1", "calc_id": calc_id,
        "status": "BLOCKED" if missing else "OK", "formula": expression,
        "inputs": [item for item in inputs if item["value"] is not None],
        "result": result, "missing": missing, "conditions": conditions,
        "assumptions": assumptions,
        "warnings": ["Arithmetic only: units, model, sources and engineering applicability are not verified"],
        "verification": "PROPOSED", "model": model,
        "execution": {"engine": "netlist_parser.dynamiccalc@1", "spec_sha256": digest,
                      "evaluated": not missing, "numeric_type": "float64"},
        "spec": spec,
    }


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CalculationError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path, help="New record path; existing files are never overwritten")
    args = parser.parse_args(argv)
    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        record = evaluate_spec(spec)
        serialized = json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(serialized)
    except (OSError, ValueError, RecursionError) as exc:
        print(json.dumps({"status": "ERROR", "error_code": "DYNAMIC_CALC_INVALID", "error": str(exc)}), file=sys.stderr)
        return 2
    print(serialized, end="")
    return 3 if record["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
