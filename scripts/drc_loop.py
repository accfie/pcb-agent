"""DRC 闭环：跑 DRC → 读报告 → 按违规类型调参数重出 PCB → 再检查。

课程进阶挑战里的「DRC 检查闭环」要求：让 Agent 自动运行设计规则检查，读错误报告、
改设计、再检查，直到通过。这个脚本就是那个循环，最多 4 轮。

与 netlist_to_pcb.py 的分工：
    它负责「按给定参数画一块板」，本脚本负责「画完判、判完改、改完再画」。

参数阶梯（每轮放宽一档，全部是真实可制造的板厂能力范围）：
    0.05 → 0.10 → 0.15 → 0.20 mm 间距；线宽同步从 0.25 收到 0.20

压测模式 --stress：
    第 1 轮故意用「画的时候按 0.05 画、评审按 0.15 判」这种真实会出事的组合，
    逼出违规，用来验证闭环真的会读报告并修回来。不加这个参数时，默认参数一轮就过。

用法：
    <kicad python> scripts/drc_loop.py out/auto/555_Blinker_netlist.json
    <kicad python> scripts/drc_loop.py out/auto/555_Blinker_netlist.json --stress
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import kicad_env, winproc  # noqa: E402

# 每轮：(画的时候用的间距, 画的时候用的线宽)
LADDER = [(0.05, 0.25), (0.10, 0.22), (0.15, 0.20), (0.20, 0.20)]
RULE_CLEARANCE = 0.15          # 评审规则：板厂常规能力，全轮不变
RULE_TRACK = 0.20

VIOL_RE = re.compile(r"Found\s+(\d+)\s+DRC violations")
UNCONN_RE = re.compile(r"Found\s+(\d+)\s+unconnected pads")


def build(netlist: Path, out_pcb: Path, clear: float, track: float) -> int:
    """按给定参数重画一块板。返回退出码。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PCB_CLEARANCE"] = str(clear)
    env["PCB_TRACK_W"] = str(track)
    env["PCB_RULE_CLEARANCE"] = str(RULE_CLEARANCE)
    env["PCB_RULE_TRACK_W"] = str(RULE_TRACK)
    kpy = kicad_env.bundled_python()
    if not kpy:
        print("[FAIL] 找不到 KiCad 自带 Python（需要 pcbnew）")
        return 2
    proc = subprocess.run(
        [str(kpy), str(ROOT / "scripts" / "netlist_to_pcb.py"), str(netlist), str(out_pcb)],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, **winproc.no_window(),
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        for line in tail:
            print("    " + line)
    return proc.returncode


def run_drc(pcb: Path, report: Path) -> tuple:
    """跑 DRC，返回 (违规条数, 未连接数)。报告缺失时返回 (-1, -1)。"""
    cli = kicad_env.kicad_cli_path()
    if not cli:
        return -1, -1
    if report.exists():
        report.unlink()
    subprocess.run(
        [str(cli), "pcb", "drc", "--output", str(report), str(pcb)],
        capture_output=True, **winproc.no_window(),
    )
    if not report.exists():
        return -1, -1
    text = report.read_text(encoding="utf-8", errors="replace")
    v = VIOL_RE.search(text)
    u = UNCONN_RE.search(text)
    return (int(v.group(1)) if v else -1), (int(u.group(1)) if u else -1)


def main() -> int:
    ap = argparse.ArgumentParser(description="DRC 闭环：判 → 改 → 再判")
    ap.add_argument("netlist", help="连接关系 JSON")
    ap.add_argument("--stress", action="store_true",
                    help="第 1 轮故意用过紧的间距，逼出违规来验证闭环")
    ap.add_argument("--rounds", type=int, default=len(LADDER), help="最多几轮")
    args = ap.parse_args()

    netlist = Path(args.netlist).resolve()
    if not netlist.is_file():
        print("[FAIL] 找不到 %s" % netlist)
        return 2

    board = netlist.stem.replace("_netlist", "")
    out_pcb = netlist.with_name(board + ".kicad_pcb")
    report = netlist.with_name(board + "_drc_loop.rpt")

    start = 0 if args.stress else len(LADDER) - 2   # 不加压测就从「刚好合规」那档开始
    rounds = LADDER[start:start + args.rounds]

    print("=" * 66)
    print(" DRC 闭环 · %s" % board)
    print(" 评审规则：间距 %.2f mm / 线宽 %.2f mm（全轮不变）"
          % (RULE_CLEARANCE, RULE_TRACK))
    print("=" * 66)

    history = []
    passed = False
    for i, (clear, track) in enumerate(rounds, start=1):
        print("\n第 %d 轮：间距 %.2f / 线宽 %.2f" % (i, clear, track))
        rc = build(netlist, out_pcb, clear, track)
        if rc != 0:
            print("  [FAIL] 出板失败，退出码 %d" % rc)
            history.append((i, clear, track, -1, -1, "出板失败"))
            break
        v, u = run_drc(out_pcb, report)
        if v < 0:
            print("  [FAIL] 没读到 DRC 报告")
            history.append((i, clear, track, -1, -1, "无报告"))
            break
        ok = (v == 0 and u == 0)
        print("  DRC：%d 条违规，%d 个未连接  %s" % (v, u, "[ OK ] 通过" if ok else "[ .. ] 不通过"))
        history.append((i, clear, track, v, u, "通过" if ok else "不通过"))
        if ok:
            passed = True
            break
        if i < len(rounds):
            print("  → 按报告放宽间距与线宽，重画")

    print("\n" + "-" * 66)
    print(" 轮次   间距    线宽    违规   未连接   结论")
    for i, clear, track, v, u, verdict in history:
        print("  %-4d  %-6.2f  %-6.2f  %-5s  %-7s  %s"
              % (i, clear, track, v if v >= 0 else "?", u if u >= 0 else "?", verdict))
    print("-" * 66)

    if passed:
        print(" 闭环在第 %d 轮收敛：%s" % (history[-1][0], out_pcb.name))
        print(" 报告：%s" % report.name)
        return 0
    print(" 未能在 %d 轮内收敛，需要人工看报告" % len(rounds))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
