#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 ERC 补丁落到网表，然后一次跑完「重建 → 复查」。

为什么不拆成两个脚本：
    网页服务进程在这台机器上能创建的子进程次数有限（见 src/winproc.py 的说明），
    rebuild 一次、ERC 一次就是两次配额。合成一个脚本，服务只要 spawn 一次，
    剩下的 kicad-cli 都在这个进程里跑。

用法（由 web/app.py 调用，一般不手动跑）：
    python scripts/erc_apply.py out/auto/Board_netlist.json
    补丁从同目录的 _erc_ops.json 读。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import erc_fix  # noqa: E402
import erc_report  # noqa: E402
import rebuild  # noqa: E402


def _emit_result(**kw) -> None:
    print("RESULT " + json.dumps(kw, ensure_ascii=False))


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

    if len(sys.argv) < 2:
        print("用法：python scripts/erc_apply.py <netlist.json>")
        return 2
    net_path = Path(sys.argv[1])
    if not net_path.is_file():
        print("[FAIL] 找不到网表：%s" % net_path)
        return 2

    ops_path = net_path.parent / "_erc_ops.json"
    if not ops_path.is_file():
        print("[FAIL] 找不到补丁文件 _erc_ops.json")
        return 2
    try:
        ops = json.loads(ops_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] 补丁文件读不出来：%s" % exc)
        return 2

    data = json.loads(net_path.read_text(encoding="utf-8"))
    board = (data.get("board") or {}).get("name", "board")
    sch = net_path.parent / (board + ".kicad_sch")

    before = -1
    rpt = sch.with_suffix(".erc.rpt")
    if sch.is_file() and rpt.is_file():
        try:
            findings = erc_report.build_findings(
                sch, rpt.read_text(encoding="utf-8", errors="replace"))
            before = sum(1 for f in findings if f["verdict"] == "must_fix")
        except Exception:  # noqa: BLE001
            before = -1
    print("修复前：必改 %s" % (before if before >= 0 else "未知"))

    good, bad, _stats = erc_fix.validate(data, ops)
    for msg in bad:
        print("  [跳过] %s" % msg)
    if not good:
        print("[FAIL] 补丁没有一条通过校验")
        _emit_result(ok=False, error="补丁没有一条通过校验", before=before)
        return 1

    new, changes = erc_fix.apply(data, good)
    net_path.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
    for c in changes:
        print("  [改动] %s" % c)

    print("重建原理图与 PCB ……")
    sys.argv = ["rebuild.py", str(net_path)]
    rc = rebuild.main()
    if rc != 0:
        print("[FAIL] 重建退出码 %s" % rc)
        _emit_result(ok=False, error="重建失败（退出码 %s）" % rc, before=before)
        return rc

    res = erc_report.analyze(sch)
    if not res.get("ok"):
        print("[FAIL] 重跑 ERC 失败：%s" % (res.get("error") or "")[:200])
        _emit_result(ok=False, error="重跑 ERC 失败", before=before)
        return 1

    after = res["counts"]["must_fix"]
    print("修复后：必改 %d 条（总 %d 条）" % (after, res["total"]))
    if before >= 0:
        print("结论：必改 %d → %d%s" % (
            before, after, "，修好了" if after == 0 else "，还剩 %d 条" % after))
    _emit_result(ok=True, before=before, after=after, total=res["total"],
                 changes=changes, skipped=bad, board=board)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
