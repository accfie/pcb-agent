"""子进程静默启动：让整个流水线在 Windows 上不弹任何黑窗口。

网页版是用 `pythonw.exe` 拉起来的（没有控制台）。但 `pythonw` 本身只是
"自己没有窗口"，它 `Popen` 出去的 `python.exe`、`kicad-cli.exe` 都是**控制台
程序**，父进程没有控制台时，Windows 会给它们各分配一个新控制台 —— 表现就是
生成过程中隔一会儿闪一个黑框。

CREATE_NO_WINDOW 才是"别给我建控制台"的开关。用法：

    subprocess.run(cmd, capture_output=True, **winproc.no_window())
"""
from __future__ import annotations

import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def no_window() -> dict:
    """返回给 subprocess 的额外参数；非 Windows 平台返回空字典。"""
    if os.name != "nt":
        return {}
    return {"creationflags": CREATE_NO_WINDOW}


def hidden() -> dict:
    """用 STARTUPINFO 把窗口藏起来，而不是 CREATE_NO_WINDOW。

    区别很重要：CREATE_NO_WINDOW 让子进程**根本没有控制台**，而 KiCad 自带的
    python 在那种环境里跑过一次 pcbnew 之后，父进程（网页服务）就会永久失去
    创建子进程的能力 —— 之后任何 subprocess 都返回 5 且零输出。STARTUPINFO
    是"照常创建控制台，但把窗口藏起来"，行为正常得多。

    另外必须显式 `stdin=DEVNULL`：pythonw 拉起的服务进程没有有效 stdin，
    默认继承它去 CreateProcess，第一次跑完（kicad-cli 会关掉继承来的句柄）
    之后每次都是 ERROR_ACCESS_DENIED(5)。实测加上这一条，同一个服务进程
    连跑 3 次 ERC 全部正常，不加则第 2 次必失败。

    网页服务里启动子进程统一用这个；一次性脚本用 no_window() 就够了。
    """
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": si, "stdin": subprocess.DEVNULL}
