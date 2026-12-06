"""Windows file permissions (access control lists): making a folder yours alone, and finding
who else can change a file or folder. Accounts are compared by their security identifiers
(SIDs), so it works whatever language Windows is set to.

Windows only; owner_only.py imports this only there."""

from __future__ import annotations

import ctypes
import functools
from ctypes import wintypes
from pathlib import Path

_FILE_OBJECT = 1  # SE_FILE_OBJECT
_DACL = 0x00000004  # DACL_SECURITY_INFORMATION
_PROTECTED_DACL = 0x80000000  # don't take permissions from the folder above
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED = 0
_INHERIT_ONLY = 0x08  # an entry only for what is created inside, not the item itself
# Rights that let an account change an item or what is in it.
_CHANGE = (
    0x00000002  # write data, or add a file
    | 0x00000004  # append data, or add a folder
    | 0x00000010  # write extended attributes
    | 0x00000040  # delete what is inside
    | 0x00010000  # delete
    | 0x00040000  # change the permissions
    | 0x00080000  # take ownership
    | 0x10000000  # all rights
    | 0x40000000  # write
)
_TRUSTED = {
    "S-1-5-18",  # the system itself (SYSTEM)
    "S-1-5-32-544",  # the computer's administrators
    "S-1-3-0",  # the creator of an item (stands for its owner)
    "S-1-3-4",  # the owner of an item
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # Windows' installer
}


class _AceHeader(ctypes.Structure):
    _fields_ = [
        ("AceType", ctypes.c_ubyte),
        ("AceFlags", ctypes.c_ubyte),
        ("AceSize", ctypes.c_ushort),
    ]


class _AllowedAce(ctypes.Structure):
    _fields_ = [("Header", _AceHeader), ("Mask", wintypes.DWORD), ("SidStart", wintypes.DWORD)]


class _AclSize(ctypes.Structure):
    _fields_ = [
        ("AceCount", wintypes.DWORD),
        ("AclBytesInUse", wintypes.DWORD),
        ("AclBytesFree", wintypes.DWORD),
    ]


@functools.cache
def _api() -> tuple[ctypes.WinDLL, ctypes.WinDLL]:
    advapi = ctypes.WinDLL("advapi32")  # their own copies, so the types set here stay here
    kernel = ctypes.WinDLL("kernel32")
    p, dword = ctypes.c_void_p, wintypes.DWORD
    advapi.GetNamedSecurityInfoW.restype = dword
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, dword] + [
        ctypes.POINTER(p)
    ] * 5
    advapi.SetNamedSecurityInfoW.restype = dword
    advapi.SetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, dword, p, p, p, p]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        dword,
        ctypes.POINTER(p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi.GetSecurityDescriptorDacl.argtypes = [
        p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetAclInformation.argtypes = [p, p, dword, ctypes.c_int]
    advapi.GetAce.argtypes = [p, dword, ctypes.POINTER(p)]
    advapi.ConvertSidToStringSidW.argtypes = [p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR,
        p,
        wintypes.LPWSTR,
        ctypes.POINTER(dword),
        wintypes.LPWSTR,
        ctypes.POINTER(dword),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, dword, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        p,
        dword,
        ctypes.POINTER(dword),
    ]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [p]
    return advapi, kernel


def _sid_text(advapi: ctypes.WinDLL, kernel: ctypes.WinDLL, sid: int) -> str:
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return ""
    try:
        return text.value or ""
    finally:
        kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))


@functools.cache
def user_sid() -> str:
    """The SID of the account AI Taskyard runs as."""
    advapi, kernel = _api()
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError("can't read this account's identity")
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, _TOKEN_USER, buffer, size, ctypes.byref(size)):
            raise OSError("can't read this account's identity")
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER starts with it
        return _sid_text(advapi, kernel, sid)
    finally:
        kernel.CloseHandle(token)


def make_private(folder: Path) -> bool:
    """Let only you, SYSTEM and the administrators into `folder` and all that will be in it,
    whatever the folder above allows. False if Windows refused."""
    advapi, kernel = _api()
    try:
        me = user_sid()
    except OSError:
        return False
    sddl = f"D:P(A;OICI;FA;;;{me})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        return False
    try:
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not advapi.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ):
            return False
        done = advapi.SetNamedSecurityInfoW(
            str(folder), _FILE_OBJECT, _DACL | _PROTECTED_DACL, None, None, dacl, None
        )
        return done == 0
    finally:
        kernel.LocalFree(descriptor)


def others_who_can_change(path: Path) -> list[str]:
    """The accounts other than you (and SYSTEM, the administrators and Windows' installer) that
    can change `path`, by name where Windows knows it."""
    advapi, kernel = _api()
    dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    failed = advapi.GetNamedSecurityInfoW(
        str(path),
        _FILE_OBJECT,
        _DACL,
        None,
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if failed:
        raise OSError(f"can't read the permissions of {path} (error {failed})")
    try:
        if not dacl.value:
            return ["everyone"]  # no permissions at all, as on some USB drives: anyone may
        size = _AclSize()
        if not advapi.GetAclInformation(
            dacl, ctypes.byref(size), ctypes.sizeof(size), _ACL_SIZE_INFORMATION
        ):
            raise OSError(f"can't read the permissions of {path}")
        trusted = _TRUSTED | {user_sid()}
        found: list[str] = []
        for index in range(size.AceCount):
            ace = ctypes.c_void_p()
            if not advapi.GetAce(dacl, index, ctypes.byref(ace)):
                continue
            entry = ctypes.cast(ace, ctypes.POINTER(_AllowedAce)).contents
            header = entry.Header
            if header.AceType != _ACCESS_ALLOWED or header.AceFlags & _INHERIT_ONLY:
                continue
            if not entry.Mask & _CHANGE:
                continue
            sid = ace.value + _AllowedAce.SidStart.offset
            if _sid_text(advapi, kernel, sid) in trusted:
                continue
            name = _account_name(advapi, sid) or _sid_text(advapi, kernel, sid)
            if name not in found:
                found.append(name)
        return found
    finally:
        kernel.LocalFree(descriptor)


def _account_name(advapi: ctypes.WinDLL, sid: int) -> str:
    name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
    name_size, domain_size, kind = wintypes.DWORD(256), wintypes.DWORD(256), ctypes.c_int()
    if not advapi.LookupAccountSidW(
        None,
        sid,
        name,
        ctypes.byref(name_size),
        domain,
        ctypes.byref(domain_size),
        ctypes.byref(kind),
    ):
        return ""
    return f"{domain.value}\\{name.value}" if domain.value else name.value
