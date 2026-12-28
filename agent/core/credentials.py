"""ARH secrets in the current user's Windows Credential Manager."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from functools import lru_cache

from agent.store.errors import StoreError, StoreValidationError

GITHUB_TARGET = "ARH/github"
_GENERIC = 1
_PERSIST_LOCAL_MACHINE = 2
_NOT_FOUND = 1168
_MAX_BLOB_BYTES = 2560


class CredentialError(StoreError):
    def __init__(self, message: str, winerror: int | None = None):
        super().__init__("storage_failed", message, {"winerror": winerror} if winerror is not None else None)


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_CredentialPointer = ctypes.POINTER(_Credential)


@lru_cache(maxsize=1)
def _wincred():
    if os.name != "nt":
        raise CredentialError("当前系统无法使用 Windows 凭据管理器。")
    library = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    library.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_CredentialPointer)]
    library.CredWriteW.argtypes = [_CredentialPointer, wintypes.DWORD]
    library.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    library.CredFree.argtypes = [ctypes.c_void_p]
    library.CredReadW.restype = library.CredWriteW.restype = library.CredDeleteW.restype = wintypes.BOOL
    library.CredFree.restype = None
    return library


def model_target(profile_id: str) -> str:
    return f"ARH/model-profile/{profile_id}"


def mask(value: str) -> str:
    return f"...{value[-4:]}" if len(value) >= 8 else "..."


def validate_token(value: str) -> None:
    if len(value) > _MAX_BLOB_BYTES or any(not 33 <= ord(char) <= 126 for char in value):
        raise StoreValidationError("密钥必须为有效的单行 HTTP 凭据。")


def read(target: str) -> str | None:
    library = _wincred()
    pointer = _CredentialPointer()
    if not library.CredReadW(target, _GENERIC, 0, ctypes.byref(pointer)):
        code = ctypes.get_last_error()
        if code == _NOT_FOUND:
            return None
        raise CredentialError("无法读取 Windows 凭据。", code)
    try:
        entry = pointer.contents
        if not entry.CredentialBlobSize:
            return None
        try:
            return ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize).decode("utf-8")
        except UnicodeError:
            raise CredentialError("Windows 凭据格式无效，请重新保存凭据。") from None
    finally:
        library.CredFree(pointer)


def write(target: str, value: str) -> None:
    data = value.encode("utf-8")
    if not 0 < len(data) <= _MAX_BLOB_BYTES:
        raise StoreValidationError("凭据不能为空或超过 Windows 凭据长度限制。")
    library = _wincred()
    buffer = (wintypes.BYTE * len(data)).from_buffer_copy(data)
    entry = _Credential(
        Type=_GENERIC,
        TargetName=target,
        CredentialBlobSize=len(data),
        CredentialBlob=buffer,
        Persist=_PERSIST_LOCAL_MACHINE,
        UserName="ARH",
    )
    try:
        if not library.CredWriteW(ctypes.byref(entry), 0):
            raise CredentialError("无法保存 Windows 凭据。", ctypes.get_last_error())
    finally:
        ctypes.memset(buffer, 0, len(data))


def delete(target: str) -> None:
    library = _wincred()
    if not library.CredDeleteW(target, _GENERIC, 0):
        code = ctypes.get_last_error()
        if code != _NOT_FOUND:
            raise CredentialError("无法清除 Windows 凭据。", code)
