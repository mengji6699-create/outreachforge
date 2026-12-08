"""Restrict runtime files to the account that created them."""

import os
from pathlib import Path


def restrict_owner(path: Path):
    if os.name != "nt":
        path.chmod(0o600)
        return

    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = api.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
                        ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    secure = api.SetFileSecurityW
    secure.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    secure.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    # A protected DACL grants full access only to the file owner.
    if not convert("D:P(A;;FA;;;OW)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not secure(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)
