"""把 ERC 的问题点落到原理图 SVG 的坐标上，供网页在原理图上打点。

为什么能直接换算（不像 PCB 那边要靠位号+引脚号做桥）：
    ERC 报告里的 `@(386.08 mm, 118.11 mm)` 是**图纸坐标**，而 `kicad-cli sch
    export svg` 导出的 SVG 的 viewBox 也是同一套图纸坐标（原点在左上角，单位
    毫米）。两者是同一个坐标系，除以画布宽高就是 0–1 的百分比。

    这一点和 PCB 不同：PCB 那边 ERC 坐标属于原理图，必须靠位号+引脚号到
    PCB 上重新查一遍焊盘位置。原理图这边省掉了这一步。

输出（JSON）：
    {"ok": true, "file": "Board.kicad_sch",
     "page": {"w": 594.0, "h": 419.99},
     "marks": [{"ref":"U2","pin":"5","pin_name":"UD+","kind":"pin_not_connected",
                "verdict":"must_fix","level":"bad","why":"…","x":149.86,"y":132.08,
                "u":0.2523,"v":0.3146}]}

用法：
    python scripts/sch_marks.py out/auto/Board.kicad_sch out/.preview/sch/Board.svg out/marks.json
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import erc_report  # noqa: E402

# 这几类不打点：它们指向的是"整个符号"而不是某个脚，标上去只是噪声
NO_MARK = {"lib_symbol_issues", "endpoint_off_grid"}

LEVEL = {"must_fix": "bad", "review": "warn", "allowed": "info"}


def page_size(svg_path: Path):
    """从 SVG 的 viewBox 读画布尺寸（毫米）。"""
    text = svg_path.read_text(encoding="utf-8", errors="replace")[:2000]
    m = re.search(r'viewBox="([-\d.\s]+)"', text)
    if not m:
        return None
    nums = [float(x) for x in m.group(1).split()]
    if len(nums) != 4 or nums[2] <= 0 or nums[3] <= 0:
        return None
    return nums[2], nums[3]


def build(sch: Path, svg: Path) -> dict:
    rpt = sch.with_suffix(".erc.rpt")
    if not rpt.is_file():
        return {"ok": False, "marks": [], "reason": "还没有 ERC 报告，先点一下电气检查"}
    size = page_size(svg)
    if size is None:
        return {"ok": False, "marks": [], "reason": "原理图 SVG 还没导出好"}
    w, h = size

    findings = erc_report.build_findings(
        sch, rpt.read_text(encoding="utf-8", errors="replace"))

    # 同一个脚可能被报两次（pin_not_connected + pin_not_driven），
    # 坐标完全一样，叠在一起只会让计数虚高，按「取更严重的那条」合并。
    order = {"must_fix": 3, "review": 2, "allowed": 1}
    best = {}
    for f in findings:
        if f["kind"] in NO_MARK or (not f["x"] and not f["y"]):
            continue
        key = (f["ref"], f["pin"] or f["kind"])
        old = best.get(key)
        if old is None or order[f["verdict"]] > order[old["verdict"]]:
            best[key] = f

    marks = []
    for f in best.values():
        marks.append({
            "ref": f["ref"], "pin": f["pin"], "pin_name": f["pin_name"],
            "kind": f["kind"], "verdict": f["verdict"], "level": LEVEL[f["verdict"]],
            "why": f["why"], "x": round(f["x"], 3), "y": round(f["y"], 3),
            "u": round(f["x"] / w, 5), "v": round(f["y"] / h, 5),
        })
    marks.sort(key=lambda m: -order[m["verdict"]])
    return {"ok": True, "file": sch.name, "page": {"w": round(w, 3), "h": round(h, 3)},
            "marks": marks}


def main() -> int:
    if len(sys.argv) < 4:
        print("用法：python scripts/sch_marks.py <原理图.kicad_sch> <导出的.svg> <out.json>")
        return 2
    sch, svg, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    if not sch.is_file():
        print("[FAIL] 找不到原理图：%s" % sch)
        return 2
    if not svg.is_file():
        print("[FAIL] 找不到 SVG：%s" % svg)
        return 2
    data = build(sch, svg)
    out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if not data.get("ok"):
        print("[SKIP] %s" % data.get("reason"))
        return 0
    bad = sum(1 for m in data["marks"] if m["level"] == "bad")
    warn = sum(1 for m in data["marks"] if m["level"] == "warn")
    print("[ OK ] %d 个问题点落到原理图上（必改 %d / 待确认 %d），画布 %.1f × %.1f mm"
          % (len(data["marks"]), bad, warn, data["page"]["w"], data["page"]["h"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
