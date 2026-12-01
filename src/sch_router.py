# -*- coding: utf-8 -*-
"""原理图正交布线器。

背景
----
最早的版本用"网络标签"代替导线：每个引脚挂一个同名 label，KiCad 靠名字连通。
电气上正确，但图看起来像清单，不像电路图。

本模块改成真正的导线连接，规则如下：

1. 所有元件排成一行（横向），元件之间留出"逃逸通道"；
2. 每个引脚先沿引脚方向伸出一段短线（stub），再沿同一条水平线横向"逃逸"到
   通道里的专属车道（lane）；不同引脚的车道 x 互不相同 → 竖线永不重叠；
3. 竖线从车道上下走到该网络的"干线高度"（trunk y）；
4. 同一网络的所有竖线由一条水平干线连起来，交点打 junction。

为什么这样能保证不出短路
------------------------
KiCad 里"连接"有两种：线端点落在另一根线上（T 型），或两线端点重合。
两线**十字交叉**不算连接。所以本布线器只允许"横线穿竖线"的交叉，
并显式禁止下面三类冲突：

* 共线重叠（同一 y 的两段横线、同一 x 的两段竖线）
* 线端点落在别的网络的线上（T 型意外连接）
* 端点与端点重合

冲突检查在生成时逐段进行，发现冲突就把干线端点往外挪一格；
最终还会跑一次全局体检，把没解决的冲突作为 warning 抛出来。
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Tuple

GRID = 1.27
LANE_PITCH = 2.54      # 车道间距
TRUNK_PITCH = 3.81     # 干线间距（比车道松一点，方便看）


def snap(v: float, grid: float = GRID) -> float:
    return round(v / grid) * grid


class Seg:
    __slots__ = ("x1", "y1", "x2", "y2", "net")

    def __init__(self, x1, y1, x2, y2, net):
        # 规范化：小的在前
        if x1 > x2 or (x1 == x2 and y1 > y2):
            x1, y1, x2, y2 = x2, y2, x1, y1
        self.x1, self.y1, self.x2, self.y2 = round(x1, 3), round(y1, 3), round(x2, 3), round(y2, 3)
        self.net = net

    @property
    def horizontal(self) -> bool:
        return abs(self.y1 - self.y2) < 1e-6

    @property
    def vertical(self) -> bool:
        return abs(self.x1 - self.x2) < 1e-6

    def endpoints(self):
        return [(self.x1, self.y1), (self.x2, self.y2)]

    def contains_point(self, x, y, strict=True) -> bool:
        """点是否落在这条线段上。strict=True 时端点不算。"""
        if not (self.horizontal or self.vertical):
            return False
        if self.horizontal:
            if abs(y - self.y1) > 1e-6:
                return False
            lo, hi = self.x1, self.x2
            if strict:
                return lo + 1e-6 < x < hi - 1e-6
            return lo - 1e-6 <= x <= hi + 1e-6
        if abs(x - self.x1) > 1e-6:
            return False
        lo, hi = self.y1, self.y2
        if strict:
            return lo + 1e-6 < y < hi - 1e-6
        return lo - 1e-6 <= y <= hi + 1e-6

    def hits(self, other: "Seg") -> str:
        """返回冲突类型；空串表示可以共存。"""
        if self.net == other.net:
            return ""  # 同一网络随便叠，最终会被合并
        # 共线
        if self.horizontal and other.horizontal:
            if abs(self.y1 - other.y1) < 1e-6:
                lo = max(self.x1, other.x1)
                hi = min(self.x2, other.x2)
                if hi >= lo - 1e-6:
                    return "共线重叠"
            return ""
        if self.vertical and other.vertical:
            if abs(self.x1 - other.x1) < 1e-6:
                lo = max(self.y1, other.y1)
                hi = min(self.y2, other.y2)
                if hi >= lo - 1e-6:
                    return "共线重叠"
            return ""
        # 一横一竖：只要交点上出现"端点"，两根线就会真的连通，必须禁止
        h, v = (self, other) if self.horizontal else (other, self)
        if not (h.horizontal and v.vertical):
            return ""
        px, py = v.x1, h.y1
        if not (h.x1 - 1e-6 <= px <= h.x2 + 1e-6):
            return ""
        if not (v.y1 - 1e-6 <= py <= v.y2 + 1e-6):
            return ""
        h_end = any(abs(px - ex) < 1e-6 and abs(py - ey) < 1e-6 for ex, ey in h.endpoints())
        v_end = any(abs(px - ex) < 1e-6 and abs(py - ey) < 1e-6 for ex, ey in v.endpoints())
        if h_end or v_end:
            return "端点落在别的网络上"
        return ""  # 十字交叉，安全（KiCad 里交叉不算连接）


class Router:
    def __init__(self) -> None:
        self.segs: List[Seg] = []
        self.junctions: List[Tuple[float, float]] = []
        self.warnings: List[str] = []

    # ---------------- 基础 ----------------
    def _conflict(self, seg: Seg) -> str:
        for s in self.segs:
            why = seg.hits(s)
            if why:
                return "%s（与 %s 的线段）" % (why, s.net)
        return ""

    def try_add(self, x1, y1, x2, y2, net) -> bool:
        if abs(x1 - x2) < 1e-6 and abs(y1 - y2) < 1e-6:
            return True  # 零长度，忽略
        seg = Seg(x1, y1, x2, y2, net)
        if self._conflict(seg):
            return False
        self.segs.append(seg)
        return True

    def can(self, x1, y1, x2, y2, net) -> bool:
        """只检查这条线能不能放，不落地（用于"两段一起判定再提交"）。"""
        if abs(x1 - x2) < 1e-6 and abs(y1 - y2) < 1e-6:
            return True
        return not self._conflict(Seg(x1, y1, x2, y2, net))

    def add(self, x1, y1, x2, y2, net) -> bool:
        ok = self.try_add(x1, y1, x2, y2, net)
        if not ok:
            self.warnings.append("网络 %s 的线段与已有线冲突，已跳过：(%s,%s)-(%s,%s)"
                                 % (net, x1, y1, x2, y2))
        return ok

    def junction(self, x, y) -> None:
        key = (round(x, 2), round(y, 2))
        if all(abs(key[0] - jx) > 0.01 or abs(key[1] - jy) > 0.01 for jx, jy in self.junctions):
            self.junctions.append((x, y))

    # ---------------- 布线 ----------------
    def route_net(self, name: str, pins: List[dict], trunk_y: float) -> None:
        """pins: [{"x":车道x, "y":引脚所在 y, "face":"L/R/U/D"}]，trunk_y 为干线高度。

        每个引脚：从 (x, y) 竖直走到 (x, trunk_y)，再由干线横向串起来。
        """
        if not pins:
            return
        xs = sorted({round(p["x"], 3) for p in pins})

        # 1) 竖线
        for p in pins:
            x, y = p["x"], p["y"]
            if abs(y - trunk_y) < 1e-6:
                continue  # 引脚正好在干线上
            ok = self.add(x, y, x, trunk_y, name)
            if not ok:
                # 极端情况：这条竖线撞了，尝试改成横向错开一格再下
                alt = snap(x + LANE_PITCH if p.get("face") in ("L", "D") else x - LANE_PITCH)
                if self.try_add(x, y, alt, y, name) and self.try_add(alt, y, alt, trunk_y, name):
                    self.junction(alt, trunk_y)
                    xs.append(round(alt, 3))
                    xs = sorted(set(xs))
                    continue
                self.warnings.append("网络 %s 的引脚 (%s,%s) 连不到干线" % (name, x, y))
                continue
            self.junction(x, trunk_y)

        # 2) 干线（端点冲突就往外挪）
        if len(xs) < 2:
            return
        lo, hi = xs[0], xs[-1]
        for _ in range(12):
            if not self._conflict(Seg(lo, trunk_y, hi, trunk_y, name)):
                break
            lo -= TRUNK_PITCH
            hi += TRUNK_PITCH
        ok = self.add(lo, trunk_y, hi, trunk_y, name)
        if not ok:
            self.warnings.append("网络 %s 的干线放不下（冲突太多）" % name)

    # ---------------- 体检 ----------------
    def audit(self) -> List[str]:
        """全局复查：不同网络之间是否还有不该有的连接点。"""
        problems = []
        for i, a in enumerate(self.segs):
            for b in self.segs[i + 1:]:
                why = a.hits(b)
                if why:
                    problems.append("段冲突：%s ↔ %s（%s）" % (a.net, b.net, why))
        return problems
