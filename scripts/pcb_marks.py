"""把 ERC 报告里的问题定位到 PCB 的焊盘坐标上，供网页在版图上打点。

为什么要单独一个脚本：
    ERC 报告里的坐标是**原理图**坐标，PCB 是另一套坐标，两者不能直接换算。
    但报告里带位号和引脚号（如「Symbol U2 引脚 14」），而 PCB 上每个焊盘也有
    位号 + 焊盘号——用这一对做桥，就能把问题点落到真实位置上。

判定和原理图那边共用一套：
    verdict 由 data/pin_rules.json 的规则库给出（必改 / 待确认 / 可悬空），
    这样原理图上标 3 个红点、PCB 上也标 3 个红点，两边不会互相矛盾。

输出（JSON）：
    {"ok": true, "board": "Arduino_Minimal",
     "bbox": {"x0": -0.05, "y0": -0.05, "w": 94.58, "h": 85.07},
     "marks": [{"ref": "U2", "pin": "5", "kind": "pin_not_connected",
                "verdict": "must_fix", "level": "bad", "why": "…",
                "x": 149.86, "y": 132.08, "u": 0.5849, "v": 0.5523}]}
    u/v 是归一化到 0–1 的位置，前端直接用百分比定位，不依赖 SVG 的坐标系。

用法（必须用 KiCad 自带的 Python，因为要 import pcbnew）：
    "D:\\apps\\KiCad\\bin\\python.exe" scripts/pcb_marks.py <board.kicad_pcb> <board.erc.rpt> <out.json>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import erc_report  # noqa: E402

# 这几类跟焊盘位置无关（库表未登记、栅格没对齐），标上去只是噪声
NO_MARK = {"lib_symbol_issues", "endpoint_off_grid"}

LEVEL = {"must_fix": "bad", "review": "warn", "allowed": "info"}
ORDER = {"must_fix": 3, "review": 2, "allowed": 1}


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
        sch = pcb.with_suffix(".kicad_sch")
        findings = erc_report.build_findings(
            sch, rpt.read_text(encoding="utf-8", errors="replace"))
        fps = {fp.GetReference(): fp for fp in board.GetFootprints()}

        # 同一个脚可能被报两次（悬空 + 无驱动），坐标一样，取更严重的那条
        best = {}
        for f in findings:
            if f["kind"] in NO_MARK or not f["pin"]:
                continue
            key = (f["ref"], f["pin"])
            if key not in best or ORDER[f["verdict"]] > ORDER[best[key]["verdict"]]:
                best[key] = f

        for f in best.values():
            fp = fps.get(f["ref"])
            if fp is None:
                missing.append("%s(%s)" % (f["ref"], "位号不存在"))
                continue
            hit = None
            for pad in fp.Pads():
                if str(pad.GetNumber()) == f["pin"]:
                    p = pad.GetPosition()
                    hit = (pcbnew.ToMM(p.x), pcbnew.ToMM(p.y))
                    break
            if hit is None:
                missing.append("%s.%s" % (f["ref"], f["pin"]))
                continue
            x, y = hit
            marks.append({
                "ref": f["ref"], "pin": f["pin"], "pin_name": f["pin_name"],
                "kind": f["kind"], "verdict": f["verdict"],
                "level": LEVEL[f["verdict"]], "why": f["why"],
                "x": round(x, 3), "y": round(y, 3),
                "u": round((x - x0) / w, 5) if w else 0,
                "v": round((y - y0) / h, 5) if h else 0,
            })

    marks.sort(key=lambda m: -ORDER[m["verdict"]])
    out.write_text(json.dumps({
        "ok": True,
        "board": pcb.stem,
        "bbox": {"x0": round(x0, 3), "y0": round(y0, 3),
                 "w": round(w, 3), "h": round(h, 3)},
        "marks": marks,
        "unmapped": missing,
    }, ensure_ascii=False), encoding="utf-8")
    bad = sum(1 for m in marks if m["level"] == "bad")
    print("[ OK ] %d 个问题点落到焊盘上（必改 %d），%d 个没能定位"
          % (len(marks), bad, len(missing)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
