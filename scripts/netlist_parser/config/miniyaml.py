"""最小 YAML 子集解析器（architecture.md §7.2 的项目清单格式）。

为什么不用 PyYAML：本模块只服务 `hardbuddy.yaml` / `lock.yaml` 项目清单，用到的 YAML
特性极少（折叠块 `>`、流式列表、普通嵌套映射），761 行标准库实现比引入 PyYAML 更轻。
**这不是禁令**——quota #6 已改为"优先标准库，覆盖不了就用成熟库"，
知识包校验等复杂场景已改用 `jsonschema`。若要换成 PyYAML，只需改本文件与调用点。

本模块对"读歪清单"零容忍：清单决定后续所有检查的作用域与产物路径，
**静默误解析比解析失败危险得多**。因此策略是"能表达的语法尽量小，不能确认的构造一律报错",
错误消息统一带行号（能定位时也带列号），让写清单的人一眼看出改哪一行。

支持的语法
----------
- 注释 `#`（引号内不算注释；且 `#` 前面不是空白时属于标量内容，例如 `url: a#b`）、空行；
- 空格缩进的块映射 `key: value`；
- 块序列 `- item`：元素可以是标量、映射（`- key: value`）、嵌套序列（`- - a`）；
  也可以只写一个 `-` 再换行缩进写子节点；
- 标量：整数、浮点、`true`/`false`、`null`/`~`/空值、裸字符串、单/双引号字符串
  （双引号支持 ``\\n``、``\\t``、``\\r``、``\\\\``、``\\"``、``\\/`` 转义）；
- 单行流式集合 `[a, b]` 与 `{a: 1, b: x}`（可嵌套，不允许跨行）；
- 块标量 `|`（保留换行，末尾保留单个换行）与 `>`（折叠为空格）；
- 文件开头的文档标记 `---`；空文件/空文档返回 `None`；
- 单行 JSON 天然可解析（JSON 是 YAML 的子集），多行 JSON 会被当作多行流式集合拒绝。

显式拒绝（一律 `MiniYamlError`，不猜、不降级）
--------------------------------------------
制表符缩进、锚点 `&` / 别名 `*` / 标签 `!` / 合并键 `<<`、复杂键 `? key`、
多行流式集合、同一映射内的重复键、缩进不规整、未闭合引号、多文档、顶层不是映射。

已知的取舍（属"故意不支持"而非遗漏）
------------------------------------
- 不支持锚点/别名：清单应当是自解释的，复用靠包/规则引用而不是 YAML 内部引用；
- 不支持多文档：一个文件就是一份清单，合并语义会破坏"锁定版本"的确定性；
- 不支持顶层序列：项目清单必须是映射，顶层是列表时多半是写错了层级；
- 不支持多行裸字符串（folded plain scalar）：它会和缩进错误难以区分，宁可报错；
- `>` 不做"更深缩进行不折叠"的完整 YAML 规则，只按段落折叠。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterator
from typing import Any, NoReturn

__all__ = ["MiniYamlError", "load", "loads"]

# 整数字面量：可选符号 + 十进制数字（不支持 0x/0o/前导下划线）。
_INT_RE = re.compile(r"^[-+]?\d+$")
# 浮点字面量：必须含小数点或指数，否则交给整数分支。
_FLOAT_RE = re.compile(r"^[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?$")
# 双引号里允许的转义（含 JSON 的 `\/`，方便直接吃 JSON 文本）。
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "/": "/"}
_NULL_WORDS = frozenset({"~", "null", "Null", "NULL"})
_TRUE_WORDS = frozenset({"true", "True", "TRUE"})
_FALSE_WORDS = frozenset({"false", "False", "FALSE"})
_BLOCK_INDICATORS = ("|", ">")
#: 嵌套层数上限。清单不可能这么深，设限是为了让病态输入得到
#: 带行号的 MiniYamlError，而不是把 RecursionError 漏给调用方。
_MAX_DEPTH = 64


class MiniYamlError(Exception):
    """YAML 子集解析失败。行号/列号从 1 开始；`line` 为 `None` 表示整体性错误。"""

    def __init__(
        self,
        message: str,
        line: int | None = None,
        column: int | None = None,
        *,
        source: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.line = line
        self.column = column
        self.source = source

    def __str__(self) -> str:
        where = self.source or "<string>"
        if self.line is not None:
            location = f"第 {self.line} 行"
            if self.column is not None:
                location += f"第 {self.column} 列"
            where = f"{where} {location}"
        return f"{where}: {self.message}"


def loads(text: str, *, source: str = "<string>") -> Any:
    """解析 YAML 子集文本。

    `source` 只用于错误消息里的位置前缀（通常是文件路径）。
    顶层必须是映射或空文档；顶层是标量/序列时抛 `MiniYamlError`。
    """

    if not isinstance(text, str):
        raise TypeError("loads() 只接受 str；要读文件请用 load(path)")
    return _Parser(text, source).parse()


def load(path: Path | str) -> Any:
    """读取 UTF-8 的 YAML 子集文件并解析（返回值语义同 `loads`）。"""

    file_path = Path(path)
    return loads(file_path.read_text(encoding="utf-8"), source=file_path.as_posix())


@dataclass
class _Line:
    """一条物理行：去掉缩进后的正文 + 原始行（块标量需要原文）。"""

    number: int
    indent: int
    text: str
    raw: str


def _starts_quote(text: str, index: int) -> bool:
    """判断 `index` 处的引号是不是"引号节点的开头"。

    只有行首或前面是空白/`:`/`[`/`{`/`,` 的引号才算——否则 `don't` 里的撇号会被
    当成单引号的开头，把整行剩余部分吞掉（连注释都剥不掉）。
    """

    return index == 0 or text[index - 1] in " \t:[{,"


def _unquoted_positions(text: str) -> Iterator[tuple[int, str]]:
    """按顺序产出**引号之外**的 `(下标, 字符)`，引号本身不产出。

    注释识别和键值拆分只需要看引号之外的部分，但又必须知道引号在哪儿结束，
    所以两处共用一个状态机：单引号里的 `''` 是转义，双引号里的 `\\` 是转义。
    """

    quote: str | None = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                if index + 1 < len(text) and text[index + 1] == "'":
                    index += 2
                    continue
                quote = None
            index += 1
            continue
        if quote == '"':
            if char == "\\":
                index += 2
                continue
            if char == '"':
                quote = None
            index += 1
            continue
        if char in "'\"" and _starts_quote(text, index):
            quote = char
            index += 1
            continue
        yield index, char
        index += 1


def _strip_comment(text: str) -> str:
    """去掉行尾注释。

    规则与 YAML 一致：引号内部的 `#` 不是注释；`#` 只有在行首或前面是空白时才起注释作用，
    这样 `url: http://a#b` 不会被截成 `url: http://a`。
    """

    for index, char in _unquoted_positions(text):
        if char == "#" and (index == 0 or text[index - 1] in " \t"):
            return text[:index]
    return text


def _find_entry_colon(text: str) -> int | None:
    """找到把 `key: value` 分开的那个冒号（引号内的冒号跳过）。

    冒号必须后跟空白或位于行尾——这是 YAML 的普通标量规则，
    所以 `12:30` 不会被当成映射项，`url: http://a` 也只有一个键。
    """

    for index, char in _unquoted_positions(text):
        if char == ":" and (index + 1 == len(text) or text[index + 1] in " \t"):
            return index
    return None


def _to_scalar(raw: str) -> Any:
    """把裸标量转成 Python 值；认不出来的一律当字符串（不猜）。"""

    if raw == "":
        return None
    if raw in _NULL_WORDS:
        return None
    if raw in _TRUE_WORDS:
        return True
    if raw in _FALSE_WORDS:
        return False
    if _INT_RE.match(raw):
        return int(raw)
    if _FLOAT_RE.match(raw) and any(marker in raw for marker in ".eE"):
        return float(raw)
    return raw


def _fold_lines(body: list[str]) -> str:
    """`>` 的折叠：同段落内的行用空格连接，段落之间按空行数保留换行。"""

    folded = ""
    pending_blank = 0
    started = False
    for line in body:
        if line.strip() == "":
            pending_blank += 1
            continue
        if not started:
            folded = line
            started = True
        elif pending_blank:
            folded += "\n" * pending_blank + line
        else:
            folded += " " + line
        pending_blank = 0
    return folded


class _Parser:
    """按缩进递归下降的行式解析器。"""

    def __init__(self, text: str, source: str) -> None:
        self._source = source
        self._lines = self._scan(text)
        self._index = 0
        self._depth = 0

    # ---------- 基础工具 ----------

    def _enter(self, line: _Line) -> None:
        """进入一层嵌套；超过上限时报错，不让 RecursionError 泄漏出去。"""

        self._depth += 1
        if self._depth > _MAX_DEPTH:
            self._error(f"嵌套超过 {_MAX_DEPTH} 层，清单不应有这么深的层级", line, 0)

    def _leave(self) -> None:
        self._depth -= 1

    def _error(self, message: str, line: _Line, offset: int | None = None) -> NoReturn:
        """抛出带位置信息的错误。`offset` 是相对正文（去缩进后）的 0 基偏移。"""

        column = None if offset is None else line.indent + offset + 1
        raise MiniYamlError(message, line=line.number, column=column, source=self._source)

    def _scan(self, text: str) -> list[_Line]:
        """归一换行、检查缩进里的 tab，产出物理行表。"""

        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if normalized.startswith("\ufeff"):
            normalized = normalized[1:]
        lines: list[_Line] = []
        for number, raw in enumerate(normalized.split("\n"), start=1):
            cursor = 0
            while cursor < len(raw) and raw[cursor] in " \t":
                cursor += 1
            leading = raw[:cursor]
            if "\t" in leading:
                raise MiniYamlError(
                    "缩进里出现了制表符（tab），本解析器只接受空格缩进",
                    line=number,
                    column=leading.index("\t") + 1,
                    source=self._source,
                )
            lines.append(_Line(number=number, indent=cursor, text=raw[cursor:], raw=raw))
        return lines

    def _content(self, line: _Line) -> str:
        """结构化解析用的正文：去注释、去首尾空白（空白行返回空串）。"""

        return _strip_comment(line.text).strip()

    def _skip_blank(self) -> None:
        while self._index < len(self._lines) and self._content(self._lines[self._index]) == "":
            self._index += 1

    def _peek_content_index(self) -> int | None:
        cursor = self._index
        while cursor < len(self._lines) and self._content(self._lines[cursor]) == "":
            cursor += 1
        return cursor if cursor < len(self._lines) else None

    def _guard_marker(self, text: str, line: _Line) -> None:
        """文档标记/结束标记都不支持第二次出现。"""

        if text == "---" or text.startswith("--- "):
            self._error("只支持单个文档：`---` 只能出现在文件开头", line)
        if text == "..." or text.startswith("... "):
            self._error("不支持文档结束标记 `...`", line)

    def _split_entry(self, text: str, line: _Line) -> tuple[str, str, int] | None:
        """把一行拆成 (键原文, 值原文, 值在正文中的偏移)；不是映射项返回 None。"""

        if not text:
            return None
        if text[0] == "?" and (len(text) == 1 or text[1] in " \t"):
            self._error("不支持复杂键（`? key` 形式），请改用普通 `key: value`", line, 0)
        if text[0] in "[{":
            # 单行流式集合不是映射项（`{a: 1}` 整体是一个值）。
            return None
        colon = _find_entry_colon(text)
        if colon is None:
            return None
        key = text[:colon].strip()
        if not key:
            return None
        remainder = text[colon + 1 :]
        value = remainder.lstrip(" ")
        return key, value, colon + 1 + (len(remainder) - len(value))

    def _parse_key(self, raw: str, line: _Line) -> str:
        """键统一成 `str`：`true:` → `"true"`，`1:` → `"1"`，不做标量类型转换。"""

        key = raw.strip()
        if key == "<<":
            self._error("不支持合并键 `<<`，请显式写出每个键", line)
        if key[:1] in ("'", '"'):
            key = self._unquote(key, line)
        return key

    def _unquote(self, raw: str, line: _Line, base: int = 0) -> str:
        """解析单/双引号字符串，并拒绝闭合后的多余内容；`base` 是该串在正文里的起始偏移。"""

        quote = raw[0]
        if quote == "'":
            chars: list[str] = []
            index = 1
            while index < len(raw):
                char = raw[index]
                if char == "'":
                    if index + 1 < len(raw) and raw[index + 1] == "'":
                        chars.append("'")
                        index += 2
                        continue
                    trailing = raw[index + 1 :].strip()
                    if trailing:
                        self._error("引号字符串后面出现了多余内容", line, base + index + 2)
                    return "".join(chars)
                chars.append(char)
                index += 1
            self._error("未闭合的单引号字符串", line, base)
        chars = []
        index = 1
        while index < len(raw):
            char = raw[index]
            if char == "\\":
                if index + 1 >= len(raw):
                    self._error("未闭合的双引号字符串", line, base + index)
                escape = raw[index + 1]
                mapped = _ESCAPES.get(escape)
                if mapped is None:
                    self._error(f"不支持的双引号转义 `\\{escape}`", line, base + index)
                chars.append(mapped)
                index += 2
                continue
            if char == '"':
                trailing = raw[index + 1 :].strip()
                if trailing:
                    self._error("引号字符串后面出现了多余内容", line, base + index + 2)
                return "".join(chars)
            chars.append(char)
            index += 1
        self._error("未闭合的双引号字符串", line, base)

    # ---------- 值 ----------

    def _parse_inline(self, raw: str, line: _Line, offset: int = 0) -> Any:
        """解析行内的一个值：流式集合、引号字符串或裸标量。"""

        text = raw.strip()
        if text.startswith("&"):
            self._error("不支持锚点 `&`，清单不靠 YAML 内部引用复用", line, offset)
        if text.startswith("*"):
            self._error("不支持别名 `*`，清单不靠 YAML 内部引用复用", line, offset)
        if text.startswith("!"):
            self._error("不支持标签 `!`（如 `!!str`），类型由写法本身决定", line, offset)
        if text == "-" or text.startswith("- "):
            self._error("块序列项必须换行并缩进书写，不能跟在键的同一行", line, offset)
        if text[:1] in ("[", "{"):
            return _FlowParser(self, text, line, offset).parse()
        if text[:1] in ("'", '"'):
            return self._unquote(text, line, offset)
        if _find_entry_colon(text) is not None:
            self._error(
                "普通标量里出现了未加引号的 `: `；要表达含冒号的字符串请加引号",
                line,
                offset,
            )
        return _to_scalar(text)

    def _parse_block_scalar(self, indicator: str, parent_indent: int, line: _Line) -> str:
        """解析 `|` / `>` 块标量；`self._index` 指向指示符所在行。"""

        self._index += 1
        body: list[str] = []
        content_indent: int | None = None
        while self._index < len(self._lines):
            current = self._lines[self._index]
            if current.raw.strip() == "":
                body.append("")
                self._index += 1
                continue
            if current.indent <= parent_indent:
                break
            if content_indent is None:
                content_indent = current.indent
            if current.indent < content_indent:
                self._error("块标量内容的缩进比第一行更浅", current, 0)
            body.append(current.raw[content_indent:])
            self._index += 1
        while body and body[-1].strip() == "":
            body.pop()
        if not body:
            return ""
        text = "\n".join(body) if indicator == "|" else _fold_lines(body)
        return text + "\n"

    # ---------- 节点 ----------

    def _parse_node(self, indent: int) -> Any:
        """解析缩进恰为 `indent` 的一个节点：映射、序列或标量。"""

        self._skip_blank()
        line = self._lines[self._index]
        text = self._content(line)
        if line.indent != indent:
            self._error(
                f"缩进不规整：这一行缩进了 {line.indent} 个空格，上级节点要求 {indent} 个",
                line,
                0,
            )
        self._guard_marker(text, line)
        self._enter(line)
        try:
            if _is_sequence_item(text):
                return self._parse_sequence(indent)
            if self._split_entry(text, line) is not None:
                return self._parse_mapping(indent)
            value = self._parse_inline(text, line)
            self._index += 1
            deeper = self._peek_content_index()
            if deeper is not None and self._lines[deeper].indent > indent:
                self._error("标量后面出现了更深缩进的内容", self._lines[deeper], 0)
            return value
        finally:
            self._leave()

    def _parse_mapping(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            self._skip_blank()
            if self._index >= len(self._lines):
                return result
            line = self._lines[self._index]
            text = self._content(line)
            if line.indent < indent:
                return result
            if line.indent > indent:
                self._error(
                    f"缩进不规整：这一行缩进了 {line.indent} 个空格，同级键在 {indent} 个",
                    line,
                    0,
                )
            self._guard_marker(text, line)
            if _is_sequence_item(text):
                self._error("同一层级里混用了序列项和映射键，缩进可能不一致", line, 0)
            entry = self._split_entry(text, line)
            if entry is None:
                self._error("这里应该是 `key: value` 形式", line, 0)
            key_raw, value_raw, value_offset = entry
            key = self._parse_key(key_raw, line)
            if key in result:
                self._error(f"重复的键 {key!r}（同一个映射里不能出现两次）", line, 0)
            header = line
            if value_raw == "":
                self._index += 1
                deeper = self._peek_content_index()
                if deeper is not None and self._lines[deeper].indent > indent:
                    self._index = deeper
                    result[key] = self._parse_node(self._lines[deeper].indent)
                else:
                    result[key] = None
            elif value_raw in _BLOCK_INDICATORS:
                # 块标量自己吃掉指示符行，这里不能提前推进游标。
                result[key] = self._parse_block_scalar(value_raw, indent, header)
            elif value_raw[:1] in _BLOCK_INDICATORS:
                self._error(
                    f"不支持的块标量指示符 `{value_raw}`，只支持 `|` 与 `>`", header, value_offset
                )
            else:
                self._index += 1
                result[key] = self._parse_inline(value_raw, header, value_offset)

    def _parse_sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            self._skip_blank()
            if self._index >= len(self._lines):
                return items
            line = self._lines[self._index]
            text = self._content(line)
            if line.indent < indent:
                return items
            if line.indent > indent:
                self._error(
                    f"缩进不规整：这一行缩进了 {line.indent} 个空格，同级序列项在 {indent} 个",
                    line,
                    0,
                )
            self._guard_marker(text, line)
            if not _is_sequence_item(text):
                self._error("序列项必须以 `- ` 开头（或用 `-` 单独占一行再缩进写子节点）", line, 0)
            remainder = text[1:]
            rest = remainder.lstrip(" ")
            offset = 1 + (len(remainder) - len(rest))
            if rest == "":
                self._index += 1
                deeper = self._peek_content_index()
                if deeper is not None and self._lines[deeper].indent > indent:
                    self._index = deeper
                    items.append(self._parse_node(self._lines[deeper].indent))
                else:
                    items.append(None)
            elif rest in _BLOCK_INDICATORS:
                items.append(self._parse_block_scalar(rest, indent, line))
            elif rest[:1] in _BLOCK_INDICATORS:
                self._error(
                    f"不支持的块标量指示符 `{rest}`，只支持 `|` 与 `>`", line, offset
                )
            else:
                entry = self._split_entry(rest, line)
                if entry is not None or _is_sequence_item(rest):
                    # `- key: value` / `- - a`：把本行改写成更深缩进的子块首行，
                    # 之后完全复用映射/序列解析，避免再实现一套"行内键"逻辑。
                    line.indent = indent + offset
                    line.text = rest
                    if entry is not None:
                        items.append(self._parse_mapping(line.indent))
                    else:
                        items.append(self._parse_sequence(line.indent))
                else:
                    items.append(self._parse_inline(rest, line, offset))
                    self._index += 1

    # ---------- 入口 ----------

    def parse(self) -> Any:
        self._skip_blank()
        first: _Line | None = None
        if self._index < len(self._lines):
            first = self._lines[self._index]
            if self._content(first) == "---":
                self._index += 1
                self._skip_blank()
                first = self._lines[self._index] if self._index < len(self._lines) else None
            elif self._content(first).startswith("--- "):
                self._error("`---` 后面不能跟内容，文档正文请换行书写", first, 0)
        if first is None:
            return None
        if first.indent != 0:
            self._error(
                f"顶层内容的缩进必须是 0，实际是 {first.indent} 个空格", first, 0
            )
        value = self._parse_node(0)
        self._skip_blank()
        if self._index < len(self._lines):
            self._error("文件末尾还有无法归属的内容", self._lines[self._index], 0)
        if not isinstance(value, dict):
            kind = "序列" if isinstance(value, list) else "标量"
            self._error(
                f"顶层必须是映射（项目清单是 key: value 结构），实际是{kind}",
                first,
                0,
            )
        return value


def _is_sequence_item(text: str) -> bool:
    """`-` 单独成行，或 `- ` 开头（`-1` 是负数，不是序列项）。"""

    return text == "-" or text.startswith("- ")


class _FlowParser:
    """单行流式集合解析器：`[a, b]` 与 `{a: 1, b: x}`，可嵌套但必须同行闭合。"""

    def __init__(self, parser: _Parser, text: str, line: _Line, offset: int = 0) -> None:
        self._parser = parser
        self._text = text
        self._line = line
        self._base = offset
        self._pos = 0

    # ---------- 基础工具 ----------

    def _error(self, message: str) -> NoReturn:
        self._parser._error(message, self._line, self._base + self._pos)

    def _skip_spaces(self) -> None:
        while self._pos < len(self._text) and self._text[self._pos] == " ":
            self._pos += 1

    def _at_end(self) -> bool:
        return self._pos >= len(self._text)

    # ---------- 入口 ----------

    def parse(self) -> Any:
        value = self._value()
        self._skip_spaces()
        if not self._at_end():
            self._error("流式集合后面出现了多余内容")
        return value

    # ---------- 组合 ----------

    def _value(self) -> Any:
        self._skip_spaces()
        if self._at_end():
            self._error("流式集合没写完（不支持多行流式集合）")
        char = self._text[self._pos]
        self._parser._enter(self._line)
        try:
            if char == "[":
                return self._sequence()
            if char == "{":
                return self._mapping()
            if char in "'\"":
                start = self._pos
                return self._parser._unquote(self._quoted_text(), self._line, self._base + start)
            return self._plain()
        finally:
            self._parser._leave()

    def _sequence(self) -> list[Any]:
        self._pos += 1
        items: list[Any] = []
        while True:
            self._skip_spaces()
            if self._at_end():
                self._error("流式序列 `[` 没有在同一行闭合（不支持多行流式集合）")
            if self._text[self._pos] == "]":
                self._pos += 1
                return items
            items.append(self._value())
            self._skip_spaces()
            if self._at_end():
                self._error("流式序列 `[` 没有在同一行闭合（不支持多行流式集合）")
            char = self._text[self._pos]
            if char == ",":
                self._pos += 1
                continue
            if char == "]":
                self._pos += 1
                return items
            self._error(f"流式序列里出现了意外字符 {char!r}，元素之间请用逗号分隔")

    def _mapping(self) -> dict[str, Any]:
        self._pos += 1
        result: dict[str, Any] = {}
        while True:
            self._skip_spaces()
            if self._at_end():
                self._error("流式映射 `{` 没有在同一行闭合（不支持多行流式集合）")
            if self._text[self._pos] == "}":
                self._pos += 1
                return result
            key = self._key()
            self._skip_spaces()
            if self._at_end() or self._text[self._pos] != ":":
                self._error("流式映射里的键后面缺少 `:`")
            self._pos += 1
            value = self._value()
            if key in result:
                self._error(f"重复的键 {key!r}（同一个映射里不能出现两次）")
            result[key] = value
            self._skip_spaces()
            if self._at_end():
                self._error("流式映射 `{` 没有在同一行闭合（不支持多行流式集合）")
            char = self._text[self._pos]
            if char == ",":
                self._pos += 1
                continue
            if char == "}":
                self._pos += 1
                return result
            self._error(f"流式映射里出现了意外字符 {char!r}，键值对之间请用逗号分隔")

    # ---------- 原子 ----------

    def _key(self) -> str:
        if self._at_end():
            self._error("流式映射里缺少键")
        if self._text[self._pos] in "'\"":
            start = self._pos
            return self._parser._unquote(self._quoted_text(), self._line, self._base + start)
        start = self._pos
        while not self._at_end() and self._text[self._pos] not in ":,}":
            self._pos += 1
        key = self._text[start : self._pos].strip()
        if not key:
            self._error("流式映射里缺少键")
        if key == "<<":
            self._error("不支持合并键 `<<`，请显式写出每个键")
        if key.startswith("?") and (len(key) == 1 or key[1] in " \t"):
            self._error("不支持复杂键（`? key` 形式）")
        return key

    def _quoted_text(self) -> str:
        """从当前位置取出一个完整引号串（含引号），交给 `_unquote` 解码。"""

        quote = self._text[self._pos]
        start = self._pos
        self._pos += 1
        while not self._at_end():
            char = self._text[self._pos]
            if quote == '"' and char == "\\":
                self._pos += 2
                continue
            if char == quote:
                doubled = (
                    quote == "'"
                    and self._pos + 1 < len(self._text)
                    and self._text[self._pos + 1] == "'"
                )
                if doubled:  # 单引号里的 `''` 是转义，不是闭合
                    self._pos += 2
                    continue
                self._pos += 1
                return self._text[start : self._pos]
            self._pos += 1
        self._error("未闭合的引号字符串（流式集合里也不能跨行）")

    def _plain(self) -> Any:
        start = self._pos
        while not self._at_end() and self._text[self._pos] not in ",]}":
            self._pos += 1
        raw = self._text[start : self._pos].strip()
        if not raw:
            self._error("流式集合里缺少值")
        prefix = raw[:1]
        if prefix == "&":
            self._parser._error("不支持锚点 `&`，清单不靠 YAML 内部引用复用", self._line, self._base + start)
        if prefix == "*":
            self._parser._error("不支持别名 `*`，清单不靠 YAML 内部引用复用", self._line, self._base + start)
        if prefix == "!":
            self._parser._error(
                "不支持标签 `!`（如 `!!str`），类型由写法本身决定", self._line, self._base + start
            )
        if _find_entry_colon(raw) is not None:
            self._error("流式集合里不支持 `key: value` 形式的元素，请用 `{key: value}`")
        return _to_scalar(raw)
