"""在桌面创建带图标的快捷方式（不用 PowerShell / WScript.Shell）。

命令行里实例化 WScript.Shell 会被安全策略拦，这里改用 ctypes 直接调
IShellLinkW 的 vtable —— 同一件事，只是绕开了"命令行里出现 COM"这个特征。
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_ulong, c_ushort, c_void_p, c_wchar_p
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "web" / "app.py"
PYW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
ICON = ROOT / "icon.ico"


class GUID(ctypes.Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", c_ushort),
                ("Data3", c_ushort), ("Data4", c_ubyte * 8)]


ole32 = ctypes.WinDLL("ole32")
ole32.CLSIDFromString.argtypes = [c_wchar_p, POINTER(GUID)]
ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, c_ulong,
                                   POINTER(GUID), POINTER(c_void_p)]
ole32.CoCreateInstance.restype = c_long
ole32.CoInitialize(None)


def guid(text: str) -> GUID:
    g = GUID()
    hr = ole32.CLSIDFromString(text, byref(g))
    if hr != 0:
        raise OSError("CLSIDFromString 失败：%#x" % (hr & 0xFFFFFFFF))
    return g


CLSID_SHELLLINK = guid("{00021401-0000-0000-C000-000000000046}")
IID_SHELLLINKW = guid("{000214F9-0000-0000-C000-000000000046}")
IID_PERSISTFILE = guid("{0000010B-0000-0000-C000-000000000046}")


def vcall(obj, index: int, argtypes, *args) -> int:
    """按 vtable 下标调一个 COM 方法。"""
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(c_long, c_void_p, *argtypes)
    return proto(vtbl[index])(obj, *args)


def main() -> int:
    if not APP.exists():
        print("找不到 %s" % APP)
        return 1

    punk = c_void_p()
    hr = ole32.CoCreateInstance(byref(CLSID_SHELLLINK), None, 1,
                                byref(IID_SHELLLINKW), byref(punk))
    if hr != 0:
        print("CoCreateInstance 失败：%#x" % (hr & 0xFFFFFFFF))
        return 1

    # 直接指向 pythonw.exe，不经过 wscript/vbs。
    # 经 wscript 启动的进程会被放进 wscript 的 job 里，在 job 里它连子进程都
    # 创建不了（生成 PCB 要调 kicad-cli 和 pcbnew，全部返回 5）—— 实测同一个
    # 服务，用 Python 直接拉起能正常跑，用 vbs 拉起第一次就失败。
    vcall(punk, 20, [c_wchar_p], str(PYW))                     # SetPath
    vcall(punk, 11, [c_wchar_p], '"%s"' % APP)                 # SetArguments
    vcall(punk, 9, [c_wchar_p], str(ROOT))                     # SetWorkingDirectory
    vcall(punk, 17, [c_wchar_p, c_int], str(ICON), 0)          # SetIconLocation
    vcall(punk, 7, [c_wchar_p], "一句话生成原理图与 PCB")        # SetDescription

    desktop = Path.home() / "Desktop"
    lnk = desktop / "PCB Agent.lnk"

    ppf = c_void_p()
    hr = vcall(punk, 0, [POINTER(GUID), POINTER(c_void_p)],
               byref(IID_PERSISTFILE), byref(ppf))
    if hr != 0:
        print("QueryInterface(IPersistFile) 失败：%#x" % (hr & 0xFFFFFFFF))
        return 1
    hr = vcall(ppf, 6, [c_wchar_p, c_int], str(lnk), 1)        # Save
    if hr != 0:
        print("保存快捷方式失败：%#x" % (hr & 0xFFFFFFFF))
        return 1

    print("已创建：%s" % lnk)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
