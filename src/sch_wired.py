# -*- coding: utf-8 -*-
"""用真实导线连接元件来生成原理图（替代"网络标签"版）。

和 label 版的区别：
    label 版：每个引脚拉一根短线挂网络名，靠名字连通 —— 像清单。
    wire 版 ：元件排成一行，引脚经"车道"走到上下两条布线通道，用正交导线连成电路图。

几何约束（保证不出短路）见 `sch_router.py` 的模块注释。
"""
from __future__ import annotations

import math
from typing import Dict, List, Tuple

from .sch_router import Router, Seg, snap, LANE_PITCH, TRUNK_PITCH
from .sch_writer import (
    KICAD_FORMAT_VERSION,
    STUB_MM,
    SymbolLibrary,
    _fmt,
    _uid,
    locate_symbols_dir,
)

# 这些两脚元件旋转 90° 后引脚变成左右朝向，更像正常电路图的画法
# 两脚无源件旋转 90°，引脚变成左右朝向：既像正常电路图，也避免"一上一下两脚
# 落在同一个 x 上、竖线互相重叠"的死结。
# 旋转方向已实测：KiCad 的 (at x y 90) 把库坐标 (0,3.81) 的引脚转到左侧。
ROTATE_90 = {
    "Device:R",
    "Device:R_Small",
    "Device:C",
    "Device:C_Small",
    "Device:C_Polarized",
    "Device:CP",
    "Device:Fuse",
}

PAPERS = [
    ("A4", 297.0, 210.0),
    ("A3", 420.0, 297.0),
    ("A2", 594.0, 420.0),
    ("A1", 841.0, 594.0),
    ("A0", 1189.0, 841.0),
]

FACE_OF_ANGLE = {0: "L", 90: "D", 180: "R", 270: "U"}


def _rotate(x: float, y: float, deg: int) -> Tuple[float, float]:
    """库坐标（Y 向上）按逆时针旋转。"""
    if deg == 0:
        return x, y
    r = math.radians(deg)
    c, s = round(math.cos(r)), round(math.sin(r))
    return x * c - y * s, x * s + y * c


def pin_geometry(pins: Dict[str, Tuple[float, float, int]], rot: int) -> Dict[str, Tuple[float, float, str]]:
    """把符号库的引脚表转成"旋转后的偏移量 + 朝向"。"""
    out = {}
    for num, (px, py, ang) in pins.items():
        rx, ry = _rotate(px, py, rot)
        face = FACE_OF_ANGLE.get((ang + rot) % 360, "L")
        out[num] = (rx, ry, face)
    return out


def _symbol_chunk(ref, lib_id, sx, sy, rot, value, footprint, pins, project_name, rooted) -> str:
    lines = [
        '  (symbol (lib_id "%s") (at %s %s %d) (unit 1)' % (lib_id, _fmt(sx), _fmt(sy), rot),
        "    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)",
        "    (uuid %s)" % _uid(),
        '    (property "Reference" "%s" (at %s %s 0)' % (ref, _fmt(sx), _fmt(sy - 5.5)),
        "      (effects (font (size 1.27 1.27)))",
        "    )",
        '    (property "Value" "%s" (at %s %s 0)' % (value, _fmt(sx), _fmt(sy + 5.5)),
        "      (effects (font (size 1.27 1.27)))",
        "    )",
        '    (property "Footprint" "%s" (at %s %s 0)' % (footprint, _fmt(sx), _fmt(sy)),
        "      (effects (font (size 1.27 1.27)) hide)",
        "    )",
        '    (property "Datasheet" "~" (at %s %s 0)' % (_fmt(sx), _fmt(sy)),
        "      (effects (font (size 1.27 1.27)) hide)",
        "    )",
        '    (property "Description" "" (at %s %s 0)' % (_fmt(sx), _fmt(sy)),
        "      (effects (font (size 1.27 1.27)) hide)",
        "    )",
        "".join('    (pin "%s" (uuid %s))\n' % (p, _uid()) for p in pins).rstrip("\n"),
        "    (instances",
        '      (project "%s"' % project_name,
        '        (path "/%s"' % rooted,
        '          (reference "%s") (unit 1)' % ref,
        "        )",
        "      )",
        "    )",
        "  )",
    ]
    return "\n".join(lines)


def _paper_for(w: float, h: float) -> str:
    for name, pw, ph in PAPERS:
        if w <= pw - 20 and h <= ph - 20:
            return name
    return "A0"


def build(netlist: dict, project_name: str = "pcb-agent") -> Tuple[str, List[str]]:
    warnings: List[str] = []
    symbols_dir = locate_symbols_dir()
    if not symbols_dir:
        raise RuntimeError("找不到 KiCad 符号库目录（<KiCad>/share/kicad/symbols）")
    lib = SymbolLibrary(symbols_dir)
    rooted = _uid()

    components = netlist.get("components", [])

    # ---------- 第一步：解析符号，量尺寸，统计每侧引脚数 ----------
    geo = []
    for comp in components:
        ref = comp["ref"]
        lib_id = comp.get("symbol") or ""
        block = lib.block(lib_id) if lib_id else None
        if not block:
            hint = lib.suggest(lib_id) if lib_id else None
            warnings.append(
                "%s 的符号 %s 库里没有%s，已跳过"
                % (ref, lib_id, ("（最接近 %s）" % hint) if hint else "")
            )
            continue
        rot = 90 if lib_id in ROTATE_90 else 0
        pins = lib.pins(lib_id)
        pg = pin_geometry(pins, rot)
        xs = [v[0] for v in pg.values()] or [0.0]
        ys = [v[1] for v in pg.values()] or [0.0]
        left = sum(1 for f in (v[2] for v in pg.values()) if f == "L")
        right = sum(1 for f in (v[2] for v in pg.values()) if f == "R")
        geo.append(
            {
                "comp": comp,
                "ref": ref,
                "lib_id": lib_id,
                "rot": rot,
                "pins": pins,
                "pg": pg,
                "minx": min(xs),
                "maxx": max(xs),
                "miny": min(ys),
                "maxy": max(ys),
                "left": left,
                "right": right,
                "block": block,
            }
        )

    # ---------- 第二步：单行排布，按两侧引脚数留出车道宽度 ----------
    cursor = 0.0
    for i, g in enumerate(geo):
        need = max(g["left"], (geo[i - 1]["right"] if i else 0)) if i else g["left"]
        gap = max(12.7, need * LANE_PITCH + 10.16) if i else 0.0
        cursor += gap
        sx = snap(cursor - g["minx"])
        sy = snap(-(g["miny"] + g["maxy"]) / 2.0)  # 竖直居中，符号原点 y 取反
        g["sx"], g["sy"] = sx, sy
        g["body_left"] = sx + g["minx"]
        g["body_right"] = sx + g["maxx"]
        g["body_top"] = sy - g["maxy"]
        g["body_bottom"] = sy - g["miny"]
        cursor = g["body_right"]

    total_w = cursor + 30.0

    # ---------- 第三步：算每个引脚的落点、车道、朝向 ----------
    pin_abs = {}          # (ref, pin) -> dict(x, y, face, lane)
    top_stub_ys = []
    bot_stub_ys = []
    for g in geo:
        sx, sy = g["sx"], g["sy"]
        idx = {"L": 0, "R": 0, "U": 0, "D": 0}
        order = {"L": [], "R": [], "U": [], "D": []}
        for num, (rx, ry, face) in g["pg"].items():
            order[face].append((num, rx, ry))
        # 同一侧按位置排序，车道顺序才自然
        order["L"].sort(key=lambda t: t[2])
        order["R"].sort(key=lambda t: t[2])
        order["U"].sort(key=lambda t: t[1])
        order["D"].sort(key=lambda t: t[1])
        for face in ("L", "R", "U", "D"):
            for num, rx, ry in order[face]:
                x = sx + rx
                y = sy - ry
                stub_x = x + (-STUB_MM if face == "L" else STUB_MM if face == "R" else 0)
                stub_y = y + (-STUB_MM if face == "U" else STUB_MM if face == "D" else 0)
                lane = None
                if face == "L":
                    lane = snap(g["body_left"] - STUB_MM - idx["L"] * LANE_PITCH)
                elif face == "R":
                    lane = snap(g["body_right"] + STUB_MM + idx["R"] * LANE_PITCH)
                idx[face] += 1
                pin_abs[(g["ref"], num)] = {
                    "x": stub_x, "y": stub_y, "face": face, "lane": lane,
                    "rx": x, "ry": y,
                }
                if face == "U":
                    top_stub_ys.append(stub_y)
                elif face == "D":
                    bot_stub_ys.append(stub_y)

    # ---------- 第四步：分配上下两条布线通道 ----------
    all_tops = [g["body_top"] for g in geo] or [0.0]
    all_bottoms = [g["body_bottom"] for g in geo] or [0.0]
    top_base = min(top_stub_ys) - 6.35 if top_stub_ys else min(all_tops) - 6.35
    bot_base = max(bot_stub_ys) + 6.35 if bot_stub_ys else max(all_bottoms) + 6.35
    slot_top = 0
    slot_bot = 0

    nets = [n for n in netlist.get("nets", []) if n.get("name")]
    # 引脚多的网络先分配，靠近元件
    nets.sort(key=lambda n: -len(n.get("nodes", [])))

    router = Router()
    routed = []
    for net in nets:
        name = net["name"]
        nodes = [(str(x.get("ref")), str(x.get("pin"))) for x in net.get("nodes", [])]
        faces = [pin_abs[k]["face"] for k in nodes if k in pin_abs]
        if not faces:
            continue
        if "U" in faces and "D" not in faces:
            side = "T"
        elif "D" in faces and "U" not in faces:
            side = "B"
        else:
            # 纯左右引脚的网络：往人少的那条通道放，避免一边堆太高
            side = "T" if slot_top < slot_bot else "B"
        if side == "T":
            trunk_y = snap(top_base - slot_top * TRUNK_PITCH)
            slot_top += 1
        else:
            trunk_y = snap(bot_base + slot_bot * TRUNK_PITCH)
            slot_bot += 1

        xs = []
        for key in nodes:
            p = pin_abs.get(key)
            if not p:
                warnings.append("网络 %s 的引脚 %s.%s 未在图上找到" % (name, key[0], key[1]))
                continue
            face = p["face"]
            # 起点必须是引脚的真实连接点（rt），否则线只是"看起来接上了"——
            # 从 stub 末端起笔画出来的线，KiCad 认为离引脚还有 2.54mm，根本没连。
            if face in ("U", "D"):
                ok = router.add(p["rx"], p["ry"], p["rx"], trunk_y, name)
                if not ok:
                    import os
                    if os.environ.get("PCB_DEBUG"):
                        why = router._conflict(Seg(p["rx"], p["ry"], p["rx"], trunk_y, name))
                        print("[dbg] fail", name, key, "x=%.2f y=%.2f trunk=%.2f" % (p["rx"], p["ry"], trunk_y), why)
                if ok:
                    router.junction(p["rx"], trunk_y)
                    xs.append(p["rx"])
                continue
            base = p["lane"] if p["lane"] is not None else p["rx"]
            # 车道被占用就顺着引脚朝向往外试几条，直到找到能同时放下
            # "横逃逸段 + 竖干线段"的位置（不试就静默丢线，网络会凭空消失）
            step = -LANE_PITCH if face == "L" else LANE_PITCH
            ok = False
            for k in range(0, 8):
                lane = snap(base + step * k)
                if not router.can(p["rx"], p["ry"], lane, p["ry"], name):
                    continue
                if not router.can(lane, p["ry"], lane, trunk_y, name):
                    continue
                router.add(p["rx"], p["ry"], lane, p["ry"], name)
                router.add(lane, p["ry"], lane, trunk_y, name)
                ok = True
                break
            if not ok:
                warnings.append("网络 %s 的引脚 %s.%s 走不出来（车道全被占）" % (name, key[0], key[1]))
            if ok:
                router.junction(lane, trunk_y)
                xs.append(lane)
        if name in ("THRESH", "DISCH", "VCC"):
            import os
            if os.environ.get("PCB_DEBUG"):
                print("[dbg]", name, "side", side, "trunk_y", trunk_y, "xs", xs)
        if len(xs) >= 2:
            # 干线被拆成"相邻两根竖线之间"的若干小段：
            # 每段的端点和竖线端点重合，KiCad 才会认定为同一个网络。
            # （整条长干线 + 中途 T 接的形式，实测 KiCad 不认，中间那些引脚会掉线。）
            xs_sorted = sorted({round(x, 3) for x in xs})
            for a, b in zip(xs_sorted, xs_sorted[1:]):
                router.add(a, trunk_y, b, trunk_y, name)
            routed.append((name, trunk_y, xs_sorted[0], xs_sorted[-1]))

    # 电源网络补 PWR_FLAG（否则 ERC 报 power_pin_not_driven）
    POWER_NETS = ("VCC", "GND", "+5V", "+3V3", "+12V", "VDD", "VSS", "VIN", "VBAT", "AVCC")
    flags = []
    flag_block = lib.block("power:PWR_FLAG")
    if flag_block:
        lib_blocks_extra = {"power:PWR_FLAG": flag_block}
        for name, trunk_y, lo, hi in routed:
            if name in POWER_NETS:
                flags.append((name, hi, trunk_y))
    else:
        lib_blocks_extra = {}

    problems = router.audit()
    warnings.extend(problems[:8])
    if problems:
        warnings.append("布线体检发现 %d 处潜在冲突，见上" % len(problems))

    # ---------- 第五步：输出 ----------
    # 画布尺寸按"实际内容"算：导线端点、车道、元件外框都要算进去，
    # 只按最后一列元件的右边界算会把右侧的线裁掉。
    xs_all = [s.x1 for s in router.segs] + [s.x2 for s in router.segs]
    ys_all = [s.y1 for s in router.segs] + [s.y2 for s in router.segs]
    for g in geo:
        xs_all += [g["body_left"], g["body_right"]]
        ys_all += [g["body_top"], g["body_bottom"]]
    xs_all += [p["rx"] for p in pin_abs.values()]
    ys_all += [p["ry"] for p in pin_abs.values()]
    min_x, max_x = min(xs_all) - 10.16, max(xs_all) + 10.16
    min_y, max_y = min(ys_all) - 12.7, max(ys_all) + 12.7
    width, height = max_x - min_x, max_y - min_y
    paper = _paper_for(width + 40.0, height + 40.0)
    # 平移到留白内时也必须落在 1.27 栅格上，否则整张图相对栅格偏移，
    # ERC 会给每个引脚和每根线报 endpoint_off_grid。
    dx = snap(20.0 - min_x)
    dy = snap(20.0 - min_y)

    lib_blocks: Dict[str, str] = {}
    symbol_chunks: List[str] = []
    for g in geo:
        lib_blocks[g["lib_id"]] = g["block"]
        comp = g["comp"]
        symbol_chunks.append(
            _symbol_chunk(
                g["ref"], g["lib_id"], g["sx"] + dx, g["sy"] + dy, g["rot"],
                str(comp.get("value", "")).replace('"', ""),
                str(comp.get("footprint", "")).replace('"', ""),
                g["pins"], project_name, rooted,
            )
        )

    for i, (name, fx, fy) in enumerate(flags, 1):
        ref = "#FLG%d" % i
        symbol_chunks.append(
            "\n".join(
                [
                    '  (symbol (lib_id "power:PWR_FLAG") (at %s %s 0) (unit 1)'
                    % (_fmt(fx + dx), _fmt(fy + dy)),
                    "    (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)",
                    "    (uuid %s)" % _uid(),
                    '    (property "Reference" "%s" (at %s %s 0)' % (ref, _fmt(fx + dx), _fmt(fy + dy - 1.905)),
                    "      (effects (font (size 1.27 1.27)) hide)",
                    "    )",
                    '    (property "Value" "PWR_FLAG" (at %s %s 0)' % (_fmt(fx + dx), _fmt(fy + dy + 3.81)),
                    "      (effects (font (size 1.27 1.27)) hide)",
                    "    )",
                    '    (property "Footprint" "" (at %s %s 0)' % (_fmt(fx + dx), _fmt(fy + dy)),
                    "      (effects (font (size 1.27 1.27)) hide)",
                    "    )",
                    '    (property "Datasheet" "~" (at %s %s 0)' % (_fmt(fx + dx), _fmt(fy + dy)),
                    "      (effects (font (size 1.27 1.27)) hide)",
                    "    )",
                    '    (property "Description" "" (at %s %s 0)' % (_fmt(fx + dx), _fmt(fy + dy)),
                    "      (effects (font (size 1.27 1.27)) hide)",
                    "    )",
                    '    (pin "1" (uuid %s))' % _uid(),
                    "    (instances",
                    '      (project "%s"' % project_name,
                    '        (path "/%s"' % rooted,
                    '          (reference "%s") (unit 1)' % ref,
                    "        )",
                    "      )",
                    "    )",
                    "  )",
                ]
            )
        )

    # 干线左端挂一个网络名标签：导线本身已连通，这里只负责"给网络起名"，
    # 否则 KiCad 会把网络自动命名成 Net-(U1-Pad7) 之类，人看不懂、对账也对不上。
    label_chunks = []
    for name, trunk_y, lo, hi in routed:
        label_chunks.append(
            '  (label "%s" (at %s %s 0) (fields_autoplaced)' 
            "\n    (effects (font (size 1.27 1.27)) (justify left bottom))"
            "\n    (uuid %s)\n  )"
            % (name, _fmt(lo + dx), _fmt(trunk_y + dy), _uid())
        )

    wire_chunks = []
    for s in router.segs:
        wire_chunks.append(
            "  (wire (pts (xy %s %s) (xy %s %s))\n"
            "    (stroke (width 0) (type solid))\n"
            "    (uuid %s)\n  )"
            % (_fmt(s.x1 + dx), _fmt(s.y1 + dy), _fmt(s.x2 + dx), _fmt(s.y2 + dy), _uid())
        )
    junction_chunks = []
    for jx, jy in router.junctions:
        junction_chunks.append(
            "  (junction (at %s %s) (diameter 0) (color 0 0 0 0)\n    (uuid %s)\n  )"
            % (_fmt(jx + dx), _fmt(jy + dy), _uid())
        )

    parts = [
        "(kicad_sch (version %s) (generator eeschema)" % KICAD_FORMAT_VERSION,
        "",
        "  (uuid %s)" % rooted,
        "",
        '  (paper "%s")' % paper,
        "",
        "  (lib_symbols",
        "\n\n".join(list(lib_blocks.values()) + list(lib_blocks_extra.values())),
        "  )",
        "",
        "\n\n".join(symbol_chunks),
        "",
        "\n".join(wire_chunks),
        "",
        "\n".join(junction_chunks),
        "",
        "\n".join(label_chunks),
        "",
        "  (sheet_instances",
        '    (path "/" (page "1"))',
        "  )",
        ")",
        "",
    ]
    return "\n".join(parts), warnings
