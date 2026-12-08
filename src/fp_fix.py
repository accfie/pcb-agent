"""封装名纠错：模型会把供应商料号写错或记混，用 KiCad 封装库做模糊匹配。

真实案例：BOM 里写 `Connector_USB:USB_Mini-B_Wuerth_5487900470_Horizontal`，
KiCad 8 库里只有 `USB_Mini-B_Wuerth_65100516121_Horizontal`（5487900470 是
Wuerth 另一个料号）。名字差一个数字，`socket` 直接找不到文件，结果是这颗
USB 座被静默跳过 —— 原理图上有它、PCB 上没有，板子做出来不能下载程序。

符号名早就有 `suggest()` 兜底，封装名一直没有，这里是补上另一半。
"""
from __future__ import annotations

import difflib
from pathlib import Path
from typing import Dict, List, Optional


def locate_footprints_dir() -> Optional[Path]:
    from . import kicad_env

    root = kicad_env.find_kicad_root()
    if not root:
        return None
    candidate = root / "share" / "kicad" / "footprints"
    return candidate if candidate.is_dir() else None


def _lib_names(fp_dir: Path) -> List[str]:
    return sorted(p.name[:-len(".pretty")] for p in fp_dir.glob("*.pretty"))


def _footprint_names(pretty: Path) -> List[str]:
    return sorted(p.stem for p in pretty.glob("*.kicad_mod"))


def fix_footprints(netlist: dict, fp_dir: Optional[Path] = None,
                   cutoff: float = 0.55) -> List[str]:
    """原地修正 netlist 里的 footprint 字段，返回说明列表。

    两级纠错：先纠库名（`USB:xxx` -> `Connector_USB:xxx`），再纠封装名
    （料号写错）。两步都不猜太远——`cutoff` 以下宁可报错也不硬改，因为
    封装错了比缺封装更危险（焊盘数和间距全错，做出来焊不上）。
    """
    notes: List[str] = []
    root = fp_dir or locate_footprints_dir()
    if root is None:
        return ["[封装检查] 找不到 KiCad 封装库目录（<KiCad>/share/kicad/footprints），已跳过"]

    libs = _lib_names(root)
    cache: Dict[str, List[str]] = {}

    for comp in netlist.get("components", []):
        ref = comp.get("ref", "?")
        sid = str(comp.get("footprint", "")).strip()
        if not sid:
            notes.append("[封装缺失] %s 没写 footprint 字段，PCB 上会被跳过" % ref)
            continue
        if ":" not in sid:
            notes.append("[封装缺失] %s 的 %s 少了库前缀（应为 库名:封装名）" % (ref, sid))
            continue

        lib, name = sid.split(":", 1)
        pretty = root / ("%s.pretty" % lib)
        if not pretty.is_dir():
            fixed_lib = difflib.get_close_matches(lib, libs, n=1, cutoff=cutoff)
            if not fixed_lib:
                notes.append("[封装缺失] %s 的库 %s 不存在，也找不到相似库" % (ref, lib))
                continue
            lib = fixed_lib[0]
            pretty = root / ("%s.pretty" % lib)
            comp["footprint"] = "%s:%s" % (lib, name)
            notes.append("[修正] %s 的封装库 %s -> %s" % (ref, sid.split(":")[0], lib))

        if (pretty / ("%s.kicad_mod" % name)).exists():
            continue

        if lib not in cache:
            cache[lib] = _footprint_names(pretty)
        best = difflib.get_close_matches(name, cache[lib], n=1, cutoff=cutoff)
        if best:
            comp["footprint"] = "%s:%s" % (lib, best[0])
            notes.append(
                "[修正] %s 的封装 %s 库里没有，改成最接近的 %s"
                % (ref, name, best[0])
            )
        else:
            notes.append(
                "[封装缺失] %s 的 %s 在 %s 库里没有，也找不到相似项"
                % (ref, name, lib)
            )
    return notes
