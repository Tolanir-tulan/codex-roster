"""Private, short-lived copies for confirmed Windows sandbox traversal failures."""
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import stat
import time
import uuid

from .workspace import UNSAFE_ATTRIBUTES, sensitive


_MAX_BYTES = 32 * 1024 * 1024
_MAX_ENTRIES = 1024
_UNSAFE = "Cannot safely snapshot this read-only working_directory"

if os.name == "nt":
    import msvcrt

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _security = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel.CreateFileW.restype = wintypes.HANDLE


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]


def _check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


def _token_sid(kind):
    # TokenUser starts with a SID_AND_ATTRIBUTES. TokenLogonSid is a
    # TOKEN_GROUPS with exactly one entry after the aligned group count.
    data = ctypes.create_string_buffer(256)
    size = wintypes.DWORD()
    token = wintypes.HANDLE(-4)  # GetCurrentProcessToken pseudo-handle.
    _check(_security.GetTokenInformation(token, kind, data, len(data), ctypes.byref(size)))
    offset = 0
    if kind == 28:
        if wintypes.DWORD.from_buffer(data).value != 1:
            raise PermissionError(_UNSAFE)
        offset = ctypes.sizeof(ctypes.c_void_p)
    sid = ctypes.c_void_p.from_buffer(data, offset)
    text = wintypes.LPWSTR()
    _check(_security.ConvertSidToStringSidW(sid, ctypes.byref(text)))
    try:
        return text.value
    finally:
        _kernel.LocalFree(text)


def _descriptor():
    user, logon = _token_sid(1), _token_sid(28)
    if not re.fullmatch(r"S-1-5-5-\d+-\d+", logon):
        raise PermissionError(_UNSAFE)
    # A restricted token can require its logon SID as well as the user's
    # SID. Never grant Users, Everyone, or other logon sessions access.
    # FILE_TRAVERSE is only for containers. Copied files need read access.
    return f"O:{user}D:P(A;OICI;FA;;;{user})(A;CI;FRFX;;;{logon})(A;OI;FR;;;{logon})"


def _owner_and_dacl(descriptor):
    text = wintypes.LPWSTR()
    _check(_security.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, 5, ctypes.byref(text), None))
    try:
        # Windows may mark an ACL as auto-inherited during creation. Still
        # require protection, the exact owner and every ACE in order.
        return text.value.replace("D:PAI(", "D:P(")
    finally:
        _kernel.LocalFree(text)


def _open(path, access):
    # Disallow replacement while descending through an ancestor. Never
    # resolve the final component through a junction or a symlink.
    flags = 0x02000000 | 0x00200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
    handle = wintypes.HANDLE(_kernel.CreateFileW(str(path), access, 1, None, 3, flags, None))
    _check(handle.value != wintypes.HANDLE(-1).value)
    return handle


def _pin(directory, stack, access=0):
    # Windows ignores sharing restrictions on metadata-only handles.
    handle = _open(directory, access | 0x20)  # FILE_TRAVERSE
    stack.callback(_kernel.CloseHandle, handle)
    info = (wintypes.DWORD * 2)()  # FileAttributeTagInfo
    _check(_kernel.GetFileInformationByHandleEx(handle, 9, info, ctypes.sizeof(info)))
    if info[0] & UNSAFE_ATTRIBUTES or not info[0] & stat.FILE_ATTRIBUTE_DIRECTORY:
        raise ValueError(_UNSAFE)
    return handle


class _RemoveCreated:
    """Run on the cleanup thread, in the original handle/child/parent order."""
    def __init__(self):
        # Bound the total backoff even if many of the copied files are locked.
        self.remaining_ms = 3000

    def __call__(self, remove):
        for delay in (50, 100, 200, 400, 800):
            try:
                remove()
                return
            except OSError as exc:
                # ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION only.
                if getattr(exc, "winerror", None) not in (32, 33) or delay > self.remaining_ms:
                    raise
            self.remaining_ms -= delay
            time.sleep(delay / 1000)
        remove()


def _private_directory(path, stack, remove):
    descriptor = ctypes.c_void_p()
    _check(_security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        _descriptor(), 1, ctypes.byref(descriptor), None))
    try:
        attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        # The protected DACL must apply at creation, even in a shared parent.
        _check(_kernel.CreateDirectoryW(str(path), ctypes.byref(attributes)))
        stack.callback(remove, path.rmdir)
        handle = _pin(path, stack, 0x20000)  # READ_CONTROL
        actual = ctypes.c_void_p()
        status = _security.GetSecurityInfo(handle, 1, 5, None, None, None, None, ctypes.byref(actual))
        if status:
            raise ctypes.WinError(status)
        try:
            if _owner_and_dacl(actual) != _owner_and_dacl(descriptor):
                raise PermissionError(_UNSAFE)
        finally:
            _kernel.LocalFree(actual)
    finally:
        _kernel.LocalFree(descriptor)


def _reader(path):
    handle = _open(path, 0x80000000)  # GENERIC_READ
    try:
        fd = msvcrt.open_osfhandle(handle.value, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _kernel.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def _pin_tree(path, stack, *, create=False):
    if not re.fullmatch(r"[A-Za-z]:", path.drive) or _kernel.GetDriveTypeW(path.anchor) != 3:
        raise ValueError(_UNSAFE)
    for current in (*reversed(path.parents), path):
        if current == Path(path.anchor):
            continue
        try:
            _pin(current, stack)
        except FileNotFoundError:
            if not create:
                raise
            current.mkdir(exist_ok=True)
            _pin(current, stack)


def snapshot(source, trees, cleanup):
    """Register only objects we created, in child-before-parent cleanup order."""
    if (not source.is_absolute() or not trees.is_absolute() or sensitive(source) or not source.name
            or ".." in source.parts or ".." in trees.parts
            or source.is_relative_to(trees) or trees.is_relative_to(source)):
        raise ValueError(_UNSAFE)
    target = trees / ("read-" + uuid.uuid4().hex)
    remove = _RemoveCreated()
    with ExitStack() as inputs:
        _pin_tree(source, inputs)
        _pin_tree(trees, cleanup, create=True)
        _private_directory(target, cleanup, remove)
        remaining = _MAX_BYTES
        observed = {}

        def copy(directory, destination, depth):
            nonlocal remaining
            if depth > 32:
                raise ValueError(_UNSAFE)
            observed[directory] = directory.lstat()
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if (len(observed) > _MAX_ENTRIES or sensitive(Path(name)) or ":" in name
                            or name.endswith((" ", ".")) or Path(name).is_reserved()):
                        raise ValueError(_UNSAFE)
                    path, dest = directory / name, destination / name
                    info = path.lstat()
                    if info.st_file_attributes & UNSAFE_ATTRIBUTES:
                        raise ValueError(_UNSAFE)
                    if stat.S_ISDIR(info.st_mode):
                        _pin(path, inputs)
                        dest.mkdir()
                        cleanup.callback(remove, dest.rmdir)
                        _pin(dest, cleanup)
                        copy(path, dest, depth + 1)
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
                        raise ValueError(_UNSAFE)
                    stream = inputs.enter_context(_reader(path))
                    opened = os.fstat(stream.fileno())
                    if (not os.path.samestat(info, opened) or opened.st_file_attributes & UNSAFE_ATTRIBUTES
                            or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
                        raise ValueError(_UNSAFE)
                    observed[path] = info
                    with dest.open("xb") as output:
                        cleanup.callback(remove, dest.unlink)
                        data = stream.read(info.st_size + 1)
                        if len(data) != info.st_size:
                            raise ValueError(_UNSAFE)
                        output.write(data)
                    remaining -= info.st_size

        copy(source, target, 0)
        for path, before in observed.items():
            after = path.lstat()
            if (not os.path.samestat(before, after) or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_size != after.st_size or before.st_nlink != after.st_nlink):
                raise ValueError(_UNSAFE)
    return target
