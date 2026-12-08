"""把 ERC 报告里的问题定位到 PCB 的焊盘坐标上，供网页在版图上打点。

为什么要单独一个脚本：
    ERC 报告里的坐标是**原理图**坐标，PCB 是另一套坐标，两者不能直接换算。
    但报告里带位号和引脚号（如「Symbol U2 引脚 14」），而 PCB 上每个焊盘也有
    位号 + 焊盘号——用这一对做桥，就能把问题点落到真实位置上。

输出（JSON）：
    {"ok": true, "board": "Arduino_Minimal",
     "bbox": {"x0": -0.05, "y0": -0.05, "w": 94.58, "h": 85.07},
     "marks": [{"ref": "U2", "pin": "14", "kind": "pin_not_connected",
                "level": "bad", "x": 149.86, "y": 132.08,
                "u": 0.5849, "v": 0.5523}]}
    u/v 是归一化到 0–1 的位置，前端直接用百分比定位，不依赖 SVG 的坐标系。

用法（必须用 KiCad 自带的 Python）：
    "D:\\apps\\KiCad\\bin\\python.exe" scripts/pcb_marks.py <board.kicad_pcb> <board.erc.rpt> <out.json>
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

# 只标这三类：其余（库表未登记、栅格没对齐）跟焊盘位置无关，标上去是噪声
KIND_LEVEL = {
    "pin_not_connected": "bad",      # 引脚悬空，可能要补线
    "pin_not_driven": "warn",        # 输入脚没有驱动源
    "pin_to_pin": "info",            # 两脚互连，无源晶振属正常
}

# 「Symbol U2 引脚 14 [~{RTS}, 输出, 图线]」
PIN_RE = re.compile(r"Symbol\s+(\S+)\s+引脚\s+(\S+)")
KIND_RE = re.compile(r"^\[([a-z_]+)\]:")


def parse_erc(text: str) -> list:
    """从 ERC 报告里抽出 (类型, 位号, 引脚号)。"""
    out = []
    kind = ""
    for line in text.splitlines():
        m = KIND_RE.match(line.strip())
        if m:
            kind = m.group(1)
            continue
        if kind not in KIND_LEVEL:
            continue
        m = PIN_RE.search(line)
        if m:
            out.append((kind, m.group(1), m.group(2)))
            kind = ""          # 一条消息只取第一个引脚
    return out


def main() -> int:
    if len(sys.argv) < 4:
        print("用法：<kicad python> scripts/pcb_marks.py <pcb> <erc.rpt> <out.json>")
        return 2
    pcb, rpt, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    if not pcb.is_file():
        print("[FAIL] 找不到 PCB：%s" % pcb)
        return 2

    try:
        import pcbnew  # type: ignore
    except ImportError:
        print("[FAIL] 当前解释器没有 pcbnew，请用 KiCad 自带的 Python 运行")
        return 2

    board = pcbnew.LoadBoard(str(pcb))
    box = board.GetBoardEdgesBoundingBox()
    x0 = pcbnew.ToMM(box.GetX())
    y0 = pcbnew.ToMM(box.GetY())
    w = pcbnew.ToMM(box.GetWidth())
    h = pcbnew.ToMM(box.GetHeight())

    marks = []
    missing = []
    if rpt.is_file():
        wanted = parse_erc(rpt.read_text(encoding="utf-8", errors="replace"))
        fps = {fp.GetReference(): fp for fp in board.GetFootprints()}
        for kind, ref, pin in wanted:
            fp = fps.get(ref)
            if fp is None:
                missing.append("%s(%s)" % (ref, "位号不存在"))
                continue
            hit = None
            for pad in fp.Pads():
                if str(pad.GetNumber()) == pin:
                    p = pad.GetPosition()
                    hit = (pcbnew.ToMM(p.x), pcbnew.ToMM(p.y))
                    break
            if hit is None:
                missing.append("%s.%s" % (ref, pin))
                continue
            x, y = hit
            marks.append({
                "ref": ref, "pin": pin, "kind": kind,
                "level": KIND_LEVEL[kind],
                "x": round(x, 3), "y": round(y, 3),
                "u": round((x - x0) / w, 5) if w else 0,
                "v": round((y - y0) / h, 5) if h else 0,
            })

    out.write_text(json.dumps({
        "ok": True,
        "board": pcb.stem,
        "bbox": {"x0": round(x0, 3), "y0": round(y0, 3),
                 "w": round(w, 3), "h": round(h, 3)},
        "marks": marks,
        "unmapped": missing,
    }, ensure_ascii=False), encoding="utf-8")
    print("[ OK ] %d 个问题点落到焊盘上（%d 个没能定位）" % (len(marks), len(missing)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
