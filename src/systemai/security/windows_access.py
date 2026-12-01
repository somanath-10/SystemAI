from __future__ import annotations

import stat
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32security


def owner_dacl(*, inherit: bool = False):
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    acl = win32security.ACL()
    flags = win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE if inherit else 0
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, flags, win32con.GENERIC_ALL, sid)
    return sid, acl


def protect_path(path: Path, *, directory: bool) -> None:
    if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError(f"Refusing to secure a reparse point: {path}")
    sid, acl = owner_dacl(inherit=directory)
    info = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                             win32security.OWNER_SECURITY_INFORMATION)
    administrators = win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None)
    if info.GetSecurityDescriptorOwner() not in (sid, administrators):
        raise RuntimeError(f"Runtime path is owned by another account: {path}")
    win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                       win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
                                       None, None, acl, None)


def pipe_security():
    _, acl = owner_dacl()
    descriptor = win32security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = descriptor
    return attributes
