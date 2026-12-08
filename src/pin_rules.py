"""ERC 必连/可悬空判定规则库。

为什么需要它：
    KiCad 的 ERC 只会说「这个引脚没连」，但没连分两种：漏接（真错误）和
    未使用的空闲脚（完全正常）。ERC 报告里 20 条「引脚悬空」，可能 18 条是
    芯片没用到的 GPIO —— 不分青红皂白全报出来，等于没报。

    这份模块把每条违规判成三档：
        must_fix  必改
        review    待确认
        allowed   可悬空

判据来源（按优先级从高到低）：
    1. 虚拟符号（PWR_FLAG 之类，PCB 上没有它）
    2. 与器件无关的检查项（库表未登记、栅格没对齐……）
    3. 器件级规则里的具体引脚（data/pin_rules.json 的 symbols.*.pins）
    4. 器件级默认判定（symbols.*.verdict）
    5. 引脚电气类型（电源输入必须接、双向可悬空……）
    6. 检查项默认判定（kinds.*）

规则放在 data/pin_rules.json，改规则不用改代码。
"""
from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATH = ROOT / "data" / "pin_rules.json"

# 这些检查项跟「哪个引脚」无关，直接按类型定档，不看器件
KIND_ONLY = {
    "lib_symbol_issues",
    "endpoint_off_grid",
    "pin_to_pin",
    "label_dangling",
    "unconnected_wire_endpoint",
    "power_pin_not_driven",
}

# 覆盖度统计里算「规则库给了明确判断」的来源
COVERED_SOURCES = {"symbol.pins", "symbol", "pin_type"}

_cache: dict = {"mtime": None, "rules": None}


def load(path=None) -> dict:
    """读规则文件（按 mtime 缓存，改完 json 不用重启服务）。"""
    p = Path(path) if path else DEFAULT_PATH
    if not p.is_file():
        return {"kinds": {}, "pin_types": {}, "symbols": {}, "virtual_symbols": []}
    mtime = p.stat().st_mtime
    if _cache["rules"] is not None and _cache["mtime"] == mtime:
        return _cache["rules"]
    rules = json.loads(p.read_text(encoding="utf-8"))
    _cache["mtime"] = mtime
    _cache["rules"] = rules
    return rules


def norm_pin(name: str) -> str:
    """把 ERC 里的引脚名归一化：`~{CTS}` / `~CTS` / `cts` 都变成 `CTS`。"""
    s = str(name or "").strip()
    s = re.sub(r"~\{([^}]*)\}", r"\1", s)
    s = s.replace("~", "").replace("{", "").replace("}", "")
    return s.strip().upper()


def symbol_name(lib_id: str) -> str:
    """`Device:LED` -> `LED`；没有库前缀时原样返回。"""
    s = str(lib_id or "")
    return s.split(":", 1)[1] if ":" in s else s


def _match_symbol(rules: dict, lib_id: str):
    """在 symbols 里找最匹配的一条：全名 > 符号名 > 通配符。"""
    table = rules.get("symbols") or {}
    if not lib_id:
        return None
    if lib_id in table:
        return table[lib_id]
    name = symbol_name(lib_id)
    if name in table:
        return table[name]
    for pattern, rule in table.items():
        if "*" in pattern and (fnmatch.fnmatchcase(name, pattern)
                               or fnmatch.fnmatchcase(lib_id, pattern)):
            return rule
    return None


def is_virtual(rules: dict, lib_id: str, ref: str) -> bool:
    if str(ref or "").startswith("#"):
        return True
    virt = rules.get("virtual_symbols") or []
    return bool(lib_id) and (lib_id in virt or symbol_name(lib_id) == "PWR_FLAG")


def classify(kind: str, lib_id: str = "", pin_name: str = "",
             pin_type: str = "", rules: dict = None) -> tuple:
    """判一条 ERC 违规该不该修。

    返回 (verdict, why, source)：
        verdict  must_fix / review / allowed
        source   这一条是被哪一级规则判的，前端用来标「规则库覆盖度」
    """
    rules = rules if rules is not None else load()
    kinds = rules.get("kinds") or {}
    pin_types = rules.get("pin_types") or {}

    # 1. 虚拟符号：PWR_FLAG 之类，PCB 上没有它
    if is_virtual(rules, lib_id, ""):
        return "allowed", "虚拟符号（PWR_FLAG 等），只用于声明电源来源，不需要连接。", "virtual"

    # 2. 与引脚无关的检查项
    if kind in KIND_ONLY:
        rule = kinds.get(kind)
        if rule:
            return rule["verdict"], rule.get("why", ""), "kind"

    # 3. 器件级规则：先看具体引脚，再看器件默认
    sym = _match_symbol(rules, lib_id)
    if sym:
        pins = sym.get("pins") or {}
        key = norm_pin(pin_name)
        for pat, rule in pins.items():
            if norm_pin(pat) != key:
                continue
            # 引脚规则可以写成 "must_fix"，也可以写成
            # {"verdict": "must_fix", "why": "这个脚为什么必须接"}
            if isinstance(rule, dict):
                return (rule.get("verdict", "review"),
                        rule.get("why") or sym.get("why", ""), "symbol.pins")
            return rule, sym.get("why", ""), "symbol.pins"
        if sym.get("verdict"):
            return sym["verdict"], sym.get("why", ""), "symbol"

    # 4. 引脚电气类型
    rule = pin_types.get(str(pin_type or "").strip())
    if rule:
        return rule["verdict"], rule.get("why", ""), "pin_type"

    # 5. 检查项默认
    rule = kinds.get(kind)
    if rule:
        return rule["verdict"], rule.get("why", ""), "kind"

    return "review", "规则库没有收录这类问题，需要人看一眼。", "fallback"


SYM_BLOCK = re.compile(r"\(symbol\s*\(lib_id\s+\"([^\"]+)\"\)")


def ref_map(sch_path) -> dict:
    """从原理图里读出「位号 -> 符号库 ID」，如 U1 -> MCU_Microchip_ATmega:ATmega328P-P。

    ERC 报告只给位号和引脚名，不给器件型号；要靠这张表才能查到器件级规则。
    原理图是 s 表达式，这里按 symbol 块切开逐个找 lib_id 与 Reference，
    比写一个完整解析器简单得多，也够用。
    """
    p = Path(sch_path)
    if not p.is_file():
        return {}
    text = p.read_text(encoding="utf-8", errors="replace")
    out = {}
    blocks = re.split(r"\n\s*\(symbol\s*\(lib_id\s+", text)
    for block in blocks[1:]:
        head = block[:200]
        m = re.match(r"\"([^\"]+)\"", head)
        if not m:
            continue
        lib = m.group(1)
        r = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', block)
        if r:
            out[r.group(1)] = lib
    return out
