"""两層网格迷宫布线（纯 Python，不依赖 pcbnew）。

为什么自己写：原来的"全部往下汇到一根干线"只在单行布局下成立。一旦元件摊成二维，
就必须让路由器自己找路。这里用最经典的**网格 A\\***：

- 布线区切成 0.5 mm 网格，两个铜层（F.Cu / B.Cu）各一张占用表；
- 只走横竖（曼哈顿），换层打过孔，过孔代价 14 格（≈7 mm），避免为省两格到处打孔；
- **同网络可复用自己已有的铜**（代价 0），不同网络互斥；
- 每布完一条，把路径格子标记为该网络，后续网络自然绕开。

间距是算过的：格距 0.5 mm、线宽 0.25 mm → 相邻两根线的铜边距 0.25 mm ≥ 0.2 mm 规则，
所以**相邻格并行不算短路**；但过孔直径 0.6 mm，必须把周围一圈也占掉，否则 DRC 会报。
"""
from __future__ import annotations

import heapq
import math
from collections import defaultdict

# 层编号：0 = F.Cu，1 = B.Cu
LAYERS = (0, 1)


class Router:
    def __init__(self, width, height, pitch=0.5, clearance=0.2, track=0.25,
                 via_d=0.6, via_drill=0.3, margin=1.2, via_cost=14, layer_cost=(1.0, 1.0)):
        self.pitch = pitch
        self.clearance = clearance
        self.track = track
        self.via_d = via_d
        self.via_drill = via_drill
        self.via_cost = via_cost
        self.x0 = margin
        self.y0 = margin
        self.nx = max(4, int((width - 2 * margin) / pitch) + 1)
        self.ny = max(4, int((height - 2 * margin) / pitch) + 1)
        # pad：焊盘占位（只挡别的网络）；occ：走线/过孔占位
        self.pad = [dict(), dict()]      # 走线用（按 间距+半线宽 放大）
        self.pad_via = [dict(), dict()]  # 过孔用（孔到孔更严，放大更多）
        self.occ = [dict(), dict()]
        # copper：只记"真的有铜"的格子（焊盘、已提交的走线、扇出线）。
        # occ 是会骗人的：为了给焊盘留出口，我们提前把走廊格标成本网络，
        # 但那里并没有线。补布时若拿 occ 当铜，就会从一段悬空走廊起步，
        # 拉 0.5 mm 接到焊盘就报"连通"，DRC 却报未连接（实测 USB D- 就这样）。
        self.copper = [dict(), dict()]
        self.missed = []
        self.pads = []          # (x, y, w, h, net, layers) 真实几何
        self.layer_cost = layer_cost
        self.pad_grow = clearance + track / 2.0

    # ---------- 坐标 ----------
    def cell_at(self, x, y):
        i = int(round((x - self.x0) / self.pitch))
        j = int(round((y - self.y0) / self.pitch))
        return (min(max(i, 0), self.nx - 1), min(max(j, 0), self.ny - 1))

    def point(self, cell):
        return (self.x0 + cell[0] * self.pitch, self.y0 + cell[1] * self.pitch)

    def inside(self, cell):
        return 0 <= cell[0] < self.nx and 0 <= cell[1] < self.ny

    # ---------- 占位 ----------
    def free_for(self, layer, cell, net):
        if not self.inside(cell):
            return False
        o = self.occ[layer].get(cell)
        if o is not None and o != net:
            return False
        p = self.pad[layer].get(cell)
        if p is not None and p != net:
            return False
        return True

    def block_pad(self, x, y, w, h, net, layers):
        """把一个焊盘（矩形，中心 x,y）占掉，边距按 间距+线宽/2 放大。"""
        self.pads.append((x, y, w, h, net, tuple(layers)))
        grow = self.pad_grow
        x1, x2 = x - w / 2.0 - grow, x + w / 2.0 + grow
        y1, y2 = y - h / 2.0 - grow, y + h / 2.0 + grow
        # 这里必须用 ceil/floor（格子中心落在矩形内），不能四舍五入：
        # 四舍五入会多占一格，把邻居焊盘的格子标成自己的网络，
        # 路由器随后"合法"地压到邻居焊盘上（实测间隙 0.19mm）。
        i1 = int(math.ceil((x1 - self.x0) / self.pitch - 1e-9))
        i2 = int(math.floor((x2 - self.x0) / self.pitch + 1e-9))
        j1 = int(math.ceil((y1 - self.y0) / self.pitch - 1e-9))
        j2 = int(math.floor((y2 - self.y0) / self.pitch + 1e-9))
        # 过孔版本再放大一圈（孔到孔间距比铜皮间距严）
        g2 = self.clearance + self.via_d / 2.0
        a1 = int(math.ceil((x - w / 2.0 - g2 - self.x0) / self.pitch - 1e-9))
        a2 = int(math.floor((x + w / 2.0 + g2 - self.x0) / self.pitch + 1e-9))
        b1 = int(math.ceil((y - h / 2.0 - g2 - self.y0) / self.pitch - 1e-9))
        b2 = int(math.floor((y + h / 2.0 + g2 - self.y0) / self.pitch + 1e-9))
        for layer in layers:
            for i in range(min(i1, i2), max(i1, i2) + 1):
                for j in range(min(j1, j2), max(j1, j2) + 1):
                    c = (i, j)
                    if self.free_for(layer, c, net):
                        self.pad[layer][c] = net
            for i in range(min(a1, a2), max(a1, a2) + 1):
                for j in range(min(b1, b2), max(b1, b2) + 1):
                    self.pad_via[layer][(i, j)] = net

    def mark_segment(self, x1, y1, x2, y2, net, layer, half_width=None,
                     to_copper=False):
        """把一条线段经过的格子标为该网络（用于扇出线）。

        扇出线常常落在非栅格的坐标上（焊盘中心不在栅格上），所以不能只标
        "最近的一格"：平行的走线可能正好在另一侧 0.25 mm 处，铜边距就是 0。
        这里按真实几何来标——凡是格心到这条线小于 half_width 的格子都占掉，
        half_width 默认取 间距 + 线宽/2。
        """
        if half_width is None:
            half_width = self.clearance + self.track / 2.0
        n = max(1, int(round(max(abs(x2 - x1), abs(y2 - y1)) / (self.pitch / 2))))
        for k in range(n + 1):
            x = x1 + (x2 - x1) * k / n
            y = y1 + (y2 - y1) * k / n
            i0, j0 = self.cell_at(x, y)
            span = int(half_width / self.pitch) + 1
            for di in range(-span, span + 1):
                for dj in range(-span, span + 1):
                    c = (i0 + di, j0 + dj)
                    if not self.inside(c):
                        continue
                    cx = self.x0 + c[0] * self.pitch
                    cy = self.y0 + c[1] * self.pitch
                    # 点到线段（只考虑横竖两种）的垂直距离
                    if abs(x2 - x1) >= abs(y2 - y1):
                        d = abs(cy - y)
                        along = min(x1, x2) - half_width <= cx <= max(x1, x2) + half_width
                    else:
                        d = abs(cx - x)
                        along = min(y1, y2) - half_width <= cy <= max(y1, y2) + half_width
                    if d <= half_width + 1e-9 and along and self.free_for(layer, c, net):
                        self.occ[layer][c] = net
                        if to_copper:
                            self.copper[layer][c] = net

    def _pad_gap(self, cx, cy, need):
        """格心到"别的网络的焊盘"的最小距离；小于 need 就返回 False。"""
        for (px, py, pw, ph, pnet, players) in self.pads:
            if pnet == need:
                continue
            if 0 not in players:
                continue
            dx = max(abs(cx - px) - pw / 2.0, 0.0)
            dy = max(abs(cy - py) - ph / 2.0, 0.0)
            if (dx * dx + dy * dy) ** 0.5 < self.clearance + self.track / 2.0 - 1e-6:
                return False
        return True

    def corridor_free(self, x1, y1, x2, y2, net, layer=0, half_width=None):
        """整条走廊（按真实几何带宽）能不能给这个网络用。

        只检查终点是不够的：两条从不同元件引出的扇出线会在中途十字相交，
        各自都"终点可用"，画出来却贴在一起。
        """
        if half_width is None:
            half_width = self.clearance + self.track / 2.0
        n = max(1, int(round(max(abs(x2 - x1), abs(y2 - y1)) / (self.pitch / 2))))
        for k in range(n + 1):
            x = x1 + (x2 - x1) * k / n
            y = y1 + (y2 - y1) * k / n
            i0, j0 = self.cell_at(x, y)
            span = int(half_width / self.pitch) + 1
            for di in range(-span, span + 1):
                for dj in range(-span, span + 1):
                    c = (i0 + di, j0 + dj)
                    if not self.inside(c):
                        continue
                    cx = self.x0 + c[0] * self.pitch
                    cy = self.y0 + c[1] * self.pitch
                    if abs(x2 - x1) >= abs(y2 - y1):
                        d = abs(cy - y)
                        along = min(x1, x2) - half_width <= cx <= max(x1, x2) + half_width
                    else:
                        d = abs(cx - x)
                        along = min(y1, y2) - half_width <= cy <= max(y1, y2) + half_width
                    if d > half_width + 1e-9 or not along:
                        continue
                    # 走线占位用格子表，焊盘用精确几何：
                    # 焊盘占位表是按"间距+半线宽"放大的矩形，0.65 mm 间距的
                    # 连接器会被它判成"无路可走"，而实际铜皮间隙正好合规。
                    if self.occ[layer].get(c) not in (None, net):
                        return False
                    if not self._pad_gap(cx, cy, net):
                        return False
        return True

    def _via_ok(self, cell, net):
        # 过孔直径 0.6 → 半径 0.3，加上间距 0.2 和线半宽 0.125，需占 1 格半径
        for layer in LAYERS:
            if not self.free_for(layer, cell, net):
                return False
            # 焊盘占位里不能打过孔，同网络也不行（同心钻孔会报 hole_near_hole），
            # 所以这里用的是放大更多的 pad_via 表。
            if self.pad_via[layer].get(cell) is not None:
                return False
            i, j = cell
            for di in (-1, 0, 1):
                for dj in (-1, 0, 1):
                    if not self.free_for(layer, (i + di, j + dj), net):
                        return False
        return True

    def place_via(self, cell, net):
        """在指定格打一个缝合过孔（用于 SMD 地焊盘接到底层地平面）。"""
        if not self._via_ok(cell, net):
            return False
        self._commit(net, [(0, cell[0], cell[1]), (1, cell[0], cell[1])])
        return True

    # ---------- A* ----------
    def _astar(self, net, sources, goals, limit=1500000, dual=None, relaxed=False):
        goal_set = set(goals)
        dual = dual or set()

        def h(c):
            return min(abs(c[0] - g[0]) + abs(c[1] - g[1]) for g in goal_set)

        gscore = {}
        prev = {}
        heap = []
        for layer, cell in sources:
            if not self.free_for(layer, cell, net):
                continue
            key = (layer, cell)
            if key in gscore:
                continue
            gscore[key] = 0
            prev[key] = None
            heapq.heappush(heap, (h(cell), 0, layer, cell[0], cell[1]))

        if not heap:
            return None

        expanded = 0
        while heap:
            _f, g, layer, i, j = heapq.heappop(heap)
            key = (layer, (i, j))
            if g > gscore.get(key, 1 << 30):
                continue
            # SMD 焊盘只能从顶层收线（否则要过孔，会判未连接）；
            # 通孔焊盘贯通两层，从底层收也算连通 —— dual 里的格两层都收。
            if (i, j) in goal_set and (layer == 0 or (i, j) in dual):
                path = [(layer, i, j)]
                p = prev[key]
                while p is not None:
                    path.append((p[0], p[1][0], p[1][1]))
                    p = prev[p]
                path.reverse()
                return path
            expanded += 1
            if expanded > limit:
                return None

            # 同层四邻
            for di, dj in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                c = (i + di, j + dj)
                if relaxed:
                    okcell = self._cell_ok_exact(layer, c, net)
                else:
                    okcell = self.free_for(layer, c, net)
                if not okcell:
                    continue
                nk = (layer, c)
                ng = g + self.layer_cost[layer]
                if ng < gscore.get(nk, 1 << 30):
                    gscore[nk] = ng
                    prev[nk] = key
                    heapq.heappush(heap, (ng + h(c), ng, layer, c[0], c[1]))
            # 换层
            if not relaxed and self._via_ok((i, j), net):
                other = 1 - layer
                nk = (other, (i, j))
                ng = g + self.via_cost
                if ng < gscore.get(nk, 1 << 30):
                    gscore[nk] = ng
                    prev[nk] = key
                    heapq.heappush(heap, (ng + h((i, j)), ng, other, i, j))
        return None

    # ---------- 提交 ----------
    def _commit(self, net, path):
        for layer, i, j in path:
            c = (i, j)
            if self.free_for(layer, c, net):
                self.occ[layer][c] = net
                self.copper[layer][c] = net
        # 换层处打过孔：占满一圈
        for k in range(1, len(path)):
            if path[k][0] != path[k - 1][0]:
                c = (path[k][1], path[k][2])
                for layer in LAYERS:
                    i, j = c
                    for di in (-1, 0, 1):
                        for dj in (-1, 0, 1):
                            cc = (i + di, j + dj)
                            if self.inside(cc) and self.free_for(layer, cc, net):
                                self.occ[layer][cc] = net

    def _to_segments(self, path):
        segs, vias = [], []
        run_start = path[0]
        for k in range(1, len(path)):
            layer, i, j = path[k]
            pl, pi, pj = path[k - 1]
            if layer != pl:
                if run_start != path[k - 1]:
                    a = self.point((run_start[1], run_start[2]))
                    b = self.point((pi, pj))
                    segs.append((a[0], a[1], b[0], b[1], run_start[0]))
                vias.append(self.point((i, j)))
                run_start = path[k]
                continue
            # 同层：如果把方向掰弯了，就结算上一段
            if k + 1 < len(path):
                nl, ni, nj = path[k + 1]
            else:
                nl, ni, nj = layer, i, j
            d1 = (i - pi, j - pj)
            d2 = (ni - i, nj - j)
            if nl != layer or d1 != d2:
                a = self.point((run_start[1], run_start[2]))
                b = self.point((i, j))
                if a != b:
                    segs.append((a[0], a[1], b[0], b[1], run_start[0]))
                run_start = path[k]
        a = self.point((run_start[1], run_start[2]))
        b = self.point((path[-1][1], path[-1][2]))
        if a != b:
            segs.append((a[0], a[1], b[0], b[1], run_start[0]))
        return segs, vias

    def _cell_ok_exact(self, layer, cell, net):
        """宽松判定：走线用格子表，焊盘用真实几何。

        格子表是按"间距+半线宽"放大的矩形，在细间距器件附近会把本来
        正好合规的缝判成不可用。补布时用精确距离再试一次。
        """
        if not self.inside(cell):
            return False
        if self.occ[layer].get(cell) not in (None, net):
            return False
        cx = self.x0 + cell[0] * self.pitch
        cy = self.y0 + cell[1] * self.pitch
        return self._pad_gap(cx, cy, net)

    def route_one(self, net, target, dual=None, relaxed=False):
        """从该网络**已有的铜**出发，补布到一个还没连上的引脚格。"""
        sources = [(layer, c) for layer in LAYERS
                   for c, own in self.copper[layer].items() if own == net]
        if not sources:
            return None
        path = self._astar(net, sources, [target])
        if path is None:
            return None
        self._commit(net, path)
        return self._to_segments(path)

    def route_l(self, net, a, b):
        """最后手段：两点之间试"一横一竖"的 L 形走法（两种拐角 × 两个层）。

        迷宫 A* 找的是"格子连通"，一旦某片区域被占满就只能放弃；
        而实际布线里，一个直角的短接往往还是走得通的。
        """
        for corner in ((b[0], a[1]), (a[0], b[1])):
            for layer in LAYERS:
                cells = []
                ok = True
                for src, dst in ((a, corner), (corner, b)):
                    steps = max(abs(dst[0] - src[0]), abs(dst[1] - src[1]))
                    sx = (dst[0] > src[0]) - (dst[0] < src[0])
                    sy = (dst[1] > src[1]) - (dst[1] < src[1])
                    for k in range(steps + 1):
                        c = (src[0] + sx * k, src[1] + sy * k)
                        if not self._cell_ok_exact(layer, c, net):
                            ok = False
                            break
                        cells.append((layer, c[0], c[1]))
                    if not ok:
                        break
                if ok:
                    self._commit(net, cells)
                    segs, vias = self._to_segments(cells)
                    return segs, vias
        return None

    # ---------- 对一条网络布线 ----------
    def _dump_blocked(self, net, target):
        """调试：打印某个接不进去的引脚格周围是谁占着。"""
        i, j = target
        x, y = self.point(target)
        print("[dbg] %s 目标格 (%d,%d) = (%.2f, %.2f) 走不进去" % (net, i, j, x, y))
        for layer in LAYERS:
            for di, dj, tag in ((0, 0, "self"), (1, 0, "R"), (-1, 0, "L"),
                                (0, 1, "B"), (0, -1, "T")):
                c = (i + di, j + dj)
                if not self.inside(c):
                    continue
                o = self.occ[layer].get(c)
                p = self.pad[layer].get(c)
                print("       L%d %-4s occ=%-8s pad=%-8s" % (layer, tag, o or "-", p or "-"))

    def route_net(self, net, cells, dual=None):
        """cells：该网络所有引脚的访问格（(i,j) 列表）。返回线段与过孔。"""
        cells = list(dict.fromkeys(cells))
        if len(cells) < 2:
            return {"segments": [], "vias": [], "missed": 0}

        # 从离重心最近的那个脚起步
        cx = sum(c[0] for c in cells) / len(cells)
        cy = sum(c[1] for c in cells) / len(cells)
        first = min(cells, key=lambda c: abs(c[0] - cx) + abs(c[1] - cy))
        connected = [first]
        todo = [c for c in cells if c != first]

        segs, vias = [], []
        missed = 0
        while todo:
            # 每次挑"离已连通部分最近"的那个脚去连，少绕路
            def dist(c):
                return min(abs(c[0] - k[0]) + abs(c[1] - k[1]) for k in connected)
            todo.sort(key=dist)
            target = todo[0]
            # 只从顶层起步，同理：底层起点没有过孔接到焊盘
            sources = [(0, c) for c in connected]
            path = self._astar(net, sources, [target], dual=dual)
            if path is None:
                missed += 1
                import os as _os
                if _os.environ.get("PCB_DEBUG"):
                    self._dump_blocked(net, target)
                todo.pop(0)
                continue
            self._commit(net, path)
            s, v = self._to_segments(path)
            segs.extend(s)
            vias.extend(v)
            connected.append(target)
            todo.pop(0)

        if missed:
            self.missed.append((net, missed))
        return {"segments": segs, "vias": vias, "missed": missed,
                "missed_cells": [c for c in cells if c not in connected]}
