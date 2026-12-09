"""按型号查询物料与数据手册（可选联网，默认关闭）。

来源与授权
----------
查询接口与字段用法**参考**自本项目作者的既有仓库：

    Gary-Hobson/skills · lcsc-datasheet/scripts/lcsc.py
    commit 5279c49310fd（该仓库为本项目作者本人所有，已获授权使用）

改动：只保留"按型号检索 + 返回候选手册链接"的最小路径，用标准库 urllib 实现（零依赖）；
去掉 HTML 抓取与自动下载，改为**显式同意 + 只输出候选链接**，避免在未确认的情况下把
本地物料信息发往第三方服务。

隐私与网络
----------
* 默认不联网；调用方必须显式传入 ``allow_network=True``（CLI 为 ``--allow-network``）。
* 只会把**器件型号字符串**发送给 https://jlcsearch.tscircuit.com/api/search；
  不会发送位号、网络名、原理图内容或任何设计文件。
* 返回结果只登记为"候选"，不得当作已验证的型号匹配。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

JLCSEARCH_BASE = "https://jlcsearch.tscircuit.com"
USER_AGENT = "hardwarecheck-netlist_parser/0.1 (local research tool)"


@dataclass
class PartLookupResult:
    mpn: str
    endpoint: str | None = None
    queried: bool = False
    candidates: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "mpn": self.mpn,
            "queried": self.queried,
            "endpoint": self.endpoint,
            "candidate_count": len(self.candidates),
            "candidates": self.candidates,
            "errors": self.errors,
            "notes": self.notes,
        }


def lookup_mpn(mpn: str, allow_network: bool = False, limit: int = 5, timeout: int = 15) -> PartLookupResult:
    """按型号查询候选物料与手册链接。未显式允许联网时直接返回说明。"""

    result = PartLookupResult(mpn=mpn)
    if not allow_network:
        result.notes.append(
            "默认不联网。若确认可以把该型号字符串发送到第三方查询服务，请加 --allow-network；"
            "本工具只发送型号，不发送位号/网络/设计文件。"
        )
        return result
    query = urllib.parse.urlencode({"q": mpn, "limit": max(1, min(limit, 20))})
    url = f"{JLCSEARCH_BASE}/api/search?{query}"
    result.endpoint = url
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        result.queried = True
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:  # pragma: no cover - 网络相关
        result.errors.append(f"{type(exc).__name__}: {exc}")
        result.notes.append("查询失败不影响本地解析与电源树结论；可改用本地 datasheets/ 目录。")
        return result

    for item in (payload.get("components") or [])[:limit]:
        result.candidates.append(
            {
                "mpn": item.get("mfr") or item.get("mpn") or item.get("description"),
                "lcsc": item.get("lcsc"),
                "description": item.get("description"),
                "package": item.get("package"),
                "stock": item.get("stock"),
                "datasheet_url": item.get("datasheet"),
                "status": "CANDIDATE_EXTERNAL_LOOKUP_NOT_VERIFIED",
            }
        )
    result.notes.append("候选结果来自第三方检索服务，未核对实物/批次；引用手册参数前必须核对型号与版本。")
    return result
