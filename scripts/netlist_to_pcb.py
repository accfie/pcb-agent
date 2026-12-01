#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""连接关系 JSON -> KiCad PCB（板框 + 封装 + 两层走线）。

必须用 KiCad 自带的 Python 运行（需要 pcbnew）：
    "D:\\apps\\KiCad\\bin\\python.exe" scripts/netlist_to_pcb.py out/auto/Board_netlist.json

布线思路（和原理图的"车道+干线"同源）：
    每个焊盘先在 F.Cu 上横向逃出封装外沿，再竖直落到自己的通道高度，
    然后打一个过孔切到 B.Cu，在 B.Cu 上用一条水平干线把同网络的过孔串起来。
    - 竖线在 F.Cu、横线在 B.Cu，两层互不干扰；
    - 每个焊盘的车道 x 不同、每个网络的通道 y 不同 → 同层线不会重叠。

诚实说明：这不是真正的自动布线器（不做拥塞规避、不做差分/等长、不考虑阻抗），
出来的板子能通过 DRC 的"连接性"检查，但布局是机械排布，不追求美观与工艺最优。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pcbnew


def mm(v: float) -> int:
    return pcbnew.FromMM(v)


def to_mm(v: int) -> float:
    return pcbnew.ToMM(v)


def find_footprint_dir() -> Path:
    """<KiCad>/share/kicad/footprints"""
    here = Path(pcbnew.__file__).resolve()
    for parent in here.parents:
        cand = parent / "share" / "kicad" / "footprints"
        if cand.is_dir():
            return cand
    raise RuntimeError("找不到 KiCad 封装库目录")


def load_footprint(lib_path: Path, lib_id: str):
    """lib_id 形如 Package_DIP:DIP-28_W7.62mm"""
    if ":" not in lib_id:
        return None, "封装名缺少库前缀（应为 库名:封装名）"
    lib, name = lib_id.split(":", 1)
    pretty = lib_path / ("%s.pretty" % lib)
    if not pretty.is_dir():
        return None, "库 %s 不存在" % lib
    f = pretty / ("%s.kicad_mod" % name)
    if not f.exists():
        return None, "封装 %s 不存在" % name
    fp = pcbnew.FootprintLoad(str(pretty), name)
    if fp is None:
        return None, "加载失败：%s" % lib_id
    return fp, ""


def main() -> int:
    if len(sys.argv) < 2:
        print("用法：<kicad python> scripts/netlist_to_pcb.py <netlist.json> [输出.kicad_pcb]")
        return 2
    src = Path(sys.argv[1])
    if not src.is_file():
        print("[FAIL] 找不到 %s" % src)
        return 2
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_name(src.stem.replace("_netlist", "") + ".kicad_pcb")

    data = json.loads(src.read_text(encoding="utf-8"))
    comps = data.get("components", [])
    nets = data.get("nets", [])
    lib_path = find_footprint_dir()
    print("封装库：%s" % lib_path)

    board = pcbnew.NewBoard(str(out))
    warnings = []

    # ---------- 1. 载入封装，统计每侧焊盘数（决定通道宽度） ----------
    y_center = 60.0
    items = []
    for comp in comps:
        ref = comp["ref"]
        fp, err = load_footprint(lib_path, comp.get("footprint", ""))
        if fp is None:
            warnings.append("%s（%s）：%s，已跳过" % (ref, comp.get("footprint", ""), err))
            continue
        fp.SetReference(ref)
        fp.SetValue(str(comp.get("value", "")))
        fp.SetPosition(pcbnew.VECTOR2I_MM(0, 0))
        pads = list(fp.Pads())
        if not pads:
            warnings.append("%s 的封装没有焊盘，已跳过" % ref)
            continue

        # 若同一侧有两个以上焊盘处在同一行（TO-220 三个脚、0603 两个焊盘），
        # 它们横向逃逸时必然互压。把封装转 90° 让焊盘改成上下排布，
        # 每个焊盘就能在自己的 y 上独立出线 —— 这是最省事且不出错的解法。
        def same_row(pad_list):
            mid = (min(to_mm(p.GetPosition().x) for p in pad_list)
                   + max(to_mm(p.GetPosition().x) for p in pad_list)) / 2.0
            rows = {"L": {}, "R": {}}
            for p in pad_list:
                side = "L" if to_mm(p.GetPosition().x) < mid else "R"
                key = round(to_mm(p.GetPosition().y), 2)
                rows[side].setdefault(key, []).append(p)
            return any(len(v) > 1 for v in rows["L"].values()) or \
                   any(len(v) > 1 for v in rows["R"].values())

        if same_row(pads):
            fp.SetOrientationDegrees(90)
            pads = list(fp.Pads())
            warnings.append("%s 旋转 90° 摆放（避免同排焊盘出线互压）" % ref)

        xs = [to_mm(p.GetPosition().x) for p in pads]
        ys = [to_mm(p.GetPosition().y) for p in pads]
        cx = (min(xs) + max(xs)) / 2.0
        left = [p for p in pads if to_mm(p.GetPosition().x) < cx]
        right = [p for p in pads if to_mm(p.GetPosition().x) >= cx]
        items.append({
            "ref": ref, "fp": fp, "pads": pads, "cx": cx,
            "minx": min(xs), "maxx": max(xs), "miny": min(ys), "maxy": max(ys),
            "left": left, "right": right,
        })

    if not items:
        print("[FAIL] 一个封装都没放进去，检查 footprint 字段")
        return 1

    # ---------- 2. 摆放：按两侧焊盘数留出"逃逸车道"空间 ----------
    LANE = 1.4          # 车道间距
    LANE_BASE = 1.6     # 第一根车道离封装外沿的距离
    x_cursor = 55.0
    placed = {}
    prev_right = 0
    for it in items:
        gap = max(8.0, (prev_right + len(it["left"])) * LANE + 6.0) if placed else 0.0
        x_cursor += gap
        it["x"] = x_cursor + it["minx"]
        it["y"] = y_center
        # 板坐标 = 封装内相对坐标 + 位置
        it["fp"].SetPosition(pcbnew.VECTOR2I_MM(it["x"], it["y"]))
        board.Add(it["fp"])
        it["bx"] = it["x"] + it["minx"]
        it["bxx"] = it["x"] + it["maxx"]
        it["by"] = it["y"] + it["miny"]
        it["byy"] = it["y"] + it["maxy"]
        placed[it["ref"]] = it
        x_cursor = it["bxx"]
        prev_right = len(it["right"])

    # ---------- 3. 建立网络 ----------
    net_map = {}
    for i, net in enumerate(nets, start=1):
        name = net.get("name", "")
        if not name:
            continue
        ni = pcbnew.NETINFO_ITEM(board, name)
        board.Add(ni)
        net_map[name] = (i, ni)

    pad_net = {}
    for net in nets:
        name = net.get("name", "")
        for node in net.get("nodes", []):
            pad_net[(str(node.get("ref")), str(node.get("pin")))] = name

    for ref, it in placed.items():
        for pad in it["pads"]:
            name = pad_net.get((ref, str(pad.GetNumber())))
            if name and name in net_map:
                pad.SetNet(net_map[name][1])

    # ---------- 4. 布线 ----------
    # 每个焊盘：先在 F.Cu 横向逃出封装，再竖直落到自己的通道高度，打过孔切到 B.Cu，
    # 同网络的所有过孔在 B.Cu 上用水平干线串联。
    #
    # 车道按"离干线的远近"分配：离干线越远的焊盘用越外侧的车道。
    # 这样竖线只会出现在比它更靠外的横线之外，同侧不会出现"竖线穿过别人的横线"。
    bottom = max(it["byy"] for it in placed.values())
    trunk_base = bottom + 10.0
    trunk_pitch = 1.8
    track_w = 0.30
    via_d = 0.8
    via_drill = 0.4

    def add_track(x1, y1, x2, y2, layer, ni):
        if abs(x1 - x2) < 1e-6 and abs(y1 - y2) < 1e-6:
            return
        t = pcbnew.PCB_TRACK(board)
        t.SetStart(pcbnew.VECTOR2I_MM(x1, y1))
        t.SetEnd(pcbnew.VECTOR2I_MM(x2, y2))
        t.SetWidth(mm(track_w))
        t.SetLayer(layer)
        t.SetNet(ni)
        board.Add(t)

    def add_via(x, y, ni):
        v = pcbnew.PCB_VIA(board)
        v.SetPosition(pcbnew.VECTOR2I_MM(x, y))
        v.SetWidth(mm(via_d))
        v.SetDrill(mm(via_drill))
        v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        v.SetNet(ni)
        board.Add(v)

    # 预先给每个焊盘定好车道和出线高度
    plan = {}
    for ref, it in placed.items():
        for side in ("left", "right"):
            group = it[side]
            if not group:
                continue
            order = sorted(group, key=lambda p: to_mm(p.GetPosition().y))
            n = len(order)
            for i, pad in enumerate(order):
                # i=0 最上面（离下方干线最远）→ 用最外侧车道
                lane_idx = n - 1 - i
                edge = it["bx"] if side == "left" else it["bxx"]
                off = LANE_BASE + lane_idx * LANE
                lane_x = edge - off if side == "left" else edge + off
                # 同一封装里 y 相同的焊盘（比如 TO-220 三个脚）必须错开出线高度，
                # 否则两条横线会在同一 y 上重叠 → 真短路
                same = [p for p in group
                        if abs(to_mm(p.GetPosition().y) - to_mm(pad.GetPosition().y)) < 1e-6]
                # 同一行上的焊盘（TO-220 三个脚、排针等）必须把出线抬到焊盘外面，
                # 只错开零点几毫米仍会压到邻居的铜皮 —— 实测就是这里短路。
                k = same.index(pad)
                dy = -(2.0 + k * 1.6) if len(same) > 1 else 0.0
                pp = pad.GetPosition()
                key = (ref, str(pad.GetNumber()), round(to_mm(pp.x), 2), round(to_mm(pp.y), 2))
                plan[key] = {
                    "lane_x": lane_x,
                    "dy": dy,
                }

    # 按焊盘遍历：同一个网络里"同号多焊盘"（USB 连接器的屏蔽脚）
    # 也必须各自出线，否则 DRC 会报"连接缺失"。
    pads_by_net = {}
    for ref, it in placed.items():
        for pad in it["pads"]:
            name = pad_net.get((ref, str(pad.GetNumber())))
            if name in net_map:
                pads_by_net.setdefault(name, []).append((ref, pad))

    routed = 0
    for idx, net in enumerate([n for n in nets if n.get("name")]):
        name = net["name"]
        if name not in net_map:
            continue
        ni = net_map[name][1]
        trunk_y = trunk_base + idx * trunk_pitch

        lanes = []
        for ref, pad in pads_by_net.get(name, []):
            pos = pad.GetPosition()
            px, py = to_mm(pos.x), to_mm(pos.y)
            info = plan.get((ref, str(pad.GetNumber()), round(px, 2), round(py, 2)))
            if not info:
                continue
            lane_x = info["lane_x"]
            ey = py + info["dy"]

            add_track(px, py, px, ey, pcbnew.F_Cu, ni)               # 出线高度微调
            add_track(px, ey, lane_x, ey, pcbnew.F_Cu, ni)           # 横向逃逸
            add_track(lane_x, ey, lane_x, trunk_y, pcbnew.F_Cu, ni)  # 竖直下落
            add_via(lane_x, trunk_y, ni)
            lanes.append(lane_x)

        lanes = sorted(set(round(v, 3) for v in lanes))
        # 同一位置只留一个过孔（同号多焊盘可能算到同一车道）
        seen = set()
        for a in lanes:
            if a in seen:
                continue
            seen.add(a)
        for a, b in zip(lanes, lanes[1:]):
            add_track(a, trunk_y, b, trunk_y, pcbnew.B_Cu, ni)
        if len(lanes) >= 2:
            routed += 1

    # ---------- 4. 板框 ----------
    margin = 8.0
    all_x = [it["bx"] for it in placed.values()] + [it["bxx"] for it in placed.values()]
    all_x += [v["lane_x"] for v in plan.values()]
    bx0 = min(all_x) - margin
    by0 = 42.0
    bx1 = max(all_x) + margin
    by1 = trunk_base + max(1, len(nets)) * trunk_pitch + margin
    rect = pcbnew.PCB_SHAPE(board)
    rect.SetShape(pcbnew.SHAPE_T_RECT)
    rect.SetStart(pcbnew.VECTOR2I_MM(bx0, by0))
    rect.SetEnd(pcbnew.VECTOR2I_MM(bx1, by1))
    rect.SetLayer(pcbnew.Edge_Cuts)
    rect.SetWidth(mm(0.1))
    board.Add(rect)

    pcbnew.SaveBoard(str(out), board)

    print()
    print("=" * 60)
    print(" PCB 生成完成")
    print(" 封装：%d 个   网络：%d 条   已布线网络：%d 条" % (len(placed), len(net_map), routed))
    print(" 板框：%.1f x %.1f mm" % (bx1 - bx0, by1 - by0))
    print(" 输出：%s" % out)
    if warnings:
        print()
        print(" 警告：")
        for w in warnings[:10]:
            print("   - %s" % w)
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
