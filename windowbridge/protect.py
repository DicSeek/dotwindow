"""Windows current-user DPAPI for local chat data and settings.

This controls access to stored bytes, not the identity of a Dot worker.
No plaintext fallback; a protect/decrypt failure stops the operation.
"""

from __future__ import annotations

import ctypes as c
import os
from ctypes import wintypes as w


class ProtectionError(RuntimeError):
    pass


_MAGIC = b"DWBDP1\0"
_UI_FORBIDDEN = 0x1
_PBYTE = c.POINTER(c.c_ubyte)


class _Blob(c.Structure):
    _fields_ = [("size", w.DWORD), ("data", _PBYTE)]


def _input(data: bytes):
    backing = (c.c_ubyte * max(1, len(data)))()
    if data:
        c.memmove(backing, data, len(data))
    return _Blob(len(data), c.cast(backing, _PBYTE)), backing


def _transform(data: bytes, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise ProtectionError("Windows current-user DPAPI required")
    if not isinstance(data, bytes) or len(data) > 4 * 1024 * 1024:
        raise ProtectionError("Invalid protection input")
    crypt = c.WinDLL("crypt32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    from_data, in_mem = _input(data)
    salt, salt_mem = _input(b"Dot-Window-Bridge/local-record/v1")
    out = _Blob()
    local_free = kernel.LocalFree
    local_free.argtypes = [w.HLOCAL]
    local_free.restype = w.HLOCAL
    protect = crypt.CryptProtectData
    protect.argtypes = [
        c.POINTER(_Blob),
        w.LPCWSTR,
        c.POINTER(_Blob),
        c.c_void_p,
        c.c_void_p,
        w.DWORD,
        c.POINTER(_Blob),
    ]
    protect.restype = w.BOOL
    unprotect = crypt.CryptUnprotectData
    unprotect.argtypes = [
        c.POINTER(_Blob),
        c.c_void_p,
        c.POINTER(_Blob),
        c.c_void_p,
        c.c_void_p,
        w.DWORD,
        c.POINTER(_Blob),
    ]
    unprotect.restype = w.BOOL
    try:
        args = (
            c.byref(from_data),
            None,
            c.byref(salt),
            None,
            None,
            _UI_FORBIDDEN,
            c.byref(out),
        )
        ok = unprotect(*args) if decrypt else protect(*args)
        if not ok:
            raise ProtectionError(f"DPAPI operation failed ({c.get_last_error()})")
        return c.string_at(out.data, out.size)
    finally:
        if out.data:
            c.memset(out.data, 0, out.size)
            local_free(c.cast(out.data, w.HLOCAL))
        c.memset(in_mem, 0, c.sizeof(in_mem))
        c.memset(salt_mem, 0, c.sizeof(salt_mem))


def protect(data: bytes) -> bytes:
    return _MAGIC + _transform(data, False)


def unprotect(blob: bytes) -> bytes:
    if not isinstance(blob, bytes) or not blob.startswith(_MAGIC):
        raise ProtectionError("Unsupported protection format")
    return _transform(blob[len(_MAGIC) :], True)
