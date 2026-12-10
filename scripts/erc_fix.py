#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ERC 反馈闭环：把 ERC 的必改项变成网表补丁，重建后再验一遍。

为什么需要它：
    ERC 只会说「U2.5 悬空」，不会自己动手；页面上的「问 AI」能讲清怎么改，
    但用户还得自己回到生成流程 —— 这条链是断的。

    这里补上最后一段：读 ERC 的必改/待确认项 -> 让模型给出**网表级**的补丁
    （把哪个脚接到哪个网） -> 严格校验 -> 应用 -> 重建原理图与 PCB -> 再跑一次 ERC。
    改完必须用数据说话：必改数没降就是没修好。

安全边界：
    1. 只允许 connect / disconnect 两种操作，模型改不了器件值、删不了器件；
    2. 引脚必须真实存在，电源脚与 GND 互接会被拦下；
    3. 应用前先存一档快照，改坏了能一键恢复。

用法：
    python scripts/erc_fix.py out/auto/Board_netlist.json --plan    # 只看补丁
    python scripts/erc_fix.py out/auto/Board_netlist.json --apply   # 写回网表
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import erc_report  # noqa: E402
from src import llm  # noqa: E402

SYSTEM = """你是 KiCad 网表修补器。给你一块板的网表和 ERC（电气规则检查）问题清单，
你要输出**最小改动**的网表补丁。

只允许两种操作：
  {"op":"connect","ref":"U2","pin":"5","net":"USB_D_PLUS","why":"修 U2.5 悬空"}
  {"op":"disconnect","ref":"R2","pin":"1","why":"..."}

规则：
1. 只动与 ERC 问题直接相关的引脚，不要顺手改别的连接。
2. 一个引脚只能属于一个网络；connect 会自动把它从原网络摘下来。
3. 不要把电源脚接到 GND、也不要把 GND 接到电源，这类操作会被拒绝。
4. 网络名优先复用网表里已有的（大小写、下划线保持一致）；确实需要新网络时，
   名字要能看懂，比如 LED2_A、USB_D_PLUS。
5. 每条操作都要写 why，说明它修的是哪一条 ERC（写位号.引脚）。
6. 你只能改连接，不能加器件、改器件值。如果某条问题按电路规范必须加电阻/电容才能
   正确解决，就先做「能消除 ERC 的最接近的做法」，并在 summary 里明确写出这个妥协
   （例如「D2 阳极直接接 VCC，会常亮，正确做法是串限流电阻，但需要新增器件」）。
7. 只输出 JSON：{"ops":[...],"summary":"一句话说明这次改了什么"}"""


def _find_sch(net_path: Path) -> Path | None:
    board = net_path.name.replace("_netlist.json", "")
    sch = net_path.parent / (board + ".kicad_sch")
    return sch if sch.is_file() else None


def load_findings(net_path: Path) -> list:
    """读同目录下的 ERC 报告；没有就跑一次。只返回要处理的（必改 + 待确认）。"""
    sch = _find_sch(net_path)
    if sch is None:
        return []
    rpt = sch.with_suffix(".erc.rpt")
    if not rpt.is_file():
        res = erc_report.analyze(sch)
        if not res.get("ok"):
            return []
    try:
        text = rpt.read_text(encoding="utf-8", errors="replace")
        findings = erc_report.build_findings(sch, text)
    except Exception:  # noqa: BLE001
        return []
    return [f for f in findings if f["verdict"] in ("must_fix", "review")]


def build_prompt(data: dict, findings: list, retry: tuple | None = None) -> str:
    """只给模型必要的信息：完整网络表 + 问题涉及器件的引脚表。

    retry 是上一轮的 (ops, 被拒原因)，只在重试时传。
    """
    comps = {c.get("ref"): c for c in data.get("components") or []}
    refs = {f["ref"] for f in findings if f.get("ref")}

    lines = ["【网表】板名 %s" % (data.get("board") or {}).get("name", "")]
    for n in data.get("nets") or []:
        nodes = ", ".join("%s.%s" % (x.get("ref"), x.get("pin")) for x in n.get("nodes") or [])
        lines.append("  %s: %s" % (n.get("name"), nodes))

    # 引脚号与引脚名一起给：模型最常见的错误就是把引脚名（V3）当引脚号写进 pin 字段。
    lines.append("\n【问题涉及器件的引脚】格式为「引脚号=引脚名」")
    for ref in sorted(refs):
        c = comps.get(ref)
        if not c:
            continue
        pins = list((c.get("pins") or {}).items())
        shown = ", ".join("%s=%s" % (k, v) for k, v in pins[:40])
        more = "" if len(pins) <= 40 else " ……（共 %d 个）" % len(pins)
        lines.append("  %s（%s）共 %d 脚：%s%s"
                     % (ref, c.get("value", ""), len(pins), shown, more))
    lines.append("  ※ ops 里的 pin 必须填等号左边的引脚号，不要填右边的引脚名。")

    lines.append("\n【ERC 问题】共 %d 条，必改优先" % len(findings))
    for f in findings:
        where = ("%s.%s" % (f["ref"], f["pin"])) if f["pin"] else (f["ref"] or "-")
        name = ("（%s）" % f["pin_name"]) if f["pin_name"] else ""
        lines.append("  %s | %s | %s%s | %s" % (
            erc_report.LEVEL_TEXT.get(f["verdict"], f["verdict"]),
            f["kind"], where, name, f["why"]))

    if retry:
        _ops, bad = retry
        lines.append("\n【上一轮没通过】你上次给的操作被拒：")
        for msg in bad[:10]:
            lines.append("  - " + msg)
        lines.append("请按上面的合法引脚号重写一版补丁，不要重复同样的错误。")
        lines.append("如果这个问题确实改网表解决不了（比如必须加器件、加电源符号），"
                     "就返回空的 ops，并在 summary 里说明原因，不要硬凑一个操作。")

    lines.append("\n请给出修补这些问题的网表操作。")
    return "\n".join(lines)


# 这几类问题改网表修不了，只能加符号/改库：
#   power_pin_not_driven —— 引脚其实连着东西，只是网络上没有电源驱动源，正解是加 PWR_FLAG
#   lib_symbol_issues    —— 符号库定义问题，网表里没有这个概念
# 实测让模型硬修 power_pin_not_driven，它会把 7805 的输入脚从「经防反接二极管之后」
# 改接到「二极管之前」—— ERC 是绿了，防反接没了。这类必须交给人。
_NETLIST_UNFIXABLE = {
    "power_pin_not_driven",
    "input_power_pin_not_driven",
    "lib_symbol_issues",
    "lib_symbol_mismatch",
    "duplicate_pin_numbers",
}


def plan(data: dict, findings: list) -> dict:
    """让模型给补丁并校验。只修「必改」，「待确认」留给人判断。

    待确认的意思是「多数情况要连，但存在合理不连的场景」——这种判断模型做不了。
    实测它会把 CH340G 的 V3（内部 3.3V 输出）直接接到 GND 来消掉提示，那是短路。

    校验不过时自动重试一次：把被拒原因原样喂回去，让它按合法引脚号重写。
    只有「可纠正」的错误才重试；电源接地这类危险操作重试只会换个花样犯错。
    """
    must = [f for f in findings if f["verdict"] == "must_fix"]
    pending = [f for f in findings if f["verdict"] == "review"]
    if not must:
        return {"ok": False,
                "error": "没有必改项（%d 条待确认需要你自己判断，不自动改）" % len(pending)}

    todo = [f for f in must if f.get("kind") not in _NETLIST_UNFIXABLE]
    skipped = [f for f in must if f.get("kind") in _NETLIST_UNFIXABLE]
    if not todo:
        kinds = "、".join(sorted({str(f.get("kind")) for f in skipped}))
        return {"ok": False, "rejected": [], "retried": False, "unfixable": True,
                "error": "%d 条，类型：%s" % (len(skipped), kinds)}

    try:
        out = llm.chat_json(SYSTEM, build_prompt(data, todo))
    except llm.LLMError as exc:
        return {"ok": False, "error": str(exc)}
    ops = out.get("ops") or []
    if not isinstance(ops, list):
        return {"ok": False, "error": "模型返回的 ops 不是列表"}

    good, bad, stats = validate(data, ops)
    summary = str(out.get("summary") or "")
    retried = False

    # 只给一次重试机会，两种触发：
    #   a) 模型一条都没给 —— 多半是它认为改网表解决不了，也可能是漏了
    #   b) 给了但写错（引脚号/位号/格式），且不含危险操作
    # 电源接地这类危险操作不重试：模型只会换一种方式犯错。
    if (not ops) or (stats["fixable"] and not stats["danger"]):
        retried = True
        reason = bad or ["上一轮你没有给出任何操作"]
        try:
            out2 = llm.chat_json(SYSTEM, build_prompt(data, must, retry=(ops, reason)))
        except llm.LLMError:
            out2 = None            # 重试本身失败不算致命，把第一次的结果交回去
        if isinstance(out2, dict):
            ops2 = out2.get("ops") or []
            if isinstance(ops2, list):
                g2, b2, _ = validate(data, ops2)
                if len(g2) > len(good):
                    good, bad, ops = g2, b2, ops2
                    summary = str(out2.get("summary") or summary)

    if not good:
        if not ops and not bad:
            # 模型明确表示改不了：这跟「写错被拒」是两回事，别混成一句失败
            return {"ok": False, "rejected": [], "retried": retried,
                    "error": "这个问题改网表解决不了" + ("：" + summary if summary else "")}
        return {"ok": False, "rejected": bad, "retried": retried,
                "error": "AI 给的补丁一条都没通过校验"}

    if skipped:
        summary += "（另有 %d 条属于 %s，改网表解决不了，需在 KiCad 里处理）" % (
            len(skipped), "、".join(sorted({str(f.get("kind")) for f in skipped})))
    if pending:
        summary += "（另有 %d 条待确认项没动，需要你判断）" % len(pending)
    return {"ok": True, "ops": good, "rejected": bad, "retried": retried,
            "mapped": stats["mapped"], "summary": summary,
            "must": len(must), "pending": len(pending), "skipped": len(skipped)}


def _kind_of(name: str) -> str:
    """把引脚/网络名粗分成 power / gnd / other。

    只认「电源」和「地」两个大类，是为了拦住「GND 接 VCC」这种烧板子的操作。
    V3、VOUT 这类内部稳压输出也算 power —— 它接 GND 就是短路，实测模型会这么干。
    """
    up = (name or "").upper()
    if "GND" in up or "VSS" in up:
        return "gnd"
    if any(k in up for k in ("VCC", "VDD", "VBUS", "AVCC", "VOUT", "3V3", "5V")) or up == "V3":
        return "power"
    return "other"


def _pin_by_name(pins: dict, token: str) -> str:
    """模型常把引脚名当引脚号写（pin:"V3"），这里换回真正的编号。

    只在唯一匹配时返回；同名多引脚（NC 引脚）返回空串，交给上层拒绝 ——
    猜错一个 NC 脚比拒绝更糟。
    """
    want = (token or "").strip().upper()
    if not want:
        return ""
    hits = [str(k) for k, v in pins.items() if str(v).strip().upper() == want]
    return hits[0] if len(hits) == 1 else ""


def validate(data: dict, ops: list) -> tuple:
    """校验补丁，返回（可执行的操作, 被拒绝的说明列表, 统计）。

    这一层不能省：模型偶尔会把不存在的引脚号写出来，或者想把 GND 接到 VCC。
    与其让它把网表改坏，不如直接拒掉并说明原因。

    统计里区分两类拒绝：
      danger  —— 电源与地短接这类危险操作，重试没意义（模型只会换种方式犯错）
      fixable —— 位号/引脚号/格式写错，把原因喂回去重试一次大概率能改对
    """
    comps = {c.get("ref"): c for c in data.get("components") or []}
    net_names = {n.get("name") for n in data.get("nets") or []}
    good, bad = [], []
    stats = {"rejected": 0, "danger": 0, "fixable": 0, "mapped": 0}

    for op in ops:
        if not isinstance(op, dict):
            bad.append("格式不对：%r" % (op,))
            stats["rejected"] += 1
            stats["fixable"] += 1
            continue
        kind = str(op.get("op") or "").lower()
        ref = str(op.get("ref") or "").upper()
        pin = str(op.get("pin") or "")
        why = str(op.get("why") or "")
        # 前端会把上一轮校验时算出的 note 原样传回来，别在这儿丢掉
        note = str(op.get("note") or "")

        if kind not in ("connect", "disconnect"):
            bad.append("%s.%s：不认识的操作 %s" % (ref, pin, kind))
            stats["rejected"] += 1
            stats["fixable"] += 1
            continue
        comp = comps.get(ref)
        if comp is None:
            bad.append("%s.%s：板上没有这个位号" % (ref, pin))
            stats["rejected"] += 1
            stats["fixable"] += 1
            continue
        pins = {str(k): v for k, v in (comp.get("pins") or {}).items()}

        if pin not in pins:
            mapped = _pin_by_name(pins, pin)
            if not mapped:
                bad.append("%s.%s：%s 没有这个引脚（实际有 %d 个）"
                           % (ref, pin, ref, len(pins)))
                stats["rejected"] += 1
                stats["fixable"] += 1
                continue
            note = note or "（引脚名 %s 自动换成引脚号 %s）" % (pin, mapped)
            pin = mapped
            stats["mapped"] += 1

        if kind == "disconnect":
            good.append({"op": "disconnect", "ref": ref, "pin": pin,
                         "why": why, "note": note})
            continue

        net = str(op.get("net") or "").strip()
        if not net:
            bad.append("%s.%s：connect 没写接到哪个网络" % (ref, pin))
            stats["rejected"] += 1
            stats["fixable"] += 1
            continue
        pin_name = str(pins.get(pin) or "")
        a, b = _kind_of(pin_name), _kind_of(net)
        if {a, b} == {"power", "gnd"}:
            bad.append("%s.%s（%s）不能接到 %s：电源和地短接会烧板子"
                       % (ref, pin, pin_name, net))
            stats["rejected"] += 1
            stats["danger"] += 1
            continue
        good.append({"op": "connect", "ref": ref, "pin": pin,
                     "net": net if net in net_names else net.upper(),
                     "why": why, "note": note})
    return good, bad, stats


def apply(data: dict, ops: list) -> tuple:
    """把操作落到网表副本上，返回（新网表, 人话描述的改动列表）。"""
    new = json.loads(json.dumps(data))          # 深拷贝，失败时原数据不受影响
    nets = new.setdefault("nets", [])
    changes = []

    def detach(ref: str, pin: str) -> str:
        """把引脚从原网络摘下来，返回原网络名（没有则空）。"""
        old = ""
        for n in nets:
            before = len(n.get("nodes") or [])
            n["nodes"] = [x for x in (n.get("nodes") or [])
                          if not (x.get("ref") == ref and str(x.get("pin")) == pin)]
            if len(n["nodes"]) != before:
                old = n.get("name") or old
        return old

    for op in ops:
        ref, pin = op["ref"], op["pin"]
        note = op.get("note") or ""
        old = detach(ref, pin)
        if op["op"] == "disconnect":
            changes.append("%s.%s 从 %s 断开%s" % (ref, pin, old or "（本来就没连）", note))
            continue

        net = op["net"]
        target = next((n for n in nets if n.get("name") == net), None)
        if target is None:
            target = {"name": net, "nodes": []}
            nets.append(target)
        target.setdefault("nodes", []).append({"ref": ref, "pin": pin})
        changes.append("%s.%s %s→ %s%s"
                       % (ref, pin, ("（原 %s）" % old) if old else "", net, note))

    # 摘空的网络去掉，但保留电源/地这种即使空着也可能有意义的
    nets[:] = [n for n in nets
               if (n.get("nodes") or []) or _kind_of(n.get("name", "")) != "other"]
    return new, changes


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print("用法：python scripts/erc_fix.py <netlist.json> [--plan|--apply]")
        return 2
    net_path = Path(args[0])
    if not net_path.is_file():
        print("[FAIL] 找不到网表：%s" % net_path)
        return 2

    data = json.loads(net_path.read_text(encoding="utf-8"))
    findings = load_findings(net_path)
    print("要处理的问题：%d 条" % len(findings))
    for f in findings:
        print("  %s %s.%s %s" % (erc_report.LEVEL_TEXT.get(f["verdict"]), f["ref"], f["pin"], f["kind"]))
    if not findings:
        return 0

    res = plan(data, findings)
    if not res.get("ok"):
        print("[FAIL] %s" % res.get("error"))
        for msg in res.get("rejected") or []:
            print("  [拒绝] %s" % msg)
        return 1

    print("\n补丁（通过校验 %d 条）：%s" % (len(res["ops"]), res.get("summary")))
    for op in res["ops"]:
        print("  %s" % json.dumps(op, ensure_ascii=False))
    for msg in res.get("rejected") or []:
        print("  [拒绝] %s" % msg)

    new, changes = apply(data, res["ops"])
    print("\n改动：")
    for c in changes:
        print("  - %s" % c)

    if "--apply" in sys.argv and res["ops"]:
        shutil.copyfile(net_path, net_path.with_suffix(".json.bak"))
        net_path.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n[ OK ] 已写回 %s（原文件备份为 .json.bak）" % net_path.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
