#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""对生成的原理图跑 KiCad 的 ERC（电气规则检查），并判定每条问题该不该修。

用法：
    python scripts/erc_report.py out/auto/Board.kicad_sch
    python scripts/erc_report.py out/auto/Board.kicad_sch --json

为什么需要它：
    网表对账只证明「图忠实于 JSON」，不证明「电路合理」。ERC 能发现空脚、
    电源未驱动、标签悬空等问题，但它只会说「这个脚没连」——不会说该不该连。

    所以这里做两件事：
      1. 把 ERC 的代码翻译成人话（按类型分组）；
      2. 拿 data/pin_rules.json 的规则库，把每条判成 必改 / 待确认 / 可悬空。

    实测一块 17 器件的 Arduino 板：ERC 原始 40 条，规则库判完只有 4 条必改
    （两个 LED 的四个脚悬空），其余 36 条是库表提示和空闲 GPIO。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import Counter, OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import kicad_env, pin_rules, winproc  # noqa: E402

LEVEL_TEXT = {"must_fix": "必改", "review": "待确认", "allowed": "可悬空"}

KIND_RE = re.compile(r"^\[([a-z_]+)\]:\s*(.*)$")
SEV_RE = re.compile(r"^;\s*(error|warning)\s*$")
POINT_RE = re.compile(r"^@\(\s*([\d.]+)\s*mm,\s*([\d.]+)\s*mm\):\s*(.*)$")
PIN_RE = re.compile(r"Symbol\s+(\S+)\s+引脚\s+(\S+)\s*\[([^\]]*)\]")
SYM_RE = re.compile(r"符号\s+(\S+)\s*\[([^\]]*)\]")


def parse_report(text: str) -> list:
    """把 ERC 报告拆成一条条违规。

    一个 `[kind]:` 块算一条（和 KiCad 自己的计数一致），块里的 @(...) 行是它
    涉及的具体位置——pin_to_pin 这种会有两个位置。

    返回：
        [{"kind","severity","points":[{"x","y","ref","pin","pin_name",
                                       "pin_type","symbol"}]}]
    """
    blocks = []
    cur = None
    for raw in text.splitlines():
        line = raw.strip()
        m = KIND_RE.match(line)
        if m:
            cur = {"kind": m.group(1), "message": m.group(2),
                   "severity": "warning", "points": []}
            blocks.append(cur)
            continue
        if cur is None:
            continue
        m = SEV_RE.match(line)
        if m:
            cur["severity"] = m.group(1)
            continue
        m = POINT_RE.match(line)
        if not m:
            continue
        x, y, desc = float(m.group(1)), float(m.group(2)), m.group(3)
        point = {"x": x, "y": y, "ref": "", "pin": "",
                 "pin_name": "", "pin_type": "", "symbol": ""}
        mp = PIN_RE.search(desc)
        if mp:
            point["ref"] = mp.group(1)
            point["pin"] = mp.group(2)
            parts = [p.strip() for p in mp.group(3).split(",")]
            point["pin_name"] = parts[0] if parts else ""
            point["pin_type"] = parts[1] if len(parts) > 1 else ""
        else:
            ms = SYM_RE.search(desc)
            if ms:
                point["ref"] = ms.group(1)
                point["symbol"] = ms.group(2)
        cur["points"].append(point)
    return blocks


def build_findings(sch: Path, text: str, rules: dict = None) -> list:
    """把 ERC 报告原文解析 + 套规则库，得到逐条判定。

    单独抽出来是为了让「原理图打点」也能复用同一套判定——那边只需要读
    已有的 .erc.rpt，不必再跑一次 ERC。
    """
    rules = rules if rules is not None else pin_rules.load()
    libs = pin_rules.ref_map(sch)
    findings = []
    for block in parse_report(text):
        pt = block["points"][0] if block["points"] else {}
        lib_id = libs.get(pt.get("ref", ""), "")
        verdict, why, source = pin_rules.classify(
            block["kind"], lib_id, pt.get("pin_name", ""), pt.get("pin_type", ""), rules)
        findings.append({
            "kind": block["kind"],
            "severity": block["severity"],
            "ref": pt.get("ref", ""),
            "pin": pt.get("pin", ""),
            "pin_name": pt.get("pin_name", ""),
            "pin_type": pt.get("pin_type", ""),
            "lib_id": lib_id,
            "x": pt.get("x", 0.0),
            "y": pt.get("y", 0.0),
            "verdict": verdict,
            "why": why,
            "source": source,
        })
    return findings


def analyze(sch: Path) -> dict:
    """跑 ERC、解析、套规则库，返回结构化结果（命令行与网页共用）。"""
    cli = kicad_env.kicad_cli_path()
    if not cli:
        return {"ok": False, "error": "没找到 kicad-cli，无法运行 ERC"}

    report = sch.with_suffix(".erc.rpt")
    before = report.stat().st_mtime if report.exists() else 0.0
    proc = subprocess.run(
        [str(cli), "sch", "erc", "--output", str(report), "--severity-all", str(sch)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        # 用 hidden() 而不是 no_window()：CREATE_NO_WINDOW 会让本服务进程在跑过
        # 几次之后永久失去创建子进程的能力（详见 src/winproc.py 的说明）。
        **winproc.hidden(),
    )
    if not report.exists():
        return {"ok": False, "error": "ERC 没跑起来：%s" % (proc.stderr or proc.stdout)[:400]}

    # 报告没被刷新 = 这次 ERC 根本没跑成。
    # 必须显式拦下来：否则会拿上一次的报告冒充这一次的结果，是比报错更糟的静默失败。
    if report.stat().st_mtime <= before:
        return {
            "ok": False,
            "error": "ERC 没有真正执行（退出码 %s）。这台机器上服务进程跑过几次 PCB 生成后"
                     "就无法再启动子进程，请双击桌面图标重启服务后重试。"
                     % proc.returncode,
        }

    rules = pin_rules.load()
    findings = build_findings(sch, report.read_text(encoding="utf-8", errors="replace"), rules)

    # 按类型聚合（保留首次出现的顺序，必改的排前面）
    grouped = OrderedDict()
    for f in findings:
        grouped.setdefault(f["kind"], []).append(f)

    items = []
    for kind, group in grouped.items():
        c = Counter(f["verdict"] for f in group)
        top = "must_fix" if c["must_fix"] else ("review" if c["review"] else "allowed")
        items.append({
            "kind": kind,
            "count": len(group),
            "must_fix": c["must_fix"],
            "review": c["review"],
            "allowed": c["allowed"],
            "level": LEVEL_TEXT[top],
            "why": group[0]["why"],
        })
    items.sort(key=lambda i: (-i["must_fix"], -i["review"], -i["count"]))

    counts = Counter(f["verdict"] for f in findings)
    total = len(findings)
    level = 2 if counts["must_fix"] else (1 if counts["review"] else 0)
    verdict = {
        0: "没有必改项：剩下的都是环境提示或可悬空的空闲脚。",
        1: "没有必改项，但有 %d 条待确认，逐条看是否设计取舍。" % counts["review"],
        2: "有 %d 条必改项，电路功能会出错。" % counts["must_fix"],
    }[level]

    covered = sum(1 for f in findings if f["source"] in pin_rules.COVERED_SOURCES)
    device = sum(1 for f in findings if f["source"].startswith("symbol"))
    generic = sum(1 for f in findings if f["source"] in ("kind", "virtual"))
    return {
        "ok": True,
        "file": sch.name,
        "total": total,
        "level": level,
        "verdict": verdict,
        "counts": {"must_fix": counts["must_fix"], "review": counts["review"],
                   "allowed": counts["allowed"]},
        "items": items,
        "findings": findings,
        "library": {
            "file": "data/pin_rules.json",
            "version": rules.get("version"),
            "device": device,
            "pin_type": covered - device,
            "generic": generic,
            "fallback": total - covered - generic,
            "ratio": round(covered / total, 3) if total else 1.0,
        },
        "report": report.name,
    }


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print("用法：python scripts/erc_report.py <原理图.kicad_sch> [--json]")
        return 2
    sch = Path(args[0])
    if not sch.is_file():
        print("[FAIL] 找不到文件：%s" % sch)
        return 2

    result = analyze(sch)
    if "--json" in sys.argv:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result.get("level") == 2 else 0

    print("=" * 72)
    print(" ERC 电气规则检查：%s" % sch.name)
    print("=" * 72)

    if not result.get("ok"):
        print("[FAIL] %s" % result.get("error"))
        return 1

    total = result["total"]
    if total == 0:
        print("[ OK ] 没有违规项")
        return 0

    c = result["counts"]
    print("共 %d 条：必改 %d · 待确认 %d · 可悬空 %d" % (total, c["must_fix"], c["review"], c["allowed"]))
    lib = result["library"]
    print("规则库 data/pin_rules.json v%s：器件级判定 %d 条 · 按引脚类型 %d 条 · 按问题类型 %d 条%s"
          % (lib["version"], lib["device"], lib["pin_type"], lib["generic"],
             (" · 未收录 %d 条" % lib["fallback"]) if lib["fallback"] else ""))
    print()

    for label, key in (("必改", "must_fix"), ("待确认", "review")):
        rows = [f for f in result["findings"] if f["verdict"] == key]
        if not rows:
            continue
        print("【%s】%d 条" % (label, len(rows)))
        for f in rows:
            where = ("%s.%s" % (f["ref"], f["pin"])) if f["pin"] else (f["ref"] or "-")
            extra = (" (%s)" % f["pin_name"]) if f["pin_name"] else ""
            print("  %-22s %-10s %s" % (f["kind"], where, extra))
            print("      %s" % f["why"])
        print()

    allowed = [f for f in result["findings"] if f["verdict"] == "allowed"]
    if allowed:
        kinds = Counter(f["kind"] for f in allowed)
        print("【可悬空】%d 条（不需要改）" % len(allowed))
        for kind, n in kinds.most_common():
            print("  %-26s ×%d" % (kind, n))
        print()

    print("完整报告：%s" % result["report"])
    print("结论：%s" % result["verdict"])
    return 1 if result["level"] == 2 else 0


if __name__ == "__main__":
    raise SystemExit(main())
