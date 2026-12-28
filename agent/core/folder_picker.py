"""Windows 原生文件夹选择。

只返回用户选中的路径或取消结果，不创建项目记录。
"""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import HRESULT, POINTER, Structure, byref, c_void_p, c_wchar_p, wintypes
from dataclasses import dataclass

from agent.core.projects import resolve_existing_directory

_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_INPROC_SERVER = 0x1
_FOS_NOCHANGEDIR = 0x8
_FOS_PICKFOLDERS = 0x20
_FOS_FORCEFILESYSTEM = 0x40
_FOS_PATHMUSTEXIST = 0x800
_SIGDN_FILESYSPATH = 0x80058000
_ERROR_CANCELLED = 0x800704C7
_S_OK = 0
_S_FALSE = 1

_CLSID_FILE_OPEN_DIALOG = "{DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7}"
_IID_FILE_OPEN_DIALOG = "{D57C7288-D4AD-4768-BE02-9D969532D960}"

_dialog_lock = threading.Lock()
_ole32_ready = False


class FolderPickerError(Exception):
    """文件夹窗口无法打开。不是用户取消。"""


@dataclass(frozen=True)
class FolderPick:
    cancelled: bool
    path: str | None = None


class _GUID(Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


def pick_folder(purpose: str) -> FolderPick:
    """按用途打开选择窗口。用户关闭窗口时 cancelled 为真。"""

    if purpose not in {"existing", "parent"}:
        raise FolderPickerError("purpose 只能是 existing 或 parent。")
    title = "选择已有项目文件夹" if purpose == "existing" else "选择新建项目的父目录"
    selected = show_folder_dialog(title)
    if not selected:
        return FolderPick(cancelled=True)
    resolved = resolve_existing_directory(selected)
    return FolderPick(cancelled=False, path=resolved.path)


def show_folder_dialog(title: str) -> str | None:
    """打开原生窗口。用户取消时返回 None。测试可替换本函数。"""

    if os.name != "nt":
        raise FolderPickerError("文件夹选择仅支持 Windows。")
    with _dialog_lock:
        return _run_sta(lambda: _show_dialog(title))


def probe_folder_dialog() -> None:
    """创建并释放文件夹对话框，不显示窗口。"""

    if os.name != "nt":
        raise FolderPickerError("文件夹选择仅支持 Windows。")
    with _dialog_lock:
        _run_sta(_probe_dialog)


def _run_sta(action):
    box: dict[str, object] = {}

    def worker() -> None:
        ole32 = _ole32()
        code = _code(ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED))
        if code not in {_S_OK, _S_FALSE}:
            box["error"] = FolderPickerError("无法初始化文件夹选择。")
            return
        try:
            box["value"] = action()
        except Exception as exc:
            box["error"] = exc
        finally:
            ole32.CoUninitialize()

    thread = threading.Thread(target=worker, name="arh-folder-picker")
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _show_dialog(title: str) -> str | None:
    dialog = _create_dialog()
    item = c_void_p()
    name = c_void_p()
    try:
        _check(_invoke(dialog, 17, HRESULT, (c_wchar_p,), title), "无法设置文件夹窗口标题。")
        show = _invoke(dialog, 3, HRESULT, (c_void_p,), None)
        if _code(show) == _ERROR_CANCELLED:
            return None
        _check(show, "无法打开文件夹选择窗口。")
        _check(_invoke(dialog, 20, HRESULT, (POINTER(c_void_p),), byref(item)), "无法读取所选文件夹。")
        _check(
            _invoke(item, 5, HRESULT, (wintypes.DWORD, POINTER(c_void_p)), _SIGDN_FILESYSPATH, byref(name)),
            "无法读取所选文件夹。",
        )
        if not name.value:
            raise FolderPickerError("无法读取所选文件夹。")
        return ctypes.wstring_at(name.value)
    finally:
        if name.value:
            _ole32().CoTaskMemFree(name)
        _release(item)
        _release(dialog)


def _probe_dialog() -> None:
    dialog = _create_dialog()
    _release(dialog)


def _create_dialog() -> c_void_p:
    ole32 = _ole32()
    clsid = _guid(_CLSID_FILE_OPEN_DIALOG)
    iid = _guid(_IID_FILE_OPEN_DIALOG)
    dialog = c_void_p()
    _check(
        ole32.CoCreateInstance(byref(clsid), None, _CLSCTX_INPROC_SERVER, byref(iid), byref(dialog)),
        "无法创建文件夹选择窗口。",
    )
    if not dialog.value:
        raise FolderPickerError("无法创建文件夹选择窗口。")
    options = wintypes.DWORD()
    _check(_invoke(dialog, 10, HRESULT, (POINTER(wintypes.DWORD),), byref(options)), "无法设置文件夹窗口选项。")
    flags = options.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM | _FOS_PATHMUSTEXIST | _FOS_NOCHANGEDIR
    _check(_invoke(dialog, 9, HRESULT, (wintypes.DWORD,), flags), "无法设置文件夹窗口选项。")
    return dialog


def _ole32():
    global _ole32_ready
    ole32 = ctypes.WinDLL("ole32")
    if not _ole32_ready:
        ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = HRESULT
        ole32.CoUninitialize.argtypes = []
        ole32.CoUninitialize.restype = None
        ole32.CoCreateInstance.argtypes = [
            POINTER(_GUID),
            c_void_p,
            wintypes.DWORD,
            POINTER(_GUID),
            POINTER(c_void_p),
        ]
        ole32.CoCreateInstance.restype = HRESULT
        ole32.CoTaskMemFree.argtypes = [c_void_p]
        ole32.CoTaskMemFree.restype = None
        ole32.CLSIDFromString.argtypes = [c_wchar_p, POINTER(_GUID)]
        ole32.CLSIDFromString.restype = HRESULT
        _ole32_ready = True
    return ole32


def _guid(text: str) -> _GUID:
    value = _GUID()
    _check(_ole32().CLSIDFromString(text, byref(value)), "无法创建文件夹选择窗口。")
    return value


def _invoke(interface: c_void_p, index: int, restype, argtypes, *args):
    if not interface or not interface.value:
        raise FolderPickerError("无法打开文件夹选择窗口。")
    # 接口指针的第一项是虚表。虚表项才是方法地址。
    vtable = ctypes.cast(interface, POINTER(c_void_p))[0]
    address = ctypes.cast(c_void_p(vtable), POINTER(c_void_p))[index]
    prototype = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    return prototype(address)(interface, *args)


def _release(interface: c_void_p) -> None:
    if not interface or not interface.value:
        return
    _invoke(interface, 2, wintypes.ULONG, ())


def _check(hr: int, message: str) -> None:
    if _code(hr) not in {_S_OK, _S_FALSE}:
        raise FolderPickerError(message)


def _code(hr: int) -> int:
    return hr & 0xFFFFFFFF
