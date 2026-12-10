# -*- coding: utf-8 -*-
"""PCB Agent 的本地网页界面（只用标准库，无需额外安装）。

双击 `一键网页版.bat` 启动，浏览器会自动打开 http://localhost:8765

后端职责：
  1. 提供单页界面
  2. 接收需求后启动子进程跑 scripts/auto_run.py，实时把日志推给前端
  3. 列出本次生成的产物并允许下载 / 预览

没有引入 Flask/FastAPI，是为了不增加安装步骤——课程环境里 pip 装包经常是最大的坑。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out" / "auto"
VERSIONS = ROOT / "out" / "versions"
STATE_FILE = ROOT / "out" / ".state.json"
WEB = ROOT / "web"
PORT_DEFAULT = 8765

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import erc_fix  # noqa: E402  （ERC 反馈闭环：网表补丁）
import erc_report  # noqa: E402  （ERC 检查逻辑与命令行共用一份）
import sch_marks  # noqa: E402  （ERC 问题点 -> 原理图坐标）
from src import kicad_env, llm, netlist_check, winproc  # noqa: E402

# pythonw.exe 没有控制台，sys.stdout / sys.stderr 是 None，任何 print 都会直接抛
# AttributeError 把服务打死。有控制台就照常打印，没有就写日志文件，出问题还能翻。
#
# 这里必须用 os.dup2 真正把 **文件描述符 1/2** 指到日志上，而不只是替换 sys.stdout：
# 子进程继承的是 OS 句柄，pythonw 下 fd 1/2 是无效的，继承过去会让 CreateProcess
# 直接失败（返回 5），表现就是「第一次 kicad-cli 之后再也起不了子进程」。
if sys.stdout is None or sys.stderr is None:
    _LOG = ROOT / "out" / "web.log"
    _LOG.parent.mkdir(parents=True, exist_ok=True)
    _fh = open(_LOG, "a", encoding="utf-8", buffering=1)
    try:
        os.dup2(_fh.fileno(), 1)
        os.dup2(_fh.fileno(), 2)
    except OSError:
        pass
    if sys.stdout is None:
        sys.stdout = _fh
    if sys.stderr is None:
        sys.stderr = _fh

# 全局运行状态（单任务，够用）
STATE = {
    "state": "idle",          # idle | running | done | error
    "requirement": "",
    "lines": [],
    "started": 0.0,
    "finished": 0.0,
    "artifacts": [],
    "error": "",
    "task_count": 0,          # 本进程已完成的任务数（见 _spawn_hint）
}
LOCK = threading.Lock()


def _py() -> str:
    """优先用项目自带的虚拟环境。"""
    venv = ROOT / ".venv" / "Scripts" / "python.exe"
    return str(venv) if venv.exists() else sys.executable


def _pyw() -> str:
    """无控制台的解释器：重启自己时用它，免得闪黑框。"""
    venv = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    return str(venv) if venv.exists() else _py()


def _restart_soon() -> None:
    """重启自己：先拉起新进程，再退出，把端口让出去。

    为什么需要它：旧进程占着 8765 时，用户双击图标是**重启不了的** ——
    新进程一看「已经有服务在跑」就直接退出，页面还是旧的。所以必须由旧进程
    主动让位，这也是「重启也没用」的真正原因。
    """
    time.sleep(0.6)                     # 先把 HTTP 响应发回去，别让页面等超时
    try:
        # 用 ShellExecute 而不是 subprocess：前者由资源管理器（shell）去创建进程，
        # 新进程既不在本进程的作业对象里，也不继承本进程的句柄。用 Popen 拉起来的
        # 新进程会继承旧进程的作业/句柄状态，实测照样「跑不了子进程」。
        import ctypes

        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "open", _pyw(), '"%s"' % (ROOT / "web" / "app.py"), str(ROOT), 0)
        if rc <= 32:
            raise OSError("ShellExecuteW 返回 %d" % rc)
    except Exception as exc:  # noqa: BLE001
        # 拉不起来就**不要退出**：服务活着用户还能继续用，退出了页面就彻底打不开
        print("[restart] 拉起新进程失败：%r" % (exc,), flush=True)
        return
    time.sleep(0.6)
    os._exit(0)                         # 不走清理：新进程会接着用同一份产物


def _collect_artifacts(since: float) -> list:
    """取本次运行产生的文件（按修改时间过滤）。"""
    if not OUT.is_dir():
        return []
    items = []
    for p in sorted(OUT.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not p.is_file() or p.name.startswith("_"):
            continue
        st = p.stat()
        if st.st_mtime < since - 2:
            continue
        kind = {
            ".pdf": "pdf",
            ".kicad_sch": "kicad",
            ".kicad_pcb": "pcb",
            ".json": "json",
            ".csv": "csv",
            ".md": "md",
            ".net": "net",
        }.get(p.suffix.lower(), "file")
        items.append(
            {
                "name": p.name,
                "kind": kind,
                "size": st.st_size,
                "url": "/api/file?name=%s" % quote(p.name),
            }
        )
    order = {"pdf": 0, "kicad": 1, "pcb": 2, "md": 3, "csv": 4, "json": 5}
    items.sort(key=lambda x: order.get(x["kind"], 9))
    return items


def run_pipeline(requirement: str) -> None:
    """在子进程里跑全自动流水线，逐行收集输出。"""
    if _over_quota():
        return
    started = time.time()
    with LOCK:
        STATE.update(
            state="running",
            requirement=requirement,
            lines=[],
            started=started,
            finished=0.0,
            artifacts=[],
            error="",
        )

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    cmd = [_py(), str(ROOT / "scripts" / "auto_run.py"), requirement]
    ok = False
    try:
        # shell=True：同 _run_rebuild 的原因，直接启动会让服务进程在跑完 pcbnew
        # 之后再也起不了任何子进程。
        proc = subprocess.Popen(
            subprocess.list2cmdline(cmd),
            shell=True,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            bufsize=1,
            **winproc.hidden(),
        )
        assert proc.stdout is not None
        print("[web] 子进程已启动 pid=%s" % proc.pid)
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with LOCK:
                STATE["lines"].append(line)
                if len(STATE["lines"]) > 4000:
                    del STATE["lines"][:1000]
        proc.wait()
        print("[web] 子进程退出 rc=%s，读到 %d 行" % (proc.returncode, len(STATE["lines"])))
        ok = proc.returncode == 0
        if not ok:
            with LOCK:
                STATE["error"] = "流水线退出码 %d" % proc.returncode
    except Exception as exc:  # noqa: BLE001
        ok = False
        with LOCK:
            STATE["error"] = "启动失败：%s" % exc

    arts = _collect_artifacts(started)
    if ok:
        try:
            net = _current_netlist()
            if net is not None:
                _snapshot(_board_of(net), "生成：%s" % requirement)
        except Exception:  # noqa: BLE001
            pass
    with LOCK:
        STATE["artifacts"] = arts
        STATE["finished"] = time.time()
        STATE["state"] = "done" if ok and arts else "error"
        if STATE["state"] == "error" and not STATE["error"]:
            STATE["error"] = "没有生成文件，请看上面的日志"

    _save_state()


def _save_state() -> None:
    """把当前状态写到磁盘，供重启后的新进程接手。

    每完成一个任务都会换一个新服务进程（原因见 _restart_service），
    不落盘的话页面刷新后结果就没了。
    """
    with LOCK:
        snap = {k: STATE[k] for k in
                ("state", "requirement", "started", "finished", "artifacts", "error")}
        snap["lines"] = STATE["lines"][-800:]
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    with LOCK:
        STATE.update({k: d.get(k, STATE[k]) for k in
                      ("state", "requirement", "started", "finished",
                       "artifacts", "error", "lines")})
        if STATE["state"] == "running":
            STATE["state"] = "error"
            STATE["error"] = "服务重启，上一轮任务被中断"


def _spawn_hint() -> str:
    return ("这个服务进程启动子进程失败了。请双击桌面上的 PCB Agent 图标重启服务"
            "（结果已保存，不会丢），然后重试。")


# 根因已修（见 src/winproc.py：pythonw 下必须给子进程 stdin=DEVNULL，否则跑完
# 一次 kicad-cli 之后就再也 CreateProcess 不了）。修完实测同一进程连跑 8 次 ERC
# 全正常，所以上限从 5 提到 30 —— 留个保险丝，避免真出别的问题时无限累积。
MAX_TASKS_PER_PROCESS = 30


def _over_quota() -> bool:
    """任务开始前检查配额；超了就直接给出可操作的提示。"""
    with LOCK:
        used = STATE["task_count"]
        if used < MAX_TASKS_PER_PROCESS:
            STATE["task_count"] = used + 1
            return False
        STATE.update(state="error", error="请重启服务后重试",
                     lines=["[FAIL] " + _spawn_hint(),
                            "",
                            "       本次已跑 %d 次（上限 %d）。重启服务后可以继续，"
                            "已有产物和版本都在磁盘上，不会丢。"
                            % (used, MAX_TASKS_PER_PROCESS)],
                     finished=time.time())
    _save_state()
    return True


def _current_netlist():
    """取最近一次生成的连接关系 JSON。改参数改的就是它。"""
    files = sorted(OUT.glob("*_netlist.json"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


# PCB 预览图放单独目录，避免混进 out/auto 被当成产物收集
PREVIEW_DIR = ROOT / "out" / ".preview"

# 只导单层：两层一起导时底层铺铜会整块盖在顶层上面，什么都看不见
PCB_LAYERS = {
    "top": "F.Cu,F.Silkscreen,Edge.Cuts",
    "bottom": "B.Cu,B.Silkscreen,Edge.Cuts",
}


def _current_pcb():
    """当前这块板的 pcb 路径与板名。"""
    net = _current_netlist()
    if net is None:
        return None, None
    board = net.stem.replace("_netlist", "")
    pcb = OUT / (board + ".kicad_pcb")
    return (pcb, board) if pcb.is_file() else (None, None)


def _pcb_svg(side: str = "top"):
    """把当前 PCB 导成 SVG，供网页内嵌预览。

    用 kicad-cli 直接导（0.8 秒），不引入任何前端库。缓存按 mtime 判失效：
    PCB 被重建过就重导，否则直接复用上次的文件。底层视图加 --mirror，
    这样看到的就是"从板子背面看过去"的样子。
    """
    pcb, board = _current_pcb()
    if pcb is None:
        return None
    side = "bottom" if side == "bottom" else "top"
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    svg = PREVIEW_DIR / ("%s.%s.svg" % (board, side))
    if svg.is_file() and svg.stat().st_mtime >= pcb.stat().st_mtime:
        return svg
    cli = kicad_env.kicad_cli_path()
    if not cli:
        return None
    cmd = [str(cli), "pcb", "export", "svg",
           "--output", str(svg),
           "--layers", PCB_LAYERS[side],
           "--page-size-mode", "2",       # 2 = 只导板框范围，不带图纸边框
           "--exclude-drawing-sheet"]
    if side == "bottom":
        cmd.append("--mirror")
    cmd.append(str(pcb))
    subprocess.run(cmd, capture_output=True, **winproc.hidden())
    return svg if svg.is_file() else None


def _current_sch():
    """当前这块板的原理图路径与板名。"""
    net = _current_netlist()
    if net is None:
        return None, None
    board = net.stem.replace("_netlist", "")
    sch = OUT / (board + ".kicad_sch")
    return (sch, board) if sch.is_file() else (None, None)


def _sch_svg():
    """把当前原理图导成 SVG，供网页内嵌预览并叠加 ERC 标记。

    和 PCB 预览同一套路：kicad-cli 直接导，按 mtime 缓存。原理图比 PCB 大
    （A2 图纸 594×420 mm），导出约 1 秒。--exclude-drawing-sheet 去掉图框，
    页面里更干净，而且不影响坐标系——viewBox 仍是整张图纸的毫米尺寸。
    """
    sch, board = _current_sch()
    if sch is None:
        return None
    out_dir = PREVIEW_DIR / "sch"
    out_dir.mkdir(parents=True, exist_ok=True)
    svg = out_dir / (board + ".svg")
    if svg.is_file() and svg.stat().st_mtime >= sch.stat().st_mtime:
        return svg
    cli = kicad_env.kicad_cli_path()
    if not cli:
        return None
    subprocess.run(
        [str(cli), "sch", "export", "svg",
         "--output", str(out_dir),
         "--exclude-drawing-sheet",
         str(sch)],
        capture_output=True, **winproc.hidden(),
    )
    return svg if svg.is_file() else None


def _sch_marks():
    """ERC 问题点在原理图上的归一化坐标（纯 Python，不需要 pcbnew）。

    ERC 报告里的坐标就是图纸坐标，SVG 的 viewBox 也是同一套，所以只要把
    报告的坐标除以画布宽高即可 —— 比 PCB 那边靠位号+引脚号查焊盘简单得多。
    """
    sch, board = _current_sch()
    if sch is None:
        return None
    svg = _sch_svg()
    if svg is None:
        return {"ok": False, "marks": [], "reason": "原理图还没导出成 SVG"}
    rpt = OUT / (board + ".erc.rpt")
    if not rpt.is_file():
        return {"ok": False, "marks": [], "reason": "还没有跑过 ERC，先点上面的电气检查"}
    # 报告比原理图旧 = 板子重建过但没重新检查，这时候的坐标是上一版的，标上去会指错地方
    if rpt.stat().st_mtime < sch.stat().st_mtime:
        return {"ok": False, "marks": [],
                "reason": "原理图重建过，ERC 报告已过期，请重新点一次电气检查"}
    try:
        return sch_marks.build(sch, svg)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "marks": [], "reason": "打点失败：%r" % exc}


def _pcb_marks():
    """把 ERC 报告里的问题点落到焊盘坐标上（没有 ERC 报告就返回 None）。

    需要 pcbnew，所以交给 KiCad 自带的 Python 跑（约 1 秒）。结果按 pcb 与
    erc.rpt 的 mtime 缓存，两者都没变就不重算。
    """
    pcb, board = _current_pcb()
    if pcb is None:
        return None
    rpt = OUT / (board + ".erc.rpt")
    if not rpt.is_file():
        return None
    # 报告比 PCB 旧 = 板子重建过但没重新检查，坐标是上一版的，标上去会指错焊盘
    if rpt.stat().st_mtime < pcb.stat().st_mtime:
        return {"ok": False, "marks": [],
                "reason": "PCB 重建过，ERC 报告已过期，请重新点一次电气检查"}
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    js = PREVIEW_DIR / (board + ".marks.json")
    newest = max(pcb.stat().st_mtime, rpt.stat().st_mtime)
    if js.is_file() and js.stat().st_mtime >= newest:
        try:
            return json.loads(js.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    kpy = kicad_env.bundled_python()
    if not kpy:
        return None
    subprocess.run(
        [str(kpy), str(ROOT / "scripts" / "pcb_marks.py"),
         str(pcb), str(rpt), str(js)],
        cwd=str(ROOT), capture_output=True, **winproc.hidden(),
    )
    if not js.is_file():
        return None
    try:
        return json.loads(js.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 版本快照
def _board_of(net_path) -> str:
    try:
        d = json.loads(Path(net_path).read_text(encoding="utf-8"))
        return (d.get("board") or {}).get("name", "") or Path(net_path).stem
    except Exception:  # noqa: BLE001
        return ""


def _snapshot(board: str, note: str) -> None:
    """给当前设计留一档：只存网表 JSON，不存原理图/PCB 副本。

    两个原因：
    1. 产物都能用网表重新生成（恢复时跑一遍 rebuild 即可），存二进制副本纯属浪费；
    2. 更关键的是 —— 在 Windows 上批量 `shutil.copy2` 那些几百 KB 的 kicad 文件，
       会让网页服务进程在跑过几次之后**再也创建不了子进程**（任何 subprocess 都
       返回 5 且零输出）。实测：带副本复制时第 3 次改参数必失败，只存网表就连跑
       十几次都正常。
    """
    if not board:
        return
    net = OUT / ("%s_netlist.json" % board)
    if not net.exists():
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = VERSIONS / board / stamp
    dest.mkdir(parents=True, exist_ok=True)
    (dest / net.name).write_bytes(net.read_bytes())
    (dest / "_note.txt").write_text(note, encoding="utf-8")
    _prune(board, keep=20)


def _prune(board: str, keep: int = 20) -> None:
    base = VERSIONS / board
    if not base.is_dir():
        return
    dirs = sorted([d for d in base.iterdir() if d.is_dir()], reverse=True)
    for d in dirs[keep:]:
        shutil.rmtree(d, ignore_errors=True)


def _versions(board: str) -> list:
    base = VERSIONS / board
    if not base.is_dir():
        return []
    items = []
    for d in sorted([x for x in base.iterdir() if x.is_dir()], reverse=True):
        note = ""
        nf = d / "_note.txt"
        if nf.exists():
            note = nf.read_text(encoding="utf-8", errors="replace").strip()
        comps = 0
        net = next(d.glob("*_netlist.json"), None)
        if net is not None:
            try:
                comps = len(json.loads(net.read_text(encoding="utf-8")).get("components", []))
            except Exception:  # noqa: BLE001
                comps = 0
        items.append({
            "id": d.name,
            "note": note,
            "components": comps,
            "files": len([f for f in d.iterdir() if f.is_file()]),
        })
    return items


def _emit(line: str) -> None:
    with LOCK:
        STATE["lines"].append(line)
        if len(STATE["lines"]) > 4000:
            del STATE["lines"][:1000]


def _run_rebuild(net_path) -> bool:
    """跑 rebuild.py，把输出逐行送进日志。返回是否成功。

    必须经 cmd.exe 中转（shell=True）。直接由 pythonw 启动 python.exe，只要
    子进程里用过一次 KiCad 的 pcbnew，服务进程就会**永久**失去创建子进程的能力：
    之后任何 subprocess 都返回 5（ERROR_ACCESS_DENIED）且零输出，连
    `python -c "print(1)"` 都起不来。加一层 cmd 就完全正常 —— 具体机制没深究，
    但这台机器上稳定复现、稳定规避。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.run(
        [_py(), str(ROOT / "scripts" / "rebuild.py"), str(net_path)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **winproc.hidden(),
    )
    for out_line in (proc.stdout or "").splitlines():
        _emit(out_line)
    if proc.returncode != 0:
        if proc.returncode == 5:
            _emit("[FAIL] " + _spawn_hint())
        else:
            _emit("[FAIL] 重建退出码 %d" % proc.returncode)
        tail = (proc.stderr or "").strip()
        if tail:
            for out_line in tail.splitlines()[-8:]:
                _emit("  " + out_line)
    return proc.returncode == 0


def run_restore(board: str, vid: str) -> None:
    """把某个历史版本恢复成当前设计。

    恢复前先把当前状态存一档 —— 否则"想看看旧版长什么样"点一下就把新的弄丢了，
    这种操作没人敢点。
    """
    started = time.time()
    with LOCK:
        STATE.update(state="running", requirement="恢复版本 %s" % vid,
                     lines=[], started=started, finished=0.0,
                     artifacts=[], error="")
    ok = False
    try:
        src = VERSIONS / board / vid
        if not src.is_dir():
            _emit("[FAIL] 找不到这个版本：%s" % vid)
            raise RuntimeError("版本不存在")

        cur = _current_netlist()
        if cur is not None:
            _snapshot(_board_of(cur), "恢复前自动保存")
            _emit("  [ OK ] 当前状态已存为新的一档")

        copied = 0
        for p in src.iterdir():
            if p.is_file() and p.name != "_note.txt":
                (OUT / p.name).write_bytes(p.read_bytes())
                copied += 1
        _emit("  [ OK ] 已从 %s 取回 %d 个文件" % (vid, copied))

        net = OUT / ("%s_netlist.json" % board)
        if not net.exists():
            raise RuntimeError("这个版本里没有网表，无法重建")

        _emit("重建原理图与 PCB ……")
        ok = _run_rebuild(net)
        if not ok:
            with LOCK:
                STATE["error"] = "恢复后重建失败"
    except Exception as exc:  # noqa: BLE001
        ok = False
        with LOCK:
            if not STATE["error"]:
                STATE["error"] = str(exc)

    arts = _collect_artifacts(started)
    if ok:
        try:
            _snapshot(board, "恢复：%s" % vid)
        except Exception:  # noqa: BLE001
            pass
    with LOCK:
        STATE["artifacts"] = arts
        STATE["finished"] = time.time()
        STATE["state"] = "done" if ok and arts else "error"
        if STATE["state"] == "error" and not STATE["error"]:
            STATE["error"] = "恢复后没有产物，请看日志"

    _save_state()


def run_revise(instruction: str, changes: list) -> None:
    """改参数：改网表 → 重建原理图和 PCB。

    不走模型 —— 改个电阻值没必要再花 20 秒和一次 API。但也**不能只改原理图**：
    PCB 是照着网表生成的，只改原理图会让板和图对不上，这是最难发现的一类错误。
    """
    if _over_quota():
        return
    started = time.time()
    with LOCK:
        STATE.update(state="running", requirement=instruction or "手动改值",
                     lines=[], started=started, finished=0.0,
                     artifacts=[], error="")
    ok = False
    try:
        import revise as revise_mod

        net = _current_netlist()
        if net is None:
            _emit("[FAIL] 还没生成过设计，请先点「开始生成」")
            raise RuntimeError("没有可修改的设计")

        data = json.loads(net.read_text(encoding="utf-8"))

        ops = []
        if instruction:
            ops, err = revise_mod.parse_instruction(instruction)
            if err:
                _emit("[FAIL] %s" % err)
                raise RuntimeError(err)
            _emit("听懂的要求：%s" % instruction)
        for ch in changes or []:
            ref = str(ch.get("ref", "")).strip().upper()
            val = str(ch.get("value", "")).strip()
            if ref and val:
                ops.append(("set", ref, val))
        if not ops:
            _emit("[FAIL] 没有要改的内容")
            raise RuntimeError("没有要改的内容")

        _emit("")
        revised, notes = revise_mod.apply_ops(data, ops)
        for n in notes:
            _emit("  " + n)

        errors, _warnings = netlist_check.validate(revised)
        if errors:
            for e in errors[:6]:
                _emit("  [FAIL] %s" % e)
            raise RuntimeError("改完后结构不合法，这次修改没有生效")

        backup = OUT / ".backup"
        backup.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(net, backup / ("%s_%s.json" % (net.stem, stamp)))
        net.write_text(json.dumps(revised, ensure_ascii=False, indent=2), encoding="utf-8")
        _emit("  [ OK ] 已写回 %s（原文件备份在 out/auto/.backup）" % net.name)

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        _emit("重建原理图与 PCB ……")
        ok = _run_rebuild(net)
        if not ok:
            with LOCK:
                STATE["error"] = "请重启服务后重试"
    except Exception as exc:  # noqa: BLE001
        ok = False
        with LOCK:
            if not STATE["error"]:
                STATE["error"] = str(exc)

    arts = _collect_artifacts(started)
    if ok:
        try:
            net = _current_netlist()
            if net is not None:
                label = instruction or "、".join(
                    "%s=%s" % (c.get("ref", ""), c.get("value", "")) for c in changes or []
                )
                _snapshot(_board_of(net), "修改：%s" % label)
        except Exception:  # noqa: BLE001
            pass
    with LOCK:
        STATE["artifacts"] = arts
        STATE["finished"] = time.time()
        STATE["state"] = "done" if ok and arts else "error"
        if STATE["state"] == "error" and not STATE["error"]:
            STATE["error"] = "没有生成文件，请看日志"

    _save_state()


# ---------- ERC 反馈闭环 ----------
# ERC 发现问题 → 模型给网表补丁 → 校验 → 重建 → 再跑 ERC 用数据验收。
# 只修「必改」；「待确认」要人判断，不自动动。
# 补丁全废时的兜底：按问题类型给一句能照着做的话，别让用户对着「失败」发呆。
# 注意 power_pin_not_driven 和 pin_not_driven 是两回事：前者是「网络里没有电源驱动源」，
# 引脚其实连着东西，改网表没用，得加 PWR_FLAG 符号。
_ADVICE = {
    "power_pin_not_driven": "这个网络缺电源驱动源（引脚其实已经连上了）。"
                            "在 KiCad 里给该网络加一个 PWR_FLAG 符号，改网表没用",
    "input_power_pin_not_driven": "这个网络缺电源驱动源。在 KiCad 里给该网络加一个 PWR_FLAG 符号",
    "pin_not_driven": "这脚是输入但没人驱动：接到对应的电源/信号网络，或补一个驱动源",
    "pin_not_connected": "把这一脚连到它该去的网络（查器件手册或参考设计）",
    "pin_to_pin": "两个输出脚接在同一网络：断开其中一个，或确认这里确实该并联",
    "lib_symbol_issues": "符号库定义问题，只能在 KiCad 里改符号，改网表没用",
}


def _manual_hints(findings: list) -> list:
    """把必改项转成「人话怎么改」，供补丁不可用时兜底。"""
    out = []
    for f in findings:
        where = ("%s.%s" % (f["ref"], f["pin"])) if f.get("pin") else (f.get("ref") or "-")
        out.append({
            "where": where,
            "kind": f.get("kind") or "",
            "why": f.get("why") or "",
            "advice": _ADVICE.get(f.get("kind") or "",
                                  "按 ERC 的说明在 KiCad 里手动调整这一处连接"),
        })
    return out


def _erc_plan() -> dict:
    """补丁预览：模型出方案 + 校验（含一次自动重试），但不落盘。"""
    net = _current_netlist()
    if net is None:
        return {"ok": False, "error": "还没有设计，先生成一块板"}
    try:
        data = json.loads(net.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "网表读不出来：%s" % str(exc)[:200]}

    findings = erc_fix.load_findings(net)
    must = [f for f in findings if f["verdict"] == "must_fix"]
    if not must:
        return {"ok": False, "error": "没有必改项，不需要修"}

    res = erc_fix.plan(data, findings)          # plan 内部已经校验并重试过
    if not res.get("ok"):
        return {"ok": False,
                "error": res.get("error") or "生成补丁失败",
                "rejected": res.get("rejected") or [],
                "retried": bool(res.get("retried")),
                "unfixable": bool(res.get("unfixable")),
                "fallback": _manual_hints(must)}

    _, changes = erc_fix.apply(data, res["ops"])
    return {"ok": True, "ops": res["ops"], "rejected": res.get("rejected") or [],
            "changes": changes, "summary": res.get("summary", ""),
            "must": len(must), "pending": res.get("pending", 0),
            "retried": bool(res.get("retried")), "board": _board_of(net)}


def _rollback(board: str) -> None:
    """取回最近一档快照（就是修复前那一档）的网表并重建。"""
    vers = _versions(board)
    if not vers:
        _emit("  [WARN] 没有可回滚的快照")
        return
    src = VERSIONS / board / vers[0]["id"]
    net = next(src.glob("*_netlist.json"), None)
    if net is None:
        _emit("  [WARN] 快照里没有网表")
        return
    (OUT / net.name).write_bytes(net.read_bytes())
    _emit("  [回滚] 已取回 %s" % vers[0]["id"])
    _run_rebuild(OUT / net.name)


def run_erc_fix(ops: list) -> None:
    """应用补丁 → 重建 → 重跑 ERC，改坏了自动回滚。

    整个「写网表 + rebuild + ERC」交给 scripts/erc_apply.py 一次跑完：
    服务进程每 spawn 一次就消耗一次子进程配额（这台机器上很有限），
    拆成两次会在用户连续操作几次之后直接报「退出码 5」。
    """
    started = time.time()
    if _over_quota():
        return
    with LOCK:
        STATE.update(state="running", requirement="按 ERC 建议修复", lines=[],
                     started=started, finished=0.0, artifacts=[], error="")
    ok = False
    board = ""
    ops_file = OUT / "_erc_ops.json"
    try:
        net = _current_netlist()
        if net is None:
            raise RuntimeError("还没有设计，先生成一块板")
        board = _board_of(net)

        # 前端可能被改过，动手前再校验一遍（plan 阶段已经校验过，这里只防篡改）
        good, bad, _stats = erc_fix.validate(json.loads(net.read_text(encoding="utf-8")), ops)
        for msg in bad:
            _emit("  [跳过] " + msg)
        if not good:
            raise RuntimeError("补丁没有一条通过校验：%s" % ("；".join(bad)[:200] or "空补丁"))

        _snapshot(board, "ERC 修复前")
        ops_file.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.run(
            [_py(), str(ROOT / "scripts" / "erc_apply.py"), str(net)],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=env, **winproc.hidden(),
        )

        result = None
        for line in (proc.stdout or "").splitlines():
            if line.startswith("RESULT "):
                try:
                    result = json.loads(line[7:])
                except json.JSONDecodeError:
                    result = None
            else:
                _emit(line)
        if proc.returncode == 5:
            _emit("[FAIL] " + _spawn_hint())
        if result is None:
            tail = (proc.stderr or "").strip().splitlines()[-6:]
            for line in tail:
                _emit("  " + line)
            raise RuntimeError("修复脚本没有返回结果（退出码 %s）" % proc.returncode)
        if not result.get("ok"):
            raise RuntimeError(result.get("error") or "修复失败")

        before = int(result.get("before", -1))
        after = int(result.get("after", -1))
        if before >= 0 and after > before:
            _emit("[WARN] 必改数反而变多（%d → %d），自动回滚" % (before, after))
            _rollback(board)
            raise RuntimeError("这次修改让问题变多，已回滚到修改前")
        ok = True
    except Exception as exc:  # noqa: BLE001
        with LOCK:
            if not STATE["error"]:
                STATE["error"] = str(exc)
    finally:
        try:
            ops_file.unlink()
        except OSError:
            pass

    arts = _collect_artifacts(started)
    with LOCK:
        STATE["artifacts"] = arts
        STATE["finished"] = time.time()
        STATE["state"] = "done" if ok and arts else "error"
        if STATE["state"] == "error" and not STATE["error"]:
            STATE["error"] = "修复后没有产物，请看日志"
    _save_state()


# ---------- 问 AI：把本次生成的实况拼成事实清单 ----------
# 原则：喂给模型的每一条都来自磁盘上的产物，不让它「凭印象」说引脚。
CHAT_SYSTEM = """你是 PCB Agent 的硬件评审助手，服务对象是做课程大作业的学生。

下面会给你「本次生成的事实」：用户需求、器件清单、网络连接、KiCad ERC 结果、DRC 报告。
回答规则：
1. 只依据事实回答。事实里没有的引脚、网络、数值、封装，直接说「这次生成里没有这项信息」，不要编。
2. 引用引脚一律写成 R1.2 这种「位号.引脚号」，和页面上的标记一致。
3. 中文回答，先给结论再给理由，控制在 400 字以内；要分步就用短列表。
4. 说「怎么改」时要落到可操作处：改哪个元件的值（页面上「微调参数」卡片）、补哪个网络、加什么器件；
   不要建议手改 .kicad_sch 文件。
5. 可以解释电路原理、器件选型、每条 ERC 判定的后果、封装与布线注意点；
   拿不准就说需要看具体文件，不要猜。
6. 不要用 Markdown 表格（页面不渲染），用短行和缩进代替。
7. 网表 JSON 和 ERC 报告打架时（网表说连了、ERC 说悬空），以 ERC 为准：
   那说明原理图生成时这条连接没落到图上，是生成缺陷，要明确指出来。"""


def _read_text(path: Path, limit: int = 0) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[:limit] if limit else text


def _chat_facts() -> tuple[str, dict]:
    """收集本次生成的事实，返回（给模型看的文本, 给页面显示的摘要）。"""
    blocks = []
    meta = {"board": "", "parts": 0, "nets": 0, "erc": 0, "drc": 0, "has_erc": False}

    req = (STATE.get("requirement") or "").strip()
    if req:
        blocks.append("【用户这次的需求】\n" + req)

    net_path = _current_netlist()
    board = ""
    if net_path is not None:
        try:
            d = json.loads(net_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            d = {}
        info = d.get("board") or {}
        board = info.get("name") or _board_of(net_path)
        comps = d.get("components") or []
        nets = d.get("nets") or []
        meta.update(board=board, parts=len(comps), nets=len(nets))

        lines = ["【板子】%s%s" % (board, ("：" + info["description"]) if info.get("description") else "")]
        if info.get("mcu"):
            lines.append("【主控】%s" % info["mcu"])
        if comps:
            lines.append("【器件 %d 个】（位号 = 值 | 封装 | 引脚数）" % len(comps))
            for c in comps:
                lines.append("  %s = %s | %s | %d 脚" % (
                    c.get("ref", ""), c.get("value", ""),
                    str(c.get("footprint", "")).split(":")[-1],
                    len(c.get("pins") or {})))
        if nets:
            lines.append("【网络 %d 个】（网络名：挂在上面的引脚）" % len(nets))
            for n in nets:
                nodes = n.get("nodes") or []
                joined = ", ".join("%s.%s" % (x.get("ref", ""), x.get("pin", "")) for x in nodes)
                lines.append("  %s: %s" % (n.get("name", ""), joined))
        blocks.append("\n".join(lines))

    if board:
        sch = OUT / (board + ".kicad_sch")
        rpt = OUT / (board + ".erc.rpt")
        if sch.is_file() and rpt.is_file():
            try:
                findings = erc_report.build_findings(sch, _read_text(rpt))
            except Exception:  # noqa: BLE001
                findings = []
            if findings:
                meta["has_erc"] = True
                meta["erc"] = len(findings)
                must = [f for f in findings if f["verdict"] != "allowed"]
                # 必改排前面：模型和人都先看要动手的
                must.sort(key=lambda f: (f["verdict"] != "must_fix", f["ref"], f["pin"]))
                allowed = [f for f in findings if f["verdict"] == "allowed"]
                lines = ["【ERC 电气规则检查】共 %d 条：必改 %d · 待确认 %d · 可悬空 %d"
                         "（verdict 是规则库的判定）" % (
                             len(findings),
                             sum(1 for f in must if f["verdict"] == "must_fix"),
                             sum(1 for f in must if f["verdict"] == "review"),
                             len(allowed))]
                for f in must:
                    where = ("%s.%s" % (f["ref"], f["pin"])) if f["pin"] else (f["ref"] or "-")
                    name = ("（%s）" % f["pin_name"]) if f["pin_name"] else ""
                    lines.append("  %s | %s | %s%s | %s" % (
                        erc_report.LEVEL_TEXT.get(f["verdict"], f["verdict"]),
                        f["kind"], where, name, f["why"]))
                # 可悬空的逐条列没意义（几十条同一个原因），按类型折叠
                if allowed:
                    cnt = {}
                    for f in allowed:
                        cnt[f["kind"]] = cnt.get(f["kind"], 0) + 1
                    lines.append("  可悬空 %d 条（不需要改，按类型）：%s" % (
                        len(allowed), "、".join("%s×%d" % (k, v) for k, v in cnt.items())))
                blocks.append("\n".join(lines))

        drc = OUT / (board + "_drc.rpt")
        if drc.is_file():
            text = _read_text(drc, 6000).strip()
            if text:
                found = re.findall(r"Found (\d+) (?:DRC violations|unconnected pads)", text)
                meta["drc"] = sum(int(x) for x in found)
                blocks.append("【DRC 设计规则检查（PCB）】\n" + text)

        vers = _versions(board)[:3]
        if vers:
            blocks.append("【最近版本】\n" + "\n".join(
                "  %s %s（%d 个元件）" % (v["id"], v["note"] or "无说明", v["components"])
                for v in vers))

    if not blocks:
        blocks.append("（还没有生成过设计，out/auto 里没有可用的产物）")
    return "\n\n".join(blocks), meta


class Handler(BaseHTTPRequestHandler):
    server_version = "PCBAgent/1.0"
    def log_message(self, fmt, *args):  # 静音，避免刷屏
        pass

    # ---------- 工具 ----------
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError):
            pass

    def _json(self, data, code: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _chat_sse(self, question: str, history: list):
        """把模型的输出一段段推给前端。

        没有 Content-Length，靠关闭连接表示结束——这也是 HTTP/1.0 下 SSE 的常规做法，
        浏览器 fetch 读到一块就交一块，不用等整段生成完。
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        def send(obj) -> bool:
            try:
                self.wfile.write(
                    ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return False      # 用户点了「停止」或关了页面，安静收场

        try:
            facts, meta = _chat_facts()
        except Exception as exc:  # noqa: BLE001  产物坏了也别让整页问答挂掉
            facts, meta = "（读取本次生成的文件时出错：%s）" % str(exc)[:200], {}
        send({"type": "meta", "meta": meta})

        messages = []
        for h in (history or [])[-6:]:
            role = "assistant" if h.get("role") == "assistant" else "user"
            text = str(h.get("content") or "")[:2000].strip()
            if text:
                messages.append({"role": role, "content": text})
        messages.append({"role": "user", "content": question})

        try:
            for piece in llm.chat_stream(CHAT_SYSTEM + "\n\n===== 本次生成的事实 =====\n" + facts,
                                         messages):
                if not send({"type": "delta", "text": piece}):
                    return
        except llm.LLMError as exc:
            send({"type": "error", "text": str(exc)})
        except Exception as exc:  # noqa: BLE001
            send({"type": "error", "text": "出错了：%s" % str(exc)[:300]})
        send({"type": "done"})

    # ---------- 路由 ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            html = (WEB / "index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")

        if path == "/api/status":
            with LOCK:
                snap = dict(STATE)
                snap["lines"] = list(STATE["lines"])
                snap["artifacts"] = list(STATE["artifacts"])
            snap["elapsed"] = round(
                (snap["finished"] or time.time()) - snap["started"], 1
            ) if snap["started"] else 0
            return self._json(snap)

        if path == "/api/health":
            return self._json({"ok": True, "python": _py()})

        if path == "/api/components":
            net = _current_netlist()
            if net is None:
                return self._json({"board": "", "file": "", "components": []})
            try:
                d = json.loads(net.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": str(exc)}, 500)
            comps = []
            for c in d.get("components", []):
                fp = str(c.get("footprint", ""))
                comps.append({
                    "ref": str(c.get("ref", "")),
                    "value": str(c.get("value", "")),
                    "footprint": fp.split(":")[-1],
                    "pins": len(c.get("pins") or {}),
                })
            return self._json({
                "board": (d.get("board") or {}).get("name", ""),
                "file": net.name,
                "components": comps,
            })

        if path == "/api/versions":
            qs = parse_qs(parsed.query)
            board = (qs.get("board") or [""])[0].strip()
            if not board:
                net = _current_netlist()
                board = _board_of(net) if net is not None else ""
            return self._json({"board": board, "versions": _versions(board) if board else []})

        if path == "/api/pcb":
            side = (parse_qs(parsed.query).get("side") or ["top"])[0]
            svg = _pcb_svg(side)
            if svg is None:
                return self._json({"error": "还没有 PCB，先生成一块板"}, 404)
            return self._send(200, svg.read_bytes(), "image/svg+xml; charset=utf-8")

        if path == "/api/sch":
            svg = _sch_svg()
            if svg is None:
                return self._json({"error": "还没有原理图，先生成一块板"}, 404)
            return self._send(200, svg.read_bytes(), "image/svg+xml; charset=utf-8")

        if path == "/api/sch-marks":
            data = _sch_marks()
            if data is None:
                return self._json({"ok": False, "marks": [],
                                   "reason": "还没有原理图"}, 200)
            return self._json(data)

        if path == "/api/pcb-marks":
            data = _pcb_marks()
            if data is None:
                return self._json({"ok": False, "marks": [],
                                   "reason": "还没有跑过 ERC，先点上面的电气检查"}, 200)
            return self._json(data)

        if path == "/api/file":
            qs = parse_qs(parsed.query)
            name = (qs.get("name") or [""])[0]
            target = (OUT / name).resolve()
            if not str(target).startswith(str(OUT.resolve())) or not target.is_file():
                return self._json({"error": "文件不存在"}, 404)
            ctype = {
                ".pdf": "application/pdf",
                ".json": "application/json; charset=utf-8",
                ".csv": "text/csv; charset=utf-8",
                ".md": "text/plain; charset=utf-8",
                ".kicad_sch": "text/plain; charset=utf-8",
            }.get(target.suffix.lower(), "application/octet-stream")
            inline = "inline" if target.suffix.lower() == ".pdf" else "attachment"
            disp = "%s; filename*=UTF-8''%s" % (inline, quote(target.name))
            return self._send(200, target.read_bytes(), ctype, {"Content-Disposition": disp})

        return self._json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return self._json({"error": "请求体不是合法 JSON"}, 400)

        if parsed.path == "/api/run":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在生成中，请等这一轮结束"}, 409)
            req = (data.get("requirement") or "").strip()
            if not req:
                return self._json({"error": "需求不能为空"}, 400)
            if len(req) > 500:
                return self._json({"error": "需求太长了，请控制在 500 字以内"}, 400)
            threading.Thread(target=run_pipeline, args=(req,), daemon=True).start()
            return self._json({"ok": True})

        if parsed.path == "/api/revise":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在忙，等这一轮结束"}, 409)
            instr = (data.get("instruction") or "").strip()
            changes = data.get("changes") or []
            if not instr and not changes:
                return self._json({"error": "没有要改的内容"}, 400)
            threading.Thread(target=run_revise, args=(instr, changes), daemon=True).start()
            return self._json({"ok": True})

        if parsed.path == "/api/restore":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在忙，等这一轮结束"}, 409)
            board = (data.get("board") or "").strip()
            vid = (data.get("id") or "").strip()
            if not vid:
                return self._json({"error": "没指定要恢复哪一版"}, 400)
            if not board:
                net = _current_netlist()
                board = _board_of(net) if net is not None else ""
            if not board:
                return self._json({"error": "还没有可恢复的设计"}, 400)
            threading.Thread(target=run_restore, args=(board, vid), daemon=True).start()
            return self._json({"ok": True})

        if parsed.path == "/api/erc":
            name = (data.get("name") or "").strip()
            if not name.lower().endswith(".kicad_sch"):
                return self._json({"error": "只能检查 .kicad_sch 原理图文件"}, 400)
            target = (OUT / name).resolve()
            if not str(target).startswith(str(OUT.resolve())) or not target.is_file():
                return self._json({"error": "找不到这个原理图文件"}, 404)
            res = erc_report.analyze(target)
            if not res.get("ok"):
                return self._json(res, 500)
            res["report_url"] = "/api/file?name=%s" % quote(res["report"])
            return self._json(res)

        if parsed.path == "/api/erc-plan":
            return self._json(_erc_plan())

        if parsed.path == "/api/erc-fix":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在忙，等这一轮结束"}, 409)
            ops = data.get("ops") or []
            if not isinstance(ops, list) or not ops:
                return self._json({"error": "没有要应用的改动"}, 400)
            threading.Thread(target=run_erc_fix, args=(ops,), daemon=True).start()
            return self._json({"ok": True})

        if parsed.path == "/api/chat":
            question = (data.get("question") or "").strip()
            if not question:
                return self._json({"error": "问题不能为空"}, 400)
            if len(question) > 1000:
                return self._json({"error": "问题太长了，请控制在 1000 字以内"}, 400)
            return self._chat_sse(question, data.get("history") or [])

        if parsed.path == "/api/restart":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在跑任务，等这一轮结束再重启"}, 409)
            threading.Thread(target=_restart_soon, daemon=True).start()
            return self._json({"ok": True})

        if parsed.path == "/api/reset":
            with LOCK:
                if STATE["state"] == "running":
                    return self._json({"error": "正在生成中"}, 409)
                STATE.update(state="idle", lines=[], artifacts=[], error="", requirement="")
            return self._json({"ok": True})

        return self._json({"error": "not found"}, 404)


def _free_port(start: int) -> int:
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start


def _already_running(port: int) -> bool:
    """8765 上是不是已经有一个本服务在跑。

    双击图标多次很常见。不判断的话每双击一次就起一个新服务、占一个新端口、
    多开一个浏览器标签，用户会看到好几个页面互相抢同一份产物。
    """
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port,
                                    timeout=0.6) as resp:
            body = resp.read(200).decode("utf-8", "replace")
            return resp.status == 200 and "ok" in body
    except Exception:  # noqa: BLE001
        return False


def main() -> int:
    no_browser = "--no-browser" in sys.argv
    print("[boot] pid=%d argv=%s" % (os.getpid(), " ".join(sys.argv[1:])))
    _load_state()

    # 已经有服务：可能是上一次重启时旧进程还没退干净，等一等再判断。
    # 等 15 秒而不是 4 秒：重启时新进程是先起来、旧进程随后 os._exit，
    # 旧进程要等 HTTP 响应发完才让位，4 秒经常不够，表现就是「重启后页面打不开」。
    for attempt in range(15):
        if not _already_running(PORT_DEFAULT):
            break
        print("[boot] %d 上还有旧服务，等 1 秒再看（%d/15）" % (PORT_DEFAULT, attempt + 1))
        time.sleep(1.0)
    else:
        print("[boot] 旧服务一直没退，本进程退出（不影响正在跑的那个）")
        if not no_browser:
            webbrowser.open("http://localhost:%d" % PORT_DEFAULT)
        return 0

    port = _free_port(PORT_DEFAULT)
    url = "http://localhost:%d" % port
    print("=" * 60)
    print(" PCB Agent 网页版")
    print(" 地址：%s" % url)
    print("=" * 60)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        # 把实际端口写下来：启动器（.vbs）靠它拼地址，端口被占时也能打开对的那页
        port_file = ROOT / "out" / ".port"
        port_file.parent.mkdir(parents=True, exist_ok=True)
        port_file.write_text(str(port), encoding="utf-8")
        print("[boot] 绑定成功，开始 serve_forever")
    except OSError as exc:
        print("[FAIL] 端口被占用：%s" % exc)
        return 1
    if not no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    except BaseException as exc:  # noqa: BLE001
        print("[FAIL] serve_forever 异常：%r" % exc)
        raise
    print("[boot] 退出 serve_forever")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
