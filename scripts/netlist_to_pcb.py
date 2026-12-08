#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""连接关系 JSON -> KiCad PCB（聚类摆放 + 两层迷宫布线 + GND 铺铜）。

必须用 KiCad 自带的 Python 运行（需要 pcbnew）：
    "D:\\apps\\KiCad\\bin\\python.exe" scripts/netlist_to_pcb.py out/auto/Board_netlist.json

与第一版的区别：第一版把元件排成一行、所有网络往下方一根干线上汇，
板子会被拉成 300 mm 长条。这一版：
    1. 按连接度聚类摆放（`src/pcb_layout.py`）——相关元件放一起，板子接近方形；
    2. 用网格 A* 自己找路（`src/pcb_router.py`）——横竖走线、自动打过孔换层；
    3. GND 用双层铺铜连通，不再走线，顺便起到屏蔽与回流作用。

诚实说明：这不是工业级布线器（不做阻抗、等长、差分、拥塞优化、不铺信号层大面积铜），
布局是"簇 + 货架"的工程近似，能过 DRC 的连接性与间距检查，但不保证工艺最优。
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import pcbnew

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import pcb_layout, pcb_router  # noqa: E402


# ---------------- 基础 ----------------
def mm(v: float) -> int:
    return pcbnew.FromMM(v)


def to_mm(v: int) -> float:
    return pcbnew.ToMM(v)


def find_footprint_dir() -> Path:
    here = Path(pcbnew.__file__).resolve()
    for parent in here.parents:
        cand = parent / "share" / "kicad" / "footprints"
        if cand.is_dir():
            return cand
    raise RuntimeError("找不到 KiCad 封装库目录")


def load_footprint(lib_path: Path, lib_id: str):
    if ":" not in lib_id:
        return None, "封装名缺少库前缀（应为 库名:封装名）"
    lib, name = lib_id.split(":", 1)
    pretty = lib_path / ("%s.pretty" % lib)
    if not pretty.is_dir():
        return None, "库 %s 不存在" % lib
    if not (pretty / ("%s.kicad_mod" % name)).exists():
        return None, "封装 %s 不存在" % name
    fp = pcbnew.FootprintLoad(str(pretty), name)
    if fp is None:
        return None, "加载失败：%s" % lib_id
    return fp, ""


def pad_layers(pad):
    """返回焊盘所在的铜层编号（与 pcb_router 的 0=F.Cu / 1=B.Cu 对应）。"""
    if pad.GetAttribute() == pcbnew.PAD_ATTRIB_PTH:
        return (0, 1)
    return (0,) if pad.IsOnLayer(pcbnew.F_Cu) else (1,)


def same_row(pad_list):
    """同一侧是否有两个以上**通孔**焊盘处在同一行（TO-220 三脚这类）。

    只对通孔器件生效。贴片焊盘（USB 座的 5 个 0.8 mm 脚）旋转 90° 之后，
    5 根线只能从左右两个方向挤出去，出口反而更窄 —— 实测 USB 的 D- 因此
    永远布不通；不旋转时它们上下两侧均匀逃逸，通道宽度是够的。
    """
    pth = [p for p in pad_list if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH]
    if len(pth) < 2:
        return False
    mid = (min(to_mm(p.GetPosition().x) for p in pth)
           + max(to_mm(p.GetPosition().x) for p in pth)) / 2.0
    rows = {"L": defaultdict(int), "R": defaultdict(int)}
    for p in pth:
        side = "L" if to_mm(p.GetPosition().x) < mid else "R"
        rows[side][round(to_mm(p.GetPosition().y), 2)] += 1
    return any(v > 1 for v in rows["L"].values()) or any(v > 1 for v in rows["R"].values())


def write_project(out: Path, track_w: float, clear: float, via_d: float, via_drill: float) -> None:
    """写一份同名 .kicad_pro：kicad-cli 的 DRC 会读它来判定间距与线宽。

    没有这个文件，DRC 用 KiCad 内置默认值（0.25/0.2），跟生成时用的规则不一致，
    检查结果就不可信了。
    """
    pro = {
        "board": {
            "design_settings": {
                "rules": {
                    "min_clearance": clear,
                    "min_track_width": track_w,
                    "min_via_diameter": via_d,
                    "min_via_annular_width": round((via_d - via_drill) / 2.0, 3),
                    "min_through_hole_diameter": via_drill,
                }
            }
        },
        "meta": {"filename": out.with_suffix(".kicad_pro").name, "version": 1},
        "net_settings": {
            "classes": [
                {
                    "name": "Default",
                    "clearance": clear,
                    "track_width": track_w,
                    "via_diameter": via_d,
                    "via_drill": via_drill,
                    "diff_pair_gap": 0.25,
                    "diff_pair_width": track_w,
                    "microvia_diameter": 0.3,
                    "microvia_drill": 0.1,
                    "wire_width": 6,
                    "bus_width": 12,
                    "line_style": 0,
                    "pcb_color": "rgba(0, 0, 0, 0.000)",
                    "schematic_color": "rgba(0, 0, 0, 0.000)",
                }
            ],
            "meta": {"version": 3},
        },
    }
    out.with_suffix(".kicad_pro").write_text(
        json.dumps(pro, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    if len(sys.argv) < 2:
        print("用法：<kicad python> scripts/netlist_to_pcb.py <netlist.json> [输出.kicad_pcb]")
        return 2
    src = Path(sys.argv[1])
    if not src.is_file():
        print("[FAIL] 找不到 %s" % src)
        return 2
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_name(
        src.stem.replace("_netlist", "") + ".kicad_pcb")

    data = json.loads(src.read_text(encoding="utf-8"))
    comps = data.get("components", [])
    nets = data.get("nets", [])
    lib_path = find_footprint_dir()
    board = pcbnew.NewBoard(str(out))
    warnings = []

    pad_net = {}
    net_order = []
    for net in nets:
        name = net.get("name", "")
        if not name:
            continue
        net_order.append(name)
        for node in net.get("nodes", []):
            pad_net[(str(node.get("ref")), str(node.get("pin")))] = name

    # ---------- 1. 载入封装，旋转，算尺寸 ----------
    parts = []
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
        # 同排焊盘横向逃逸必然互压 → 整体转 90°，让焊盘上下排布
        if same_row(pads):
            fp.SetOrientationDegrees(90)
            pads = list(fp.Pads())
            warnings.append("%s 旋转 90°（同排焊盘改为上下排布）" % ref)

        bb = fp.GetBoundingBox(False, False)
        bbox = (to_mm(bb.GetX()), to_mm(bb.GetY()),
                to_mm(bb.GetX()) + to_mm(bb.GetWidth()),
                to_mm(bb.GetY()) + to_mm(bb.GetHeight()))
        pinfo = []
        for pad in pads:
            # 必须用 GetBoundingBox，不能用 GetSize：
            # GetSize 返回的是焊盘的**局部**尺寸，不跟着封装旋转。
            # USB 座转 90° 后实际是 1.35 宽 × 0.40 高，按 GetSize 挡成
            # 0.40 × 1.35，等于整个挡反了方向。
            pbb = pad.GetBoundingBox()
            pinfo.append((
                str(pad.GetNumber()),
                pad_net.get((ref, str(pad.GetNumber())), ""),
                to_mm(pbb.GetX()) + to_mm(pbb.GetWidth()) / 2.0,
                to_mm(pbb.GetY()) + to_mm(pbb.GetHeight()) / 2.0,
                to_mm(pbb.GetWidth()), to_mm(pbb.GetHeight()),
                pad_layers(pad),
            ))
        parts.append({"ref": ref, "fp": fp, "pads": pinfo, "bbox": bbox,
                      "value": str(comp.get("value", ""))})

    if not parts:
        print("[FAIL] 一个封装都没放进去，检查 footprint 字段")
        return 1

    # ---------- 2. 聚类摆放 ----------
    lay_parts = [pcb_layout.Part(p["ref"], p["bbox"],
                                [(n, net, x, y) for n, net, x, y, _w, _h, _l in p["pads"]])
                 for p in parts]
    positions, info = pcb_layout.layout(lay_parts, nets, gap=3.2, cluster_gap=7.0)
    W, H = info["total"]

    for p in parts:
        bx0, by0 = p["bbox"][0], p["bbox"][1]
        ox, oy = positions[p["ref"]]
        p["ox"], p["oy"] = ox - bx0, oy - by0
        p["fp"].SetPosition(pcbnew.VECTOR2I_MM(p["ox"], p["oy"]))
        board.Add(p["fp"])

    # ---------- 3. 建立网络 ----------
    net_map = {}
    for i, name in enumerate(net_order, start=1):
        ni = pcbnew.NETINFO_ITEM(board, name)
        board.Add(ni)
        net_map[name] = ni

    gnd_name = next((n for n in net_order if n.upper() in ("GND", "AGND", "VSS")), None)

    # 0.2 线宽 / 0.15 间距：常见板厂的常规能力，比 0.25 / 0.2 松一档，
    # 0.65 mm 间距的 USB 座才布得开。规则同时写进同名 .kicad_pro，
    # 否则 kicad-cli 按内置默认（0.25/0.2）判，跟生成时用的不是一套。
    track_w, clear_w, via_d, via_drill = 0.2, 0.15, 0.6, 0.3
    # 下面四个环境变量供 drc_loop.py 做「按 DRC 报告调参数重来」用。
    # 不设的时候取到的就是上面这组默认值，行为与以前完全一致。
    track_w = float(os.environ.get("PCB_TRACK_W", track_w))
    clear_w = float(os.environ.get("PCB_CLEARANCE", clear_w))
    # 规则值单独一份：真实场景里「画的时候用的间距」和「评审按哪条规则判」
    # 未必一致，drc_loop 的压测模式正是靠这个制造出可修的违规。
    rule_clear = float(os.environ.get("PCB_RULE_CLEARANCE", clear_w))
    rule_track = float(os.environ.get("PCB_RULE_TRACK_W", track_w))

    pending_tracks = []
    pending_vias = []

    def attempt(order_mode):
        """跑一遍完整布线。不改 board —— 只有选中的那次才真正落图。"""
        pending_tracks.clear()
        pending_vias.clear()
        wl = []
        # 底层代价抬高：让信号尽量走顶层，底层留出完整的地平面。
        router = pcb_router.Router(W, H, clearance=clear_w, track=track_w,
                                   via_d=via_d, via_drill=via_drill,
                                   layer_cost=(1.0, 3.2))
        # 焊盘占位（先全占掉，再布线，保证线不会压到别的焊盘）
        for p in parts:
            for num, net, lx, ly, w, h, layers in p["pads"]:
                # 没有网络的焊盘（NC 脚、屏蔽脚）也是真铜皮，必须挡住，
                # 否则走线会直接从它身上压过去 —— DRC 报 clearance 0.000 就是这种。
                router.block_pad(p["ox"] + lx, p["oy"] + ly, w, h, net or "#NONE", layers)
                if not net:
                    continue
                # 同号焊盘可能不止一个（连接器屏蔽脚、四脚按键），要全部赋上网络，
                # 只赋第一个会让另一个变成 <no net>，铺铜跟它短路。
                for pad in p["fp"].Pads():
                    if str(pad.GetNumber()) == num:
                        pad.SetNet(net_map[net])

        # ---------- 4. 扇出：给每个焊盘找一个栅格接入点 ----------

        def add_track(x1, y1, x2, y2, layer, net):
            if abs(x1 - x2) < 1e-6 and abs(y1 - y2) < 1e-6:
                return
            pending_tracks.append((x1, y1, x2, y2, layer, net))
            # 真实落图的线段才算"铜"。补布（route_one）只能从铜起步，
            # 否则会从预留走廊这种假铜出发，画出悬空的一小段。
            router.mark_segment(x1, y1, x2, y2, net, layer, to_copper=True)

        ESCAPE = 2.0     # 逃逸走廊长度：从焊盘边缘再往外走这么远才交给路由器

        def find_port(px, py, w, h, direction, net):
            """在焊盘外侧找接入点，并把这段"逃逸走廊"整段占住。

            走廊必须先占：否则先布的长网络会紧贴芯片侧面拉一条竖线，
            把整列引脚的出口封死（实测第 20 脚就是这样找不到接入点）。
            """
            half = max(w, h) / 2.0
            grow = router.clearance + track_w / 2.0 + 0.1
            start = half + grow
            limit = start + ESCAPE
            # 沿方向逐格往外走，遇到占位就停：走廊中间被别的焊盘挡住时，
            # 不能"跳过阻挡"直接接到更远的格子上——线会从那个焊盘身上压过去。
            best = None
            d = start
            while d <= limit + 1e-6:
                if direction in ("L", "R"):
                    x = px - d if direction == "L" else px + d
                    cell = router.cell_at(x, py)
                    ok = router.corridor_free(px, py, x, py, net, 0)
                else:
                    y = py - d if direction == "T" else py + d
                    cell = router.cell_at(px, y)
                    ok = router.corridor_free(px, py, px, y, net, 0)
                if not ok:
                    break
                best = cell
                d += router.pitch
            if best is None:
                return None, None
            return best, router.point(best)

        ports = defaultdict(list)
        dual_ports = defaultdict(set)
        fanout = []
        for p in parts:
            bx0, by0, bx1, by1 = p["bbox"]
            for num, net, lx, ly, w, h, layers in p["pads"]:
                if not net:
                    continue
                px, py = p["ox"] + lx, p["oy"] + ly
                # 逃逸方向 = 朝"离得最近的那条外框边"。
                # 曾按"离外框中心哪个方向远"判断，DIP-28 上下两端的引脚会被判成
                # 往上/下逃，一头撞进同列相邻焊盘，端口找不到、整条网络布不出来。
                dist = {
                    "L": lx - bx0,
                    "R": bx1 - lx,
                    "T": ly - by0,
                    "B": by1 - ly,
                }
                # 首选：直接用焊盘中心所在的那一格当接入点，不画额外的扇出线。
                # 这样所有铜都落在栅格上，不会出现"离线 0.05 mm 平行走线"这类
                # 只有 DRC 才看得见的问题。只有当焊盘小到格心落在铜皮外时，
                # 才退回到"沿方向拉一段扇出"的老办法。
                direction = min(dist, key=dist.get)
                cell = router.cell_at(px, py)
                gx, gy = router.point(cell)
                inside = abs(gx - px) <= w / 2.0 + 1e-6 and abs(gy - py) <= h / 2.0 + 1e-6

                if inside:
                    if not router.free_for(0, cell, net):
                        # 中心那格被占，就在焊盘范围内换相邻格（细间距贴片焊盘常见）
                        cell = None
                        i0, j0 = router.cell_at(px, py)
                        for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            c2 = (i0 + di, j0 + dj)
                            x2, y2 = router.point(c2)
                            if (abs(x2 - px) <= w / 2.0 + 1e-6
                                    and abs(y2 - py) <= h / 2.0 + 1e-6
                                    and router.free_for(0, c2, net)):
                                cell = c2
                                gx, gy = x2, y2
                                break
                else:
                    cell = None
                    for alt in sorted(dist, key=dist.get):
                        cell, _corner = find_port(px, py, w, h, alt, net)
                        if cell is not None:
                            gx, gy = router.point(cell)
                            router.mark_segment(px, py, gx, py if alt in ("L", "R") else gy,
                                                net, 0)
                            fanout.append((px, py, cell, alt, net))
                            direction = alt
                            break
                if cell is None:
                    wl.append("%s.%s 周围没有空位接入，未布线" % (p["ref"], num))
                    continue
                ports[net].append(cell)
                # 端口格落在焊盘本体上，焊盘本身就是铜 —— 补布可以从这里起步
                router.copper[0][cell] = net
                if len(layers) > 1:
                    dual_ports[net].add(cell)
                # 给这个接入点留一条 3 格长的出口。不留的话，后面布线的网络会顺着
                # 焊盘外沿贴着走一圈，把焊盘围成孤岛（实测晶振那三个脚整条网络布不出来）。
                import os as _os
                step = {"L": (-1, 0), "R": (1, 0), "T": (0, -1), "B": (0, 1)}
                d = direction if direction in step else "R"
                c2 = cell
                for _ in range(6):
                    c2 = (c2[0] + step[d][0], c2[1] + step[d][1])
                    if not router.free_for(0, c2, net):
                        break
                    router.occ[0][c2] = net

        fanout = [f for f in fanout if len(ports.get(f[4], [])) >= 2 and f[4] != gnd_name]
        for px, py, cell, direction, net in fanout:
            gx, gy = router.point(cell)
            # 扇出必须先落到栅格线上再往外走。之前直接从焊盘中心画到接入点，
            # 横线停在焊盘自己的 y 上（非栅格），路由器按栅格走的线只差 0.05 mm，
            # DRC 就会报一堆 clearance/shorting。
            # 先沿逃逸方向走（在焊盘自己的 y/x 上，垂直于焊盘列），
            # 到了端口再对齐栅格。反过来"先在焊盘处对齐栅格"会让这段短竖线
            # 紧贴邻居焊盘（0.65 mm 间距的 USB 座子上实测只剩 0.13 mm）。
            if direction in ("L", "R"):
                add_track(px, py, gx, py, 0, net)
                add_track(gx, py, gx, gy, 0, net)
            else:
                add_track(px, py, px, gy, 0, net)
                add_track(px, gy, gx, gy, 0, net)

        def add_via(x, y, net):
            pending_vias.append((x, y, net))

        # ---------- 4.5 SMD 地焊盘：打过孔缝合到底层地平面 ----------
        # 通孔焊盘本身就贯通两层，靠铺铜就够了；贴片的地焊盘只长在顶层，
        # 一旦顶层铺铜被走线切成孤岛，它就跟地断开了。旁边打一个过孔最省事。
        stitch = 0
        if gnd_name:
            for p in parts:
                bx0, by0, bx1, by1 = p["bbox"]
                for num, net, lx, ly, w, h, layers in p["pads"]:
                    if net != gnd_name or len(layers) > 1:
                        continue
                    px, py = p["ox"] + lx, p["oy"] + ly
                    dist = {"L": lx - bx0, "R": bx1 - lx, "T": ly - by0, "B": by1 - ly}
                    for d in sorted(dist, key=dist.get):
                        cell, _ = find_port(px, py, w, h, d, gnd_name)
                        if cell is None or not router.place_via(cell, gnd_name):
                            continue
                        vx, vy = router.point(cell)
                        add_track(px, py, px, vy, 0, gnd_name)
                        add_track(px, vy, vx, vy, 0, gnd_name)
                        router.mark_segment(px, py, px, vy, gnd_name, 0)
                        router.mark_segment(px, vy, vx, vy, gnd_name, 0)
                        add_via(vx, vy, gnd_name)
                        stitch += 1
                        break

        # ---------- 5. 布线（GND 留给铺铜） ----------
        def net_span(name):
            cells = ports.get(name, [])
            if len(cells) < 2:
                return 0
            xs = [c[0] for c in cells]
            ys = [c[1] for c in cells]
            return (max(xs) - min(xs)) + (max(ys) - min(ys))

        order = [n for n in net_order if n != gnd_name and len(ports.get(n, [])) >= 2]

        def is_power(n):
            return 0 if n.upper() in ("VCC", "VDD", "+5V", "+3V3", "VBUS", "VIN") else 1

        # 顺序不同，吃亏的网络就不同：先布的抢到直路，后布的只能绕行。
        # 所以三种顺序各布一遍，取"没连上的引脚最少"的那次。
        if order_mode == "span":
            order.sort(key=lambda n: (is_power(n), net_span(n)))
        elif order_mode == "pads":
            order.sort(key=lambda n: (is_power(n), -len(ports[n]), net_span(n)))
        else:
            order.sort(key=lambda n: (is_power(n), -net_span(n)))

        total_seg = total_via = 0
        retry_cells = []
        for name in order:
            res = router.route_net(name, ports[name], dual=dual_ports.get(name))
            for x1, y1, x2, y2, layer in res["segments"]:
                add_track(x1, y1, x2, y2, layer, name)
            for x, y in dict.fromkeys((round(x, 3), round(y, 3)) for x, y in res["vias"]):
                add_via(x, y, name)
                total_via += 1
            total_seg += len(res["segments"])
            if res.get("missed_cells"):
                retry_cells.append((name, res["missed_cells"]))

        # 补布一轮：主循环里某些引脚会因为"前面刚布完的线挡路"失败，
        # 等所有网络都落定后再试一次，往往就通了。
        retry_ok = 0
        pending = [(n, c) for n, cells in retry_cells for c in cells]
        for name, cell in pending:
            res = router.route_one(name, cell, dual=dual_ports.get(name))
            if not res:
                # 常规判定走不通时，用"焊盘精确几何"再试一次：
                # 焊盘占位是按半线宽放大的矩形，细间距器件旁会把合规的缝判死。
                res = router.route_one(name, cell, dual=dual_ports.get(name), relaxed=True)
            if not res:
                # 仍然不通就试 L 形短接：从该网络已连上的端口出发，一横一竖拐过去
                for other in ports[name]:
                    if other == cell:
                        continue
                    got = router.route_l(name, other, cell)
                    if got:
                        res = got
                        break
            if not res:
                continue
            for x1, y1, x2, y2, layer in res[0]:
                add_track(x1, y1, x2, y2, layer, name)
            for x, y in dict.fromkeys((round(x, 3), round(y, 3)) for x, y in res[1]):
                add_via(x, y, name)
                total_via += 1
            retry_ok += 1
        router.missed = [(n, len([c for k, c in pending if k == n]))
                         for n, _ in router.missed if any(k == n for k, _ in pending)]

        return {
            "tracks": list(pending_tracks),
            "vias": list(pending_vias),
            "missed": sum(n for _n, n in router.missed),
            "segments": total_seg,
            "vias_count": total_via,
            "stitch": stitch,
            "warnings": wl,
            "order": order_mode,
        }

    best = None
    for mode in ("span", "pads", "reverse"):
        got = attempt(mode)
        if best is None or got["missed"] < best["missed"]:
            best = got
        if got["missed"] == 0:
            break
    warnings.extend(best["warnings"])
    total_seg = best["segments"]
    total_via = best["vias_count"]
    stitch = best["stitch"]
    route_mode = best["order"]

    # 落图：把选中的那次布线写进 board
    for x1, y1, x2, y2, layer, net in best["tracks"]:
        tr = pcbnew.PCB_TRACK(board)
        tr.SetStart(pcbnew.VECTOR2I_MM(x1, y1))
        tr.SetEnd(pcbnew.VECTOR2I_MM(x2, y2))
        tr.SetWidth(mm(track_w))
        tr.SetLayer(pcbnew.F_Cu if layer == 0 else pcbnew.B_Cu)
        tr.SetNet(net_map[net])
        board.Add(tr)
    for x, y, net in best["vias"]:
        v = pcbnew.PCB_VIA(board)
        v.SetPosition(pcbnew.VECTOR2I_MM(x, y))
        v.SetWidth(mm(via_d))
        v.SetDrill(mm(via_drill))
        v.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
        v.SetNet(net_map[net])
        board.Add(v)

    # ---------- 6. 板框 + 铺铜 ----------
    # 板框用 4 条首尾相接的线段，不用 RECT 图元：
    # DRC 判"外框闭合"时对 RECT 单图元的支持不稳定，实测会报"找不到边框"。
    corners = [(0.0, 0.0), (W, 0.0), (W, H), (0.0, H)]
    for i in range(4):
        a, b = corners[i], corners[(i + 1) % 4]
        seg = pcbnew.PCB_SHAPE(board)
        seg.SetShape(pcbnew.SHAPE_T_SEGMENT)
        seg.SetStart(pcbnew.VECTOR2I_MM(a[0], a[1]))
        seg.SetEnd(pcbnew.VECTOR2I_MM(b[0], b[1]))
        seg.SetLayer(pcbnew.Edge_Cuts)
        seg.SetWidth(mm(0.1))
        board.Add(seg)

    zone_ok = False
    if gnd_name:
        inset = 0.8
        zrect = (inset, inset, W - inset, H - inset)
        for layer in (pcbnew.F_Cu, pcbnew.B_Cu):
            z = pcbnew.ZONE(board)
            z.SetLayer(layer)
            z.SetNet(net_map[gnd_name])
            z.SetLocalClearance(mm(0.2))
            z.SetMinThickness(mm(0.25))
            # 用实心连接而不是热焊盘：自动布线的线常常贴着 GND 焊盘走，
            # 焊盘周围留不出 4 根辐条的空间，DRC 会判 starved_thermal（实测必现）。
            # 实心连接电气上等价，回流焊也没有问题；手焊需要稍高一点的烙铁温度。
            z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
            # 被走线切散的铜岛要删掉：留着不连任何东西，DRC 会报
            # "域 GND 与域 GND 连接缺失"。
            z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
            oc = z.Outline()
            oc.NewOutline()
            for x, y in ((zrect[0], zrect[1]), (zrect[2], zrect[1]),
                         (zrect[2], zrect[3]), (zrect[0], zrect[3])):
                oc.Append(pcbnew.VECTOR2I_MM(x, y))
            board.Add(z)
            zone_ok = True
        try:
            # 填充前必须先落一次盘、再读回来。
            # 这块 board 是内存里一块块 Add 出来的，ZONE_FILLER 拿它算出的铜
            # 不会避让 NPTH 定位孔（USB 座那两个孔报 hole_clearance 0.0000）；
            # 同一份数据存成文件再 LoadBoard 回来重填就完全正常 —— 说明填充器
            # 依赖的是"文件解析后规范化"的焊盘缓存，不是 Add 进来的内存对象。
            # BuildConnectivity()、连填两次都试过，都修不掉。
            pcbnew.SaveBoard(str(out), board)
            reloaded = pcbnew.LoadBoard(str(out))
            pcbnew.ZONE_FILLER(reloaded).Fill(reloaded.Zones())
            pcbnew.SaveBoard(str(out), reloaded)
            board = reloaded
        except Exception as exc:            # noqa: BLE001
            warnings.append("铺铜填充失败：%s" % exc)

    print("[dbg] drawings=%d zones=%d tracks=%d" % (
        len(list(board.GetDrawings())), len(list(board.Zones())), len(list(board.GetTracks()))))
    pcbnew.SaveBoard(str(out), board)
    write_project(out, rule_track, rule_clear, via_d, via_drill)

    # ---------- 7. 报告 ----------
    print()
    print("=" * 64)
    print(" PCB 生成完成")
    print(" 布线顺序：%s（三种里失败最少的一次）" % route_mode)
    print(" 封装 %d 个   网络 %d 条   走线 %d 段   过孔 %d 个"
          % (len(parts), len(net_map), total_seg, total_via))
    print(" 板框 %.1f x %.1f mm（上一版一行排布约 297 x 109）" % (W, H))
    print(" 聚类：%d 簇" % len(info["clusters"]))
    for cl in info["clusters"]:
        print("   - %s" % " / ".join(cl))
    print(" 铺铜：%s" % ("GND 双层铺铜" if zone_ok else "无 GND 网络，跳过"))
    print(" 缝合过孔：%d 个（SMD 地焊盘 → 底层地平面）" % stitch)
    print(" 输出：%s" % out)
    if warnings:
        print()
        print(" 警告：")
        for w in warnings[:10]:
            print("   - %s" % w)
    print("=" * 64)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
