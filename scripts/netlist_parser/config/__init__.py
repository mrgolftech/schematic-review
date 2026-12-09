"""项目清单配置层：`hardbuddy.yaml` / `lock.yaml` 的读取（architecture.md §7.2）。

项目清单只用到少量 YAML 特性，所以用 `miniyaml` 这个显式受限的 YAML 子集解析器
（不是"禁止 PyYAML"，依赖策略见 quota #6）：
它只认清单需要的语法，遇到锚点、标签、多文档等构造直接报错并给出行号，
避免"清单被读歪但没人发现"。
"""

from __future__ import annotations

from netlist_parser.config.miniyaml import MiniYamlError, load, loads

__all__ = ["MiniYamlError", "load", "loads"]
