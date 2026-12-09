"""JSON Schema 校验（基于 ``jsonschema``，对外契约保持不变）。

为什么用 ``jsonschema`` 而不是自己写：本模块此前是一份 876 行的自研子集校验器，
起因是 quota #6 旧表述"零第三方依赖"被误读成禁令。2026-11-10 用户明确要求
"能用标准库的尽量用标准库，没必要重复造轮子，发布用打包方式"，quota #6 已重写为
"优先标准库 + 覆盖不了就用成熟库 + wheel 随包发布"。``jsonschema`` 是 JSON Schema
的事实标准实现，覆盖 Draft 4/6/7/2019-09/2020-12，比自研子集更完整、更少漏判。

**对外契约（不因换实现而改变）**
--------------------------------

调用方只依赖四个名字：``SchemaError`` / ``SchemaValidationError`` / ``validate`` /
``validate_or_raise``。其中 ``SchemaError`` 的三元组 ``(path, code, message)`` 是稳定契约：

* ``path`` 指向**实例**中的位置（根为空串），对象键用 ``.`` 连接、数组下标用 ``[i]``，
  键名含 ``.``/空格/引号等非常规字符时改用 ``['a.b']`` 形式；
* ``code`` 是稳定错误码（``type.mismatch`` / ``required.missing`` / ``number.minimum`` …），
  CLI 与报告按它做断言与分类，**不随 jsonschema 的 validator 名变化**；
* ``message`` 是给人看的中文描述。

``jsonschema`` 的 ``ValidationError`` 只有 ``validator``/``validator_value``/``path``，
没有稳定错误码，因此这里做一层映射：``(validator, 父级关键字) -> 错误码``。
映射表是**显式**的，未识别的 validator 落到 ``schema.invalid`` 而不是静默丢弃。

**行为约定（与自研版一致）**
----------------------------

* **全量收集**：一次返回所有错误，不在第一个错误处中断（用 ``best_match`` 的反面：
  遍历 ``iter_errors``）。
* **顺序确定**：先按 ``_CODE_ORDER`` 的固定顺序，同一错误码内按实例路径排序，
  保证同一输入多次校验输出一致。
* **``$ref``**：只解析文件内 ``#/definitions/...`` 与 ``#/$defs/...``（含多级指针）。
  外部文件/URL/裸 ``#`` 属于 schema 缺陷，直接抛 ``schema.unsupported_ref``，
  不继续收集实例错误——那种 schema 无论如何都得不到可信结论。
* **未知关键字**：只有 ``strict=True`` 才报 ``schema.unknown_keyword``；
  默认关闭以便前向兼容新草案关键字。
* **不修改输入**：实例与 schema 全程只读。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

import jsonschema
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError as _JsonSchemaSchemaError

__all__ = ["SchemaError", "SchemaValidationError", "validate", "validate_or_raise"]


@dataclass(frozen=True)
class SchemaError:
    """一条校验错误。

    ``path`` 指向**实例**中的位置（根为空串），而不是 schema 的位置；
    schema 自身的问题（``schema.invalid`` 等）在 ``message`` 里附带
    ``#/...`` 形式的 schema 指针，两者不混用同一个字段。
    """

    path: str
    code: str
    message: str


class SchemaValidationError(Exception):
    """校验失败异常，携带完整 ``errors`` 列表。"""

    def __init__(self, errors: Iterable[SchemaError]) -> None:
        self.errors: list[SchemaError] = list(errors)
        head = "；".join(
            f"{error.path or '<root>'}: {error.message}" for error in self.errors[:3]
        )
        more = "" if len(self.errors) <= 3 else f"（共 {len(self.errors)} 处）"
        super().__init__(f"schema 校验失败：{head}{more}")


# --------------------------------------------------------------------------- #
# jsonschema validator 名 -> 稳定错误码
# --------------------------------------------------------------------------- #

#: 直接按 validator 名映射的错误码。
_VALIDATOR_CODES: dict[str, str] = {
    "type": "type.mismatch",
    "required": "required.missing",
    "enum": "enum.mismatch",
    "const": "const.mismatch",
    "minimum": "number.minimum",
    "maximum": "number.maximum",
    "exclusiveMinimum": "number.exclusive_minimum",
    "exclusiveMaximum": "number.exclusive_maximum",
    "multipleOf": "number.multiple_of",
    "minLength": "string.min_length",
    "maxLength": "string.max_length",
    "pattern": "string.pattern",
    "minItems": "array.min_items",
    "maxItems": "array.max_items",
    "uniqueItems": "array.unique_items",
    "minProperties": "object.min_properties",
    "maxProperties": "object.max_properties",
    "not": "not.matched",
    # Draft 2020-12 用 additionalProperties / propertyNames 表达"多余键"
    "additionalProperties": "object.additional_property",
    "propertyNames": "object.additional_property",

}

#: 需要看**父级关键字**才能定错误码的 validator（同一 validator 在不同父级下含义不同）。
_PARENT_CODES: dict[tuple[str, str], str] = {
    ("FalseSchema", "anyOf"): "schema.false",
    ("FalseSchema", "oneOf"): "schema.false",
    ("FalseSchema", "allOf"): "schema.false",
    ("FalseSchema", "not"): "not.matched",
}

#: 组合关键字自身失败时的错误码（子分支错误被合并成一条）。
_COMBINATOR_CODES: dict[tuple[str, str], str] = {
    ("anyOf", "none"): "anyOf.none_matched",
    ("oneOf", "none"): "oneOf.none_matched",
    ("oneOf", "multiple"): "oneOf.multiple_matched",
}

#: 错误输出顺序：同一实例节点内先按这个顺序，保证多次校验输出稳定。
_CODE_ORDER: tuple[str, ...] = (
    # schema 自身问题最先
    "schema.unsupported_ref",
    "schema.invalid",
    "schema.unknown_keyword",
    "schema.false",
    "schema.ref_cycle",
    # 结构性检查：required 先于 type（先报"缺字段"再报"类型错"）
    "required.missing",
    "type.mismatch",
    "const.mismatch",
    "enum.mismatch",
    "number.minimum",
    "number.maximum",
    "number.exclusive_minimum",
    "number.exclusive_maximum",
    "number.multiple_of",
    "string.min_length",
    "string.max_length",
    "string.pattern",
    "array.min_items",
    "array.max_items",
    "array.unique_items",
    "object.min_properties",
    "object.max_properties",
    "object.additional_property",
    # 组合关键字固定顺序：allOf → anyOf → oneOf → not
    "anyOf.none_matched",
    "oneOf.none_matched",
    "oneOf.multiple_matched",
    "not.matched",
)

#: strict 模式下认作"已知"的关键字全集：注解类关键字按规范本就无语义。
_IGNORED_KEYWORDS = frozenset(
    {
        "title",
        "description",
        "$comment",
        "default",
        "examples",
        "format",  # 明确不做 format 校验（避免引入格式库）
        "definitions",
        "$defs",
        "$schema",
        "$id",
        "$anchor",
        "$vocabulary",
        "deprecated",
        "readOnly",
        "writeOnly",
        "contentMediaType",
        "contentEncoding",
    }
)

#: 本模块实际会校验的关键字（strict 模式据此判"未知"）。
_KNOWN_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "propertyNames",
        "minProperties",
        "maxProperties",
        "items",
        "prefixItems",
        "minItems",
        "maxItems",
        "uniqueItems",
        "contains",
        "minContains",
        "maxContains",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "allOf",
        "anyOf",
        "oneOf",
        "not",
        "if",
        "then",
        "else",
        "dependentRequired",
        "dependentSchemas",
        "patternProperties",
        "$ref",
        "false",
        "true",
    }
) | _IGNORED_KEYWORDS

#: 只允许文件内引用：``#``、``#/definitions/...``、``#/$defs/...``。
_ALLOWED_REF = re.compile(r"^#/(?:definitions|\$defs)/[^/]+(?:/[^/]+)*$")

#: 裸 "#" 指向根自身，本模块**不支持**：根上写 "$ref": "#" 必然自环，
#: 出现在子节点时又会让"根 schema 就是被校验节点"的假设失效。


class _UnsupportedRef(Exception):
    """schema 用了本模块不支持的 ``$ref`` 形式。"""

    def __init__(self, ref: str, pointer: str) -> None:
        super().__init__(ref)
        self.ref = ref
        self.pointer = pointer


class _DanglingRef(Exception):
    """``$ref`` 指向的定义不存在。"""

    def __init__(self, ref: str, pointer: str) -> None:
        super().__init__(ref)
        self.ref = ref
        self.pointer = pointer


class _RefCycle(Exception):
    """``$ref`` 引用链回到自身。"""

    def __init__(self, ref: str, pointer: str) -> None:
        super().__init__(ref)
        self.ref = ref
        self.pointer = pointer


# --------------------------------------------------------------------------- #
# 路径与排序
# --------------------------------------------------------------------------- #


def _child_path(parent: str, key: str) -> str:
    """对象键的实例路径：常规键用 ``.`` 连接，非常规键用 ``['...']``。"""

    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or re.fullmatch(r"[0-9]+", key):
        return f"{parent}.{key}" if parent else key
    return f"{parent}[{key!r}]"


def _index_path(parent: str, index: int) -> str:
    return f"{parent}[{index}]"


def _instance_path(parts: Iterable[Any]) -> str:
    """把 jsonschema 的 ``deque`` 路径片段拼成稳定实例路径。"""

    path = ""
    for part in parts:
        if isinstance(part, int):
            path = _index_path(path, part)
        else:
            path = _child_path(path, str(part))
    return path


def _pointer_text(pointer: Iterable[Any]) -> str:
    """把 schema 指针片段渲染成 ``#/a/b`` 形式（用于 schema 自身错误的提示）。"""

    rendered = "".join(
        "/" + str(token).replace("~", "~0").replace("/", "~1") for token in pointer
    )
    return f"#{rendered}"


def _code_for(error: jsonschema.ValidationError) -> str:
    """把 jsonschema 的 validator 名映射成稳定错误码。"""

    validator = error.validator

    # 组合关键字：jsonschema 把子分支错误挂在 context 里，父错误本身是 anyOf/oneOf/allOf。
    if validator in ("anyOf", "oneOf"):
        # oneOf 在"多个分支同时匹配"时 message 含 "is valid under each of"
        if validator == "oneOf" and "valid under each" in (error.message or ""):
            return _COMBINATOR_CODES[("oneOf", "multiple")]
        return _COMBINATOR_CODES[(validator, "none")]

    if validator == "FalseSchema":
        # false schema 出现在 anyOf/oneOf/allOf/not 下时含义不同
        schema_path = list(error.absolute_schema_path)
        for keyword in ("anyOf", "oneOf", "allOf", "not"):
            if keyword in schema_path:
                return _PARENT_CODES.get(("FalseSchema", keyword), "schema.false")
        return "schema.false"
    if isinstance(validator, str):
        return _VALIDATOR_CODES.get(validator, "schema.invalid")
    return "schema.invalid"


def _json_type_name(value: Any) -> str:
    """JSON 类型名（注意 bool 不是 integer，float 整数也仍是 number）。"""

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _message_for(error: jsonschema.ValidationError) -> str:
    """中文描述；保留 jsonschema 的英文细节便于排查。"""

    validator = error.validator
    if validator == "type":
        expected = error.validator_value
        rendered = "/".join(expected) if isinstance(expected, list) else str(expected)
        return f"类型应为 {rendered}，实际是 {_json_type_name(error.instance)}"
    if validator == "required":
        return f"缺少必需字段 {error.validator_value!r}"
    if validator == "additionalProperties":
        return f"不允许的额外字段（{error.message}）"
    if validator in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        return f"数值 {error.instance!r} 不满足 {validator} {error.validator_value!r}"
    if validator == "multipleOf":
        return f"数值 {error.instance!r} 不是 {error.validator_value!r} 的整数倍"
    if validator in ("minLength", "maxLength"):
        return f"字符串长度不满足 {validator} {error.validator_value!r}"
    if validator == "pattern":
        return f"字符串不匹配模式 {error.validator_value!r}"
    if validator in ("minItems", "maxItems"):
        return f"数组长度不满足 {validator} {error.validator_value!r}"
    if validator == "uniqueItems":
        return "数组元素必须唯一"
    if validator == "enum":
        return f"{error.instance!r} 不在允许取值 {error.validator_value!r} 中"
    if validator == "const":
        return f"{error.instance!r} 不等于常量 {error.validator_value!r}"
    if validator == "not":
        return "命中了 not 禁止的模式"
    if validator == "FalseSchema":
        return "schema 为 false，任何实例都不通过"
    return error.message


def _sort_key(error: SchemaError) -> tuple[int, str, str]:
    try:
        order = _CODE_ORDER.index(error.code)
    except ValueError:
        order = len(_CODE_ORDER)
    return (order, error.path, error.message)


def _instance_rank(instance: Any) -> dict[str, int]:
    """实例键的插入顺序，用于同一错误码内的稳定排序（按对象/数组出现顺序）。"""

    rank: dict[str, int] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key in node:
                child = _child_path(path, str(key))
                rank.setdefault(child, len(rank))
                walk(node[key], child)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                child = _index_path(path, index)
                rank.setdefault(child, len(rank))
                walk(value, child)

    walk(instance, "")
    return rank


def _sort_by_instance(errors: list[SchemaError], rank: dict[str, int]) -> list[SchemaError]:
    """同一错误码内按实例出现顺序排序（无位置的排在后面，保持 schema 顺序）。"""

    ordered = sorted(
        enumerate(errors),
        key=lambda pair: (
            _CODE_ORDER.index(pair[1].code) if pair[1].code in _CODE_ORDER else len(_CODE_ORDER),
            rank.get(pair[1].path, len(rank) + pair[0]),
        ),
    )
    return [error for _, error in ordered]


def _reorder_required(errors: list[SchemaError], schema: Any, instance: Any) -> list[SchemaError]:
    """``required`` 的缺失项按 schema 里的声明顺序报，而不是按实例键顺序。

    自研版约定：``{"required": ["b", "a"]}`` 对 ``{}`` 报 ``["b", "a"]``。
    jsonschema 用集合比较，顺序不可靠，这里按 schema 顺序重排。
    """

    if not isinstance(schema, dict) or not isinstance(instance, dict):
        return errors
    required = schema.get("required")
    if not isinstance(required, list):
        return errors
    missing_rank = {key: index for index, key in enumerate(required)}
    # 只调整 required 组**内部**的顺序，不改变它与其他错误码的相对位置。
    positions = [i for i, e in enumerate(errors) if e.code == "required.missing"]
    if not positions:
        return errors
    ordered = sorted(
        (errors[i] for i in positions),
        key=lambda e: missing_rank.get(e.path.split(".")[-1], len(required)),
    )
    result = list(errors)
    for slot, error in zip(positions, ordered):
        result[slot] = error
    return result


# --------------------------------------------------------------------------- #
# schema 自身检查
# --------------------------------------------------------------------------- #


def _resolve_local(root: Any, ref: str) -> Any:
    """解析文件内 ``#/definitions/...`` 形式的引用；解析不到返回哨兵。"""

    if ref == "#":
        return root
    fragment = ref[1:]  # 去掉开头的 #
    node = root
    for token in fragment.split("/")[1:]:
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise KeyError(token)
    return node


def _check_refs(node: Any, root: Any, pointer: tuple[Any, ...] = (), seen: frozenset[str] = frozenset()) -> None:
    """递归检查 ``$ref``：只允许文件内引用，且必须能解析、不能自环。"""

    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if not _ALLOWED_REF.match(ref):
                raise _UnsupportedRef(ref, _pointer_text(pointer))
            # 悬空引用：解析不到目标是 schema 缺陷
            try:
                target = _resolve_local(root, ref)
            except KeyError:
                raise _DanglingRef(ref, _pointer_text(pointer)) from None
            # 自环：引用链回到自己
            if ref in seen:
                raise _RefCycle(ref, _pointer_text(pointer))
            _check_refs(target, root, pointer, seen | {ref})
        for key, value in node.items():
            if key != "$ref":
                _check_refs(value, root, pointer + (key,), seen)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _check_refs(value, root, pointer + (index,), seen)


def _check_unknown_keywords(
    node: Any,
    pointer: tuple[Any, ...] = (),
    instance_path: str = "",
) -> list[SchemaError]:
    """strict 模式：找出未知关键字（多半是笔误）。

    ``instance_path`` 是该 schema 节点对应的**实例**位置：``properties/a`` 下的未知关键字
    报在实例路径 ``a`` 上，便于用户直接定位到出错字段。
    """

    errors: list[SchemaError] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if not isinstance(key, str):
                continue
            # properties/patternProperties/dependentSchemas 的**键名**是用户字段名，不查
            if key in ("properties", "patternProperties", "dependentSchemas"):
                if isinstance(value, dict):
                    for sub_key, sub_value in value.items():
                        errors.extend(
                            _check_unknown_keywords(
                                sub_value,
                                pointer + (key, sub_key),
                                _child_path(instance_path, str(sub_key)),
                            )
                        )
                continue
            if key not in _KNOWN_KEYWORDS:
                errors.append(
                    SchemaError(
                        instance_path,
                        "schema.unknown_keyword",
                        f"未知关键字 {key!r}（位于 {_pointer_text(pointer)}）",
                    )
                )
                continue
            # items/prefixItems/allOf 等的值是子 schema，实例路径沿用当前
            if key in ("items", "additionalProperties", "not", "if", "then", "else"):
                errors.extend(
                    _check_unknown_keywords(value, pointer + (key,), instance_path)
                )
            elif key in ("allOf", "anyOf", "oneOf", "prefixItems") and isinstance(value, list):
                for index, sub_value in enumerate(value):
                    errors.extend(
                        _check_unknown_keywords(
                            sub_value, pointer + (key, index), instance_path
                        )
                    )
    elif isinstance(node, list):
        for index, value in enumerate(node):
            errors.extend(_check_unknown_keywords(value, pointer + (index,), instance_path))
    return errors


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


#: 自研版声明了但**不校验**的关键字（子集允许忽略，保持向后兼容）。
#: propertyNames 会校验键名模式；本模块历史上不校验，剥掉以免行为变化。
_UNENFORCED_KEYWORDS = frozenset({"propertyNames"})


def _strip_unenforced(node: Any) -> Any:
    """递归剥掉未强制的关键字，并把 Draft 4/7 语法转成 2020-12。

    两处转换：

    * ``propertyNames`` 历史上不校验，剥掉；
    * ``items`` 为**数组**时是 Draft 4/7 的元组形式，2020-12 改叫 ``prefixItems``。
      超出元组长度的元素不约束（子集不含 ``additionalItems``），因此转换后
      不补 ``items: false``。
    """

    if isinstance(node, dict):
        result: dict[str, Any] = {}
        for key, value in node.items():
            if key in _UNENFORCED_KEYWORDS:
                continue
            if key == "items" and isinstance(value, list) and value:
                result["prefixItems"] = [_strip_unenforced(item) for item in value]
                continue
            if key == "additionalItems":
                continue
            result[key] = _strip_unenforced(value)
        # $id 若是非 URI 形式（如 "netlist_parser/power-tree@1"），会让 jsonschema 把
        # "#/$defs/x" 解析成相对该 base 的 URL 并报 "unknown url type"。
        # 本模块只做文件内引用，$id 无语义，直接剥掉。
        result.pop("$id", None)
        return result
    if isinstance(node, list):
        return [_strip_unenforced(value) for value in node]
    return node


def _multiple_of_ok(value: Any, divisor: Any) -> bool:
    """``multipleOf`` 用 Decimal 判定，避免二进制浮点噪声。

    ``0.3 / 0.1`` 在二进制浮点里是 ``2.9999999999999996``，直接取模会误判不通过；
    工程上 ``0.3`` 显然是 ``0.1`` 的整数倍，因此走十进制精确比较。
    """

    try:
        left = Decimal(str(value))
        right = Decimal(str(divisor))
    except (InvalidOperation, ValueError):
        return True
    if right == 0:
        return True
    return (left % right) == 0


def _expand_errors(raw: jsonschema.ValidationError, base_path: str) -> list[SchemaError]:
    """把 jsonschema 的一条错误展开成本模块的稳定错误列表。

    两处必须展开（jsonschema 会合并、自研版是逐项报的）：

    * ``required``：jsonschema 报一条"缺少 a, b"，本模块每个缺失键各报一条，
      且 ``path`` 指向**缺失的那个键**（``refdes`` 而不是父对象），便于定位到字段；
    * ``additionalProperties``：jsonschema 报一条"多余 a, b"，本模块每个多余键各报一条，
      ``path`` 指向该键。
    """

    code = _code_for(raw)
    path = _instance_path(raw.absolute_path)

    if raw.validator == "multipleOf" and _multiple_of_ok(raw.instance, raw.validator_value):
        return []  # 十进制意义下成立，忽略浮点噪声

    if raw.validator == "required" and isinstance(raw.validator_value, list):
        instance = raw.instance if isinstance(raw.instance, dict) else {}
        return [
            SchemaError(_child_path(path, key), "required.missing", f"缺少必需字段 {key!r}")
            for key in raw.validator_value
            if key not in instance
        ]

    if raw.validator == "additionalProperties" and raw.validator_value is False:
        # jsonschema 的 message 形如 "Additional properties are not allowed ('b', 'c' were unexpected)"
        extra = [key for key in (raw.instance or {}) if key not in (raw.schema or {}).get("properties", {})]
        pattern_props = (raw.schema or {}).get("patternProperties", {})
        if pattern_props:
            extra = [key for key in extra if not any(re.search(p, key) for p in pattern_props)]
        if extra:
            return [
                SchemaError(_child_path(path, key), "object.additional_property", f"不允许的额外字段 {key!r}")
                for key in extra
            ]

    if raw.validator == "items" and raw.validator_value is False:
        # items: False 时 jsonschema 报 validator="items"、value=False，
        # 自研版约定每个多余元素各报一条 schema.false（含第 0 个）。
        items = raw.instance if isinstance(raw.instance, list) else []
        return [
            SchemaError(_index_path(path, index), "schema.false", "schema 为 false，不允许该元素")
            for index in range(len(items))
        ]

    if raw.validator == "uniqueItems" and raw.validator_value is True:
        # 自研版约定：报**重复出现**的那个元素的下标（不是整组）
        items = raw.instance if isinstance(raw.instance, list) else []
        seen: list[Any] = []
        for index, item in enumerate(items):
            if item in seen:
                return [
                    SchemaError(
                        _index_path(path, index),
                        "array.unique_items",
                        f"数组元素 {item!r} 重复",
                    )
                ]
            seen.append(item)

    if raw.validator == "oneOf" and "valid under each" in (raw.message or ""):
        matched = list(range(len(raw.validator_value or [])))
        return [
            SchemaError(
                path,
                "oneOf.multiple_matched",
                f"同时匹配多个分支 {matched}，oneOf 要求恰好一个",
            )
        ]

    return [SchemaError(path, code, _message_for(raw))]


def validate(
    instance: Any,
    schema: Any,
    *,
    root_schema: Any = None,
    strict: bool = False,
) -> list[SchemaError]:
    """校验 ``instance``，返回**全部**错误（空列表即通过）。

    ``root_schema`` 为 ``$ref`` 的解析根；默认就是 ``schema`` 本身，
    片段校验（只校验实例的一小块）时可以把完整 schema 传进来。
    """

    root = schema if root_schema is None else root_schema

    # 1) $ref 形式检查：不支持的引用是 schema 缺陷，直接抛，不继续收集实例错误。
    try:
        _check_refs(root, root)
    except _DanglingRef as exc:
        return [
            SchemaError("", "schema.invalid", f"$ref {exc.ref!r} 指向的定义不存在（位于 {exc.pointer}）")
        ]
    except _RefCycle as exc:
        return [
            SchemaError("", "schema.ref_cycle", f"$ref {exc.ref!r} 形成自环（位于 {exc.pointer}）")
        ]
    except _UnsupportedRef as exc:
        raise SchemaValidationError(
            [
                SchemaError(
                    "",
                    "schema.unsupported_ref",
                    f"不支持的 $ref {exc.ref!r}：只支持 #/definitions/... 与 #/$defs/...（位于 {exc.pointer}）",
                )
            ]
        ) from None

    errors: list[SchemaError] = []

    # 2) 自研版约定：enum 为空数组是 schema 缺陷（永远不匹配，几乎一定是笔误）。
    if isinstance(root, dict) and root.get("enum") == []:
        errors.append(SchemaError("", "schema.invalid", "enum 不能为空数组"))
        return sorted(errors, key=_sort_key)

    # 3) strict 模式：未知关键字
    if strict:
        errors.extend(_check_unknown_keywords(root))

    # 3) 布尔 schema：true 接受一切，false 拒绝一切（不交给 jsonschema 的 check_schema）。
    if root is True:
        return sorted(errors, key=_sort_key)
    if root is False:
        errors.append(SchemaError("", "schema.false", "schema 为 false，任何实例都不通过"))
        return sorted(errors, key=_sort_key)

    # 4) schema 自身合法性（jsonschema 会检查 type 拼写、required 必须是数组等）
    normalized = _strip_unenforced(root)

    # 正则必须能编译（jsonschema 的 check_schema 不查 pattern 合法性）
    def _check_patterns(node: Any, pointer: tuple[Any, ...] = ()) -> SchemaError | None:
        if isinstance(node, dict):
            pattern = node.get("pattern")
            if isinstance(pattern, str):
                try:
                    re.compile(pattern)
                except re.error as exc:
                    return SchemaError(
                        "",
                        "schema.invalid",
                        f"pattern 不是合法正则：{exc}（位于 {_pointer_text(pointer)}）",
                    )
            for key, value in node.items():
                found = _check_patterns(value, pointer + (key,))
                if found:
                    return found
        elif isinstance(node, list):
            for index, value in enumerate(node):
                found = _check_patterns(value, pointer + (index,))
                if found:
                    return found
        return None

    pattern_error = _check_patterns(normalized)
    if pattern_error:
        errors.append(pattern_error)
        return sorted(errors, key=_sort_key)

    try:
        Draft202012Validator.check_schema(normalized)
    except _JsonSchemaSchemaError as exc:
        pointer = tuple(exc.path)
        # schema 指针 -> 实例路径：properties/<key> 段之后就是实例键
        instance_path = ""
        parts = list(pointer)
        for index, token in enumerate(parts):
            if token in ("properties", "patternProperties") and index + 1 < len(parts):
                instance_path = _child_path(instance_path, str(parts[index + 1]))
        errors.append(
            SchemaError(
                instance_path,
                "schema.invalid",
                f"schema 自身不合法：{exc.message}（位于 {_pointer_text(pointer)}）",
            )
        )
        return sorted(errors, key=_sort_key)

    # 5) 实例校验：全量收集，不中断。
    # 片段校验（root_schema 与 schema 不同）时，$ref 要相对 root_schema 解析：
    # 把片段与 root 合并成一份"根 = root，待校验节点 = 片段"的 schema。
    if root_schema is not None and root_schema is not schema:
        merged = dict(_strip_unenforced(root_schema))
        merged.update(_strip_unenforced(schema))
        validator = Draft202012Validator(merged)
    else:
        validator = Draft202012Validator(normalized)

    for raw in validator.iter_errors(instance):
        errors.extend(_expand_errors(raw, ""))

    # 组合关键字（allOf 等）可能让同一缺失字段被报多次，按 (path, code) 去重
    deduped: list[SchemaError] = []
    seen: set[tuple[str, str]] = set()
    for error in sorted(errors, key=_sort_key):
        signature = (error.path, error.code)
        if signature in seen:
            continue
        seen.add(signature)
        deduped.append(error)
    # 去重之后再按 schema 声明顺序重排 required（sort 会打乱同码内的顺序）
    return _reorder_required(_sort_by_instance(deduped, _instance_rank(instance)), schema, instance)


def validate_or_raise(
    instance: Any,
    schema: Any,
    *,
    root_schema: Any = None,
    strict: bool = False,
) -> None:
    """校验通过则返回 ``None``，否则抛 :class:`SchemaValidationError`。"""

    errors = validate(instance, schema, root_schema=root_schema, strict=strict)
    if errors:
        raise SchemaValidationError(errors)
