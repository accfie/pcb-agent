"""PCB 摆放：按连接度聚类，再让每个元件贴近它所连的那个引脚。

纯 Python，不依赖 pcbnew，便于单独测试（用项目 venv 就能跑）。

思路分三步：
1. **连接度加权**：两个元件共享的网络越多、这些网络的引脚越少，关系越近。
   电源网络（GND/VCC）连接一切，权重压到 15%，否则它会把所有元件粘成一团。
2. **聚类**：从全板连接度最高的元件（通常是 MCU）开始贪心生长，
   只吸收与簇内成员关系足够强的元件；吸收不动了就开新簇。
3. **摆放**：簇内取面积最大的当锚点，其余按"它连的是锚点哪个引脚"决定放左/右/上/下，
   同侧再按引脚位置排序；最后把各簇按高度做货架式打包，得到紧凑的矩形板。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

# 电源类网络：连接度极高但信息量低，聚类时降权
POWER_HINTS = (
    "GND", "VCC", "VDD", "VSS", "VBUS", "VIN", "VBAT",
    "+5V", "+3V3", "+12V", "+3.3V", "3V3", "5V", "AVCC", "AGND",
)

SIDE_NAMES = {"L": "左", "R": "右", "T": "上", "B": "下"}


@dataclass
class Part:
    """一个待摆放的元件。

    bbox 与 pads 都用"相对封装原点"的毫米坐标（Y 向下，与 KiCad PCB 一致）。
    """

    ref: str
    bbox: tuple                      # (minx, miny, maxx, maxy)
    pads: list = field(default_factory=list)   # [(pin, net, x, y)]
    size: tuple = (0.0, 0.0)

    def __post_init__(self) -> None:
        x0, y0, x1, y1 = self.bbox
        self.size = (x1 - x0, y1 - y0)

    @property
    def area(self) -> float:
        return max(self.size[0], 0.1) * max(self.size[1], 0.1)

    @property
    def center(self) -> tuple:
        x0, y0, x1, y1 = self.bbox
        return ((x0 + x1) / 2.0, (y0 + y1) / 2.0)


def is_power_net(name: str) -> bool:
    up = name.upper()
    return any(h in up for h in POWER_HINTS)


def connectivity(nets, refs) -> dict:
    """返回 {(a, b): 权重}，a < b。"""
    pair = defaultdict(float)
    for net in nets:
        name = net.get("name", "")
        nodes = net.get("nodes", [])
        members = sorted({str(n.get("ref")) for n in nodes} & refs)
        if len(members) < 2:
            continue
        # 引脚越少的网络越"专一"，权重越高
        w = 1.0 / max(1, len(nodes) - 1)
        if is_power_net(name):
            w *= 0.28
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                pair[(members[i], members[j])] += w
    return dict(pair)


def make_clusters(parts, pair, max_size: int = 6, min_weight: float | None = None):
    """贪心生长成簇，返回 [[ref, ...], ...]，按簇内总连接度降序。

    阈值取"最强连接对的 30%"而不是固定值：电源板所有网络都是电源网络，
    权重整体被压低，固定阈值会一个簇都长不出来（7 个元件 → 7 个簇）。
    """
    refs = [p.ref for p in parts]
    if min_weight is None:
        top = max(pair.values()) if pair else 0.0
        min_weight = max(0.02, top * 0.3)
    strong = {r: 0.0 for r in refs}
    for (a, b), w in pair.items():
        strong[a] += w
        strong[b] += w

    remaining = set(refs)
    clusters = []
    while remaining:
        seed = max(remaining, key=lambda r: strong[r])
        cur = [seed]
        remaining.discard(seed)
        while len(cur) < max_size:
            best, best_w = None, 0.0
            for c in cur:
                for r in remaining:
                    v = pair.get((min(c, r), max(c, r)), 0.0)
                    if v > best_w:
                        best, best_w = r, v
            if not best or best_w < min_weight:
                break
            cur.append(best)
            remaining.discard(best)
        clusters.append(cur)

    # 收尾：把落单的元件并进"关系最强"的簇。没有这一步，17 个元件会裂成
    # 15 个簇——去耦电容只通过 VCC/GND 相连，权重被电源降权压到阈值以下就各自成簇了。
    for _ in range(3):
        singles = [c for c in clusters if len(c) == 1]
        if len(singles) <= 1:
            break
        big = [c for c in clusters if len(c) > 1]
        leftover = []
        merged_any = False
        for c in singles:
            r = c[0]
            best, best_w = None, 0.0
            for cl in big:
                if len(cl) >= 13:
                    continue
                w = max(pair.get((min(r, m), max(r, m)), 0.0) for m in cl)
                if w > best_w:
                    best, best_w = cl, w
            if best is not None and best_w > 0:
                best.append(r)
                merged_any = True
            else:
                leftover.append(c)
        clusters = big + leftover
        if merged_any:
            continue

        # 并无可并：让剩下的孤件互相再聚一次（SW1 与 R1 共用 RESET 这类关系）
        pool = [c[0] for c in leftover]
        if len(pool) < 2:
            break
        rem = set(pool)
        clusters = list(big)
        while rem:
            seed = max(rem, key=lambda r: strong[r])
            cur = [seed]
            rem.discard(seed)
            while len(cur) < 6:
                best, best_w = None, 0.0
                for c in cur:
                    for r in rem:
                        v = pair.get((min(c, r), max(c, r)), 0.0)
                        if v > best_w:
                            best, best_w = r, v
                if not best or best_w < min_weight:
                    break
                cur.append(best)
                rem.discard(best)
            clusters.append(cur)
        break

    def score(cl):
        return -sum(strong[r] for r in cl)
    clusters.sort(key=score)
    return clusters


def _satellite_side(anchor: Part, sat: Part, net_pins, pins_of):
    """判断卫星元件该放在锚点的哪一侧：看它连到锚点哪些引脚。"""
    acx, acy = anchor.center
    target = set()
    for pin, net, _x, _y in sat.pads:
        if not net:
            continue
        for ref, apin in net_pins.get(net, ()):
            if ref == anchor.ref:
                target.add(apin)
    if not target:
        return "R", (acx, acy)

    coords = [(x, y) for pin, net, x, y in anchor.pads if pin in target]
    if not coords:
        return "R", (acx, acy)
    mx = sum(c[0] for c in coords) / len(coords)
    my = sum(c[1] for c in coords) / len(coords)
    dx, dy = mx - acx, my - acy
    if abs(dx) >= abs(dy):
        return ("R" if dx >= 0 else "L"), (mx, my)
    return ("B" if dy >= 0 else "T"), (mx, my)


def _bfs_order(members, anchor_ref, pair):
    """从锚点出发，每次挑"与已排入元件关系最强"的那个，保证相关元件相邻。"""
    order = [anchor_ref]
    seen = {anchor_ref}
    while len(order) < len(members):
        best, best_w = None, -1.0
        for placed in order:
            for p in members:
                if p.ref in seen:
                    continue
                w = pair.get((min(placed, p.ref), max(placed, p.ref)), 0.0)
                if w > best_w:
                    best, best_w = p.ref, w
        if best is None:
            break
        order.append(best)
        seen.add(best)
    for p in members:
        if p.ref not in seen:
            order.append(p.ref)
    return order


def _star(anchor, sats, gap, net_pins):
    """小簇：卫星贴着"它所连的那个引脚"摆，走线最短。"""
    aw, ah = anchor.size
    rel = {anchor.ref: (0.0, 0.0)}
    buckets = {"L": [], "R": [], "T": [], "B": []}
    for s in sats:
        side, (mx, my) = _satellite_side(anchor, s, net_pins, None)
        buckets[side].append((my if side in ("L", "R") else mx, s))

    for side in ("L", "R"):
        cursor = None
        for my, s in sorted(buckets[side], key=lambda t: t[0]):
            want = my - anchor.bbox[1] - s.size[1] / 2.0
            y = want if cursor is None else max(want, cursor)
            x = (-gap - s.size[0]) if side == "L" else (aw + gap)
            rel[s.ref] = (x, y)
            cursor = y + s.size[1] + gap
    for side in ("T", "B"):
        cursor = None
        for mx, s in sorted(buckets[side], key=lambda t: t[0]):
            want = mx - anchor.bbox[0] - s.size[0] / 2.0
            x = want if cursor is None else max(want, cursor)
            y = (-gap - s.size[1]) if side == "T" else (ah + gap)
            rel[s.ref] = (x, y)
            cursor = x + s.size[0] + gap
    return rel


def _grid(order, by_ref, gap):
    """大簇：按 BFS 顺序铺成网格。星形只适合 5、6 个元件，
    十几个元件围着一个锚点堆，会变成又高又窄的一条，反而占地更大。"""
    n = len(order)
    cols = max(2, int(round((n * 1.35) ** 0.5)))
    rel = {}
    x = y = 0.0
    row_h = 0.0
    for i, ref in enumerate(order):
        part = by_ref[ref]
        if i % cols == 0 and i:
            x = 0.0
            y += row_h + gap
            row_h = 0.0
        rel[ref] = (x, y)
        x += part.size[0] + gap
        row_h = max(row_h, part.size[1])
    return rel


def _pack_bottom_left(blocks, gap, target_w):
    """簇块装箱：按面积从大到小，逐个丢到"最靠下、其次最靠左"的空位。

    之前用货架式排：每个块都从行首开始、行高取最高块，结果矮块旁边全是空洞，
    17 个元件会摊成 121 x 91 的板，实际只占左上一小块。
    """
    placed = []
    for b in sorted(blocks, key=lambda k: -(k["w"] * k["h"])):
        best = None
        y = 0.0
        while y < 600 and best is None:
            x = 0.0
            while x + b["w"] <= target_w + 1e-6:
                clash = False
                for (px, py, pw, ph) in placed:
                    if (x < px + pw + gap and px < x + b["w"] + gap
                            and y < py + ph + gap and py < y + b["h"] + gap):
                        clash = True
                        break
                if not clash:
                    best = (x, y)
                    break
                x += 1.0
            if best is None:
                y += 1.0
        b["x"], b["y"] = best if best else (0.0, y)
        placed.append((b["x"], b["y"], b["w"], b["h"]))
    return blocks


def layout(parts, nets, gap: float = 6.5, cluster_gap: float = 5.0,
           target_width: float | None = None, margin: float = 9.0):
    """返回 (positions, info)。

    positions: {ref: (外框左上角 x, y)}  —— 板上坐标
    info: {"clusters": [...], "total": (w, h)}
    """
    by_ref = {p.ref: p for p in parts}
    pair = connectivity(nets, set(by_ref))
    clusters = make_clusters(parts, pair)

    net_pins = defaultdict(list)
    for net in nets:
        name = net.get("name", "")
        for node in net.get("nodes", []):
            net_pins[name].append((str(node.get("ref")), str(node.get("pin"))))

    blocks = []
    for cl in clusters:
        members = [by_ref[r] for r in cl]
        anchor = max(members, key=lambda p: p.area)
        sats = [p for p in members if p is not anchor]
        if len(members) <= 6:
            rel = _star(anchor, sats, gap, net_pins)
        else:
            order = _bfs_order(members, anchor.ref, pair)
            rel = _grid(order, by_ref, gap)

        minx = min(x for x, _y in rel.values())
        miny = min(y for _x, y in rel.values())
        rel = {r: (x - minx, y - miny) for r, (x, y) in rel.items()}
        bw = max(rel[r][0] + by_ref[r].size[0] for r in rel)
        bh = max(rel[r][1] + by_ref[r].size[1] for r in rel)
        blocks.append({"refs": [p.ref for p in members], "rel": rel, "w": bw, "h": bh})

    total_area = sum(b["w"] * b["h"] for b in blocks)
    if not target_width:
        target_width = max(50.0, min(120.0, (total_area ** 0.5) * 1.35))

    _pack_bottom_left(blocks, cluster_gap, target_width)

    positions = {}
    for b in blocks:
        for r, (x, y) in b["rel"].items():
            positions[r] = (margin + b["x"] + x, margin + b["y"] + y)

    all_x1 = max(positions[r][0] + by_ref[r].size[0] for r in positions)
    all_y1 = max(positions[r][1] + by_ref[r].size[1] for r in positions)
    return positions, {
        "clusters": [b["refs"] for b in blocks],
        "total": (all_x1 + margin, all_y1 + margin),
    }
