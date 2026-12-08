"""生成一个 256x256 的电路板图标（纯标准库，不依赖 PIL）。

画法很土但够用：逐像素判断"这个点该是什么颜色"，再手写 PNG 的
zlib 压缩块和 ICO 容器。ICO 支持直接内嵌 PNG（Vista 以后），
所以不用转 BMP。
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

S = 256


def _dist_seg(px, py, x1, y1, x2, y2):
    """点到线段的距离。"""
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
    t = ((px - x1) * dx + (py - y1) * dy) / float(dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return ((px - (x1 + t * dx)) ** 2 + (py - (y1 + t * dy)) ** 2) ** 0.5


def _in_round_rect(x, y, x0, y0, x1, y1, r):
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


TRACES = [
    (70, 78, 128, 78),
    (128, 78, 128, 172),
    (128, 172, 186, 172),
    (128, 125, 78, 125),
    (78, 125, 78, 182),
]
PADS = [(70, 78), (186, 172), (78, 182), (128, 125)]

BOARD = (15, 110, 86, 255)
COPPER = (250, 237, 218, 255)
GOLD = (239, 159, 39, 255)


def pixel(x, y):
    if not _in_round_rect(x, y, 14, 14, 242, 242, 44):
        return (0, 0, 0, 0)
    for px, py in PADS:
        if (x - px) ** 2 + (y - py) ** 2 <= 13 * 13:
            return GOLD
    for x1, y1, x2, y2 in TRACES:
        if _dist_seg(x, y, x1, y1, x2, y2) <= 4.5:
            return COPPER
    return BOARD


def make_png():
    rows = []
    for y in range(S):
        row = bytearray()
        for x in range(S):
            row += bytes(pixel(x, y))
        rows.append(bytes(row))
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", S, S, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9))
            + chunk(b"IEND", b""))


def make_ico(png: bytes) -> bytes:
    header = struct.pack("<HHH", 0, 1, 1)          # reserved, type=icon, count=1
    # width/height 写 0 表示 256
    entry = struct.pack("<BBBBHHII", 0, 0, 0, 0, 1, 32, len(png), 22)
    return header + entry + png


def main():
    here = Path(__file__).resolve().parent          # scripts/
    root = here.parent                              # 项目根
    png = make_png()
    ico = make_ico(png)
    (root / "out" / "icon.png").write_bytes(png)
    (root / "icon.ico").write_bytes(ico)
    print("icon.ico %d bytes" % len(ico))


if __name__ == "__main__":
    main()
