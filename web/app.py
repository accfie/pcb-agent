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
WEB = ROOT / "web"
PORT_DEFAULT = 8765

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import erc_report  # noqa: E402  （ERC 检查逻辑与命令行共用一份）

# 全局运行状态（单任务，够用）
STATE = {
    "state": "idle",          # idle | running | done | error
    "requirement": "",
    "lines": [],
    "started": 0.0,
    "finished": 0.0,
    "artifacts": [],
    "error": "",
}
LOCK = threading.Lock()


def _py() -> str:
    """优先用项目自带的虚拟环境。"""
    venv = ROOT / ".venv" / "Scripts" / "python.exe"
    return str(venv) if venv.exists() else sys.executable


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
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            bufsize=1,
        )
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with LOCK:
                STATE["lines"].append(line)
                if len(STATE["lines"]) > 4000:
                    del STATE["lines"][:1000]
        proc.wait()
        ok = proc.returncode == 0
        if not ok:
            with LOCK:
                STATE["error"] = "流水线退出码 %d" % proc.returncode
    except Exception as exc:  # noqa: BLE001
        ok = False
        with LOCK:
            STATE["error"] = "启动失败：%s" % exc

    arts = _collect_artifacts(started)
    with LOCK:
        STATE["artifacts"] = arts
        STATE["finished"] = time.time()
        STATE["state"] = "done" if ok and arts else "error"
        if STATE["state"] == "error" and not STATE["error"]:
            STATE["error"] = "没有生成文件，请看上面的日志"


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


def main() -> int:
    port = _free_port(PORT_DEFAULT)
    url = "http://localhost:%d" % port
    print("=" * 60)
    print(" PCB Agent 网页版")
    print(" 地址：%s" % url)
    print(" 关闭此窗口即停止服务")
    print("=" * 60)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print("[FAIL] 端口被占用：%s" % exc)
        return 1
    threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
