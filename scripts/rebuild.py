# -*- coding: utf-8 -*-
"""从连接关系 JSON 重建全部产物：原理图 → PDF → 对账 → PCB → DRC。

为什么需要它：改参数只改了 netlist，不需要重新调模型（省时间省钱），但
原理图和 PCB 都必须跟着更新。原来 `scripts/revise.py` 只重生成原理图，
PCB 会停在旧版本 —— 用户改完 C1，板上还是旧电路，这种不一致最难发现。

用法：
    python scripts/rebuild.py out/auto/555_Blinker_netlist.json

输出与 auto_run 的第 4–6 步格式一致，前端可以直接复用进度条。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from src import kicad_env, netlist_check, sch_writer, winproc  # noqa: E402


def sync_bom_and_report(out_dir: Path, board: str, data: dict,
                        errors: list, warnings: list) -> None:
    """把 BOM 表和设计报告里的元件值刷新成新值。

    改参数只动了网表，BOM CSV 和 report.md 里还是旧值 —— 三份文件互相矛盾时，
    评审的人只会觉得"这工具不可信"。这里按位号把新值写回去，用途/数量沿用原表
    （网表里没有这两个字段，丢了就补不回来了）。
    """
    bom_path = out_dir / ("%s_bom.csv" % board)
    purpose, quantity = {}, {}
    if bom_path.exists():
        try:
            with bom_path.open(encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    ref = row.get("ref", "")
                    purpose[ref] = row.get("purpose", "")
                    quantity[ref] = row.get("quantity", "1")
        except Exception:  # noqa: BLE001
            pass

    rows = []
    for c in data.get("components", []):
        ref = c.get("ref", "")
        rows.append({
            "ref": ref,
            "value": c.get("value", ""),
            "footprint": c.get("footprint", ""),
            "quantity": quantity.get(ref, 1),
            "purpose": purpose.get(ref, ""),
        })

    with bom_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["ref", "value", "footprint", "quantity", "purpose"])
        for r in rows:
            writer.writerow([r["ref"], r["value"], r["footprint"],
                             r["quantity"], r["purpose"]])
    print("  [ OK ] %s" % bom_path.name)

    report_path = out_dir / ("%s_report.md" % board)
    requirement = ""
    if report_path.exists():
        for line in report_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("- 需求原文："):
                requirement = line.split("：", 1)[1].strip()
                break
    try:
        import mvp  # 复用同一份报告模板，避免两处格式各写一遍

        text = mvp.build_report(
            requirement,
            {"components": rows},
            {"netlist": data, "errors": errors, "warnings": warnings},
        )
        report_path.write_text(text, encoding="utf-8")
        print("  [ OK ] %s" % report_path.name)
    except Exception as exc:  # noqa: BLE001
        print("  [WARN] 报告没更新：%s" % exc)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    parser = argparse.ArgumentParser(description="从连接关系 JSON 重建原理图与 PCB")
    parser.add_argument("netlist", help="连接关系 JSON")
    parser.add_argument("--out", default="", help="产物目录（默认与 JSON 同目录）")
    args = parser.parse_args()

    net_path = Path(args.netlist)
    if not net_path.exists():
        print("[FAIL] 文件不存在：%s" % net_path)
        return 2
    out_dir = Path(args.out) if args.out else net_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    data = json.loads(net_path.read_text(encoding="utf-8"))
    board = (data.get("board") or {}).get("name", "board")
    cli = kicad_env.kicad_cli_path()

    errors, warnings = netlist_check.validate(data)
    if errors:
        print("结构校验：%d 个错误" % len(errors))
        for e in errors[:6]:
            print("  [FAIL] %s" % e)
        print("  仍然继续出图，但这份网表本身有问题。")
    else:
        print("结构校验：[ OK ] 合法（%d 个警告）" % len(warnings))

    # ---------- BOM 与报告 ----------
    print()
    print("同步 BOM 与设计报告 ……")
    sync_bom_and_report(out_dir, board, data, errors, warnings)

    # ---------- 原理图 ----------
    print()
    print("[4/6] 生成原理图 ……")
    sch_path = out_dir / ("%s.kicad_sch" % board)
    try:
        for w in sch_writer.netlist_to_file(data, sch_path, project_name="pcb-agent"):
            print("  [WARN] %s" % w)
        print("  [ OK ] %s" % sch_path.name)
    except Exception as exc:  # noqa: BLE001
        print("  [FAIL] %s" % exc)
        return 1

    if cli:
        pdf = out_dir / ("%s.pdf" % board)
        subprocess.run(
            [str(cli), "sch", "export", "pdf", "--output", str(pdf), str(sch_path)],
            capture_output=True,
            **winproc.no_window(),
        )
        if pdf.exists():
            print("  [ OK ] %s" % pdf.name)

    # ---------- 对账 ----------
    print()
    print("[5/6] 对账 ……")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "verify_sch.py"), str(net_path), str(sch_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        **winproc.no_window(),
    )
    if proc.stdout:
        print(proc.stdout.rstrip())

    # ---------- PCB ----------
    print()
    print("[6/6] 生成 PCB ……")
    kpy = kicad_env.bundled_python()
    pcb_path = out_dir / ("%s.kicad_pcb" % board)
    if not (kpy and cli):
        print("  [WARN] 找不到 KiCad 自带的 python，跳过 PCB")
        return 0

    proc = subprocess.run(
        [str(kpy), str(ROOT / "scripts" / "netlist_to_pcb.py"), str(net_path), str(pcb_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        **winproc.no_window(),
    )
    if not pcb_path.exists():
        print("  [FAIL] PCB 没生成")
        print((proc.stdout or "")[-800:])
        return 1
    print("  [ OK ] %s" % pcb_path.name)

    drc = subprocess.run(
        [str(cli), "pcb", "drc", "--output", str(out_dir / ("%s_drc.rpt" % board)), str(pcb_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **winproc.no_window(),
    )
    m = re.search(r"发现 (\d+) 条违规项", drc.stdout or "")
    u = re.search(r"发现 (\d+) 个未连接", drc.stdout or "")
    if m:
        n = int(m.group(1))
        tag = "OK" if n == 0 else "WARN"
        print("  [%s ] DRC 违规 %d 条，未连接 %s 个"
              % (tag.rjust(4), n, u.group(1) if u else "?"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
