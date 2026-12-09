"""HardwareCheck netlist_parser：OrCAD 网表确定性解析与查询工具。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

__version__ = "0.3.3"

# 产物统一用 LF 换行（quota #43）。
# `Path.write_text()` 在 Windows 上默认把 "\n" 翻译成 "\r\n"，Linux 上不翻译，
# 于是同一输入在两个平台产出**字节不同**的文件：回归比对全部失配、git diff 全文件变色。
# 统一写成 "\n" 后，产物跨平台可逐字节比对。
NEWLINE = "\n"


def write_text(path: Path, text: str) -> None:
    """以 UTF-8 + LF 写文本文件（跨平台确定性产物，quota #43）。

    `newline="\\n"` 只关闭**平台翻译**，不会清洗内容里已有的 `\\r`；
    这里额外把 `\\r\\n` / 单独的 `\\r` 归一为 `\\n`，
    保证"写出的字节在任何平台上都只含 LF"这一契约对调用方成立。
    """

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    with path.open("w", encoding="utf-8", newline=NEWLINE) as handle:
        handle.write(normalized)


def write_json(path: Path, payload: Any, *, indent: int | None = 2) -> None:
    """以 UTF-8 + LF 写 JSON（保留中文，非 ASCII 不转义）。"""

    write_text(path, json.dumps(payload, ensure_ascii=False, indent=indent))
