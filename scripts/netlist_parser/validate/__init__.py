"""JSON Schema 校验（基于 jsonschema，对外契约不变）。

对外只有四个名字：``SchemaError`` / ``SchemaValidationError`` / ``validate`` /
``validate_or_raise``，实现细节全部收敛在 ``schema`` 模块里，
避免调用方依赖内部的私有函数。
"""

from __future__ import annotations

from .schema import SchemaError, SchemaValidationError, validate, validate_or_raise

__all__ = ["SchemaError", "SchemaValidationError", "validate", "validate_or_raise"]
