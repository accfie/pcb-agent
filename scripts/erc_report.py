#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""对生成的原理图跑 KiCad 的 ERC（电气规则检查），并把结果翻译成人话。

用法：
    python scripts/erc_report.py out/auto/Board.kicad_sch

为什么需要它：
    网表对账只证明"图忠实于 JSON"，不证明"电路合理"。
    ERC 是 KiCad 自带的电气规则检查，能发现空脚、电源未驱动、输出短接等问题。
    但它默认只吐一堆代码（如 power_pin_not_driven），新手看不懂，所以这里做分组解释。
"""
from __future__ import annotations

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import kicad_env, winproc  # noqa: E402

# 违规类型 -> (等级, 人话解释)
EXPLAIN = {
    "lib_symbol_issues": (
        "可忽略",
        "原理图里引用的符号库没有登记在 KiCad 的库表里。符号定义已内嵌进文件，图形显示正常；"
        "用 KiCad 图形界面打开过一次并确认库表后即消失。",
    ),
    "power_pin_not_driven": (
        "需注意",
        "某个电源引脚没有任何驱动源。生成器会给 VCC/GND/VIN 等电源网络补 PWR_FLAG，"
        "若仍出现说明该网络的命名不在电源名单里，或确实缺驱动。",
    ),
    "endpoint_off_grid": (
        "可忽略",
        "引脚或连线没对齐 1.27mm 栅格。不影响电气连接，只影响后续 PCB 布线手感。",
    ),
    "pin_not_connected": (
        "需注意",
        "有引脚悬空。若是芯片的空闲 I/O 属正常，若是二极管、晶振、连接器则可能漏连。",
    ),
    "pin_not_driven": (
        "需注意",
        "输入型引脚没有驱动源，通常是漏接。",
    ),
    "pin_to_pin": (
        "多为正常",
        "两个引脚互连但都没有驱动源。无源晶振接到 MCU 的 XTAL 就是这种情形，属正常。",
    ),
    "label_dangling": (
        "严重",
        "有网络标签没贴在导线上——这条网络实际不存在，属于真错误。",
    ),
    "unconnected_wire_endpoint": (
        "需注意",
        "有导线的一端悬空，可能是漏连。",
    ),
}


def analyze(sch: Path) -> dict:
    """跑 ERC 并返回结构化结果（供命令行和网页界面共用）。

    返回：
        {"ok": True, "total": 47, "level": 1, "verdict": "...", "items": [...], "report": "..."}
        或 {"ok": False, "error": "..."}
    level: 0=只剩环境提示  1=需注意  2=有真实错误
    """
    cli = kicad_env.kicad_cli_path()
    if not cli:
        return {"ok": False, "error": "没找到 kicad-cli，无法运行 ERC"}

    report = sch.with_suffix(".erc.rpt")
    proc = subprocess.run(
        [str(cli), "sch", "erc", "--output", str(report), "--severity-all", str(sch)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **winproc.no_window(),
    )
    if not report.exists():
        return {"ok": False, "error": "ERC 没跑起来：%s" % (proc.stderr or proc.stdout)[:400]}

    text = report.read_text(encoding="utf-8", errors="replace")
    kinds = Counter(re.findall(r"^\[([a-z_]+)\]:", text, re.M))
    total = sum(kinds.values())

    level = 0
    items = []
    for kind, count in kinds.most_common():
        lvl, why = EXPLAIN.get(kind, ("未知", "未收录的检查项，建议在 KiCad 里看原文。"))
        if lvl == "严重":
            level = 2
        elif lvl == "需注意" and level < 1:
            level = 1
        items.append({"kind": kind, "count": count, "level": lvl, "why": why})

    verdict = {
        0: "都是环境类提示，不影响电路正确性。",
        1: "有需要注意的项，逐条确认是否为设计取舍。",
        2: "存在真实错误，需要修。",
    }[level]

    return {
        "ok": True,
        "file": sch.name,
        "total": total,
        "level": level,
        "verdict": verdict,
        "items": items,
        "report": report.name,
    }


def main() -> int:
    if len(sys.argv) < 2:
        print("用法：python scripts/erc_report.py <原理图.kicad_sch>")
        return 2
    sch = Path(sys.argv[1])
    if not sch.is_file():
        print("[FAIL] 找不到文件：%s" % sch)
        return 2

    print("=" * 68)
    print(" ERC 电气规则检查：%s" % sch.name)
    print("=" * 68)

    result = analyze(sch)
    if not result.get("ok"):
        print("[FAIL] %s" % result.get("error"))
        return 1

    if result["total"] == 0:
        print("[ OK ] 没有违规项")
        return 0

    print("共 %d 条，按类型分组：" % result["total"])
    print()
    for item in result["items"]:
        print("  %-26s ×%-3d  [%s]" % (item["kind"], item["count"], item["level"]))
        print("      %s" % item["why"])
    print()
    print("完整报告：%s" % result["report"])
    print()
    print("结论：%s" % result["verdict"])
    return 1 if result["level"] == 2 else 0


if __name__ == "__main__":
    raise SystemExit(main())
