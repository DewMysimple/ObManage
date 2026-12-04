"""Content versions for mirror baselines, independent of other persisted snapshots."""
from __future__ import annotations

import ctypes
import os
import struct
from dataclasses import dataclass, field

from .paths import native
from .models import EvidenceKind
from .scanning.metrics import count


class _FileBasicInfo(ctypes.Structure):
    _fields_ = (("created", ctypes.c_int64), ("accessed", ctypes.c_int64),
                ("written", ctypes.c_int64), ("changed", ctypes.c_int64),
                ("attributes", ctypes.c_uint32))


if os.name == "nt":
    import msvcrt
    from ctypes import wintypes as w

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open = _kernel.CreateFileW
    _open.argtypes = w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE
    _open.restype = w.HANDLE
    _query = _kernel.GetFileInformationByHandleEx
    _query.argtypes = w.HANDLE, ctypes.c_int, ctypes.POINTER(_FileBasicInfo), w.DWORD
    _query.restype = w.BOOL
    _close = _kernel.CloseHandle
    _close.argtypes = (w.HANDLE,)
    _control = _kernel.DeviceIoControl
    _control.argtypes = (w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD,
                         ctypes.POINTER(w.DWORD), w.LPVOID)
    _control.restype = w.BOOL


_USN_V2_PREFIX = struct.Struct("<IHHQQq")
_FILE_READ_ATTRIBUTES = 0x80
READ_CONTENT_ACCESS = _FILE_READ_ATTRIBUTES | 0x0001  # FILE_READ_DATA
REVIEW_METADATA_ACCESS = _FILE_READ_ATTRIBUTES | 0x10000  # DELETE participates in share checks


def _journal_id(handle):
    # An NTFS journal may be recreated or restamped on the same volume. A USN
    # from one generation cannot identify file content in a different generation.
    info = ctypes.create_string_buffer(128)
    size = w.DWORD()
    if (_control(handle, 0x900F4, None, 0, info, len(info), ctypes.byref(size), None)
            and size.value >= 56):  # USN_JOURNAL_DATA_V0 or later.
        return struct.unpack_from("<Q", info)[0] or None
    return None


def _ntfs_version(handle, inode):
    # With no input Windows returns USN_RECORD_V2. A volume without a readable
    # journal has no trusted version; never create or modify a journal to get one.
    record = ctypes.create_string_buffer(1024)
    size = w.DWORD()
    if (not _control(handle, 0x900EB, None, 0, record, len(record), ctypes.byref(size), None)
            or size.value < _USN_V2_PREFIX.size):
        return None
    length, major, _, file_id, _, usn = _USN_V2_PREFIX.unpack_from(record)
    if not 60 <= length <= size.value or major != 2 or file_id != inode or usn <= 0:
        return None
    journal = _journal_id(handle)
    info = _FileBasicInfo()
    if journal is not None and _query(handle, 0, ctypes.byref(info), ctypes.sizeof(info)) and info.changed > 0:
        return f"{journal:x}:{info.changed}:{usn}"
    return None


def journal_generation(root):
    handle = _open(native(root), 0x80, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        return None
    try:
        return _journal_id(handle)
    finally:
        _close(handle)


def _reviewed_fd(path, sequential=False, *, access=READ_CONTENT_ACCESS):
    path = native(path)
    flags = 0x00200000 | (0x08000000 if sequential else 0)  # OPEN_REPARSE_POINT, SEQUENTIAL_SCAN
    share = 7 if access == _FILE_READ_ATTRIBUTES else 1 | 4
    handle = _open(path, access, share, None, 3, flags, None)
    # No delete disposition is requested. If the ACL or an existing reader
    # denies DELETE access, the original data open still excludes writers.
    if (access == REVIEW_METADATA_ACCESS and handle == ctypes.c_void_p(-1).value
            and ctypes.get_last_error() in (5, 32)):
        handle = _open(path, READ_CONTENT_ACCESS, share, None, 3, flags, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = path
        raise error
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise


def open_reviewed_file(path, *, sequential=False):
    """Exclude concurrent writers during the observation; permit the mirror's atomic rename."""
    if os.name != "nt":
        return open(native(path), "rb")
    fd = _reviewed_fd(path, sequential)
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _file_version(path, state, volume, *, attributes_only):
    if not state["inode"]:
        return None
    if os.name != "nt":
        return state["ctime_ns"]
    if not volume.lower().startswith("\\\\?\\volume{") or not volume.lower().endswith(":ntfs"):
        return None
    count("ntfs_version_queries")
    if attributes_only:
        count("ntfs_metadata_hints")
    try:
        fd = _reviewed_fd(path, access=_FILE_READ_ATTRIBUTES if attributes_only else REVIEW_METADATA_ACCESS)
        try:
            observed = os.fstat(fd)
            if ((observed.st_dev, observed.st_ino, observed.st_size, observed.st_mtime_ns)
                    != (state["device"], state["inode"], state["size"], state["mtime_ns"])):
                return None
            return _ntfs_version(msvcrt.get_osfhandle(fd), observed.st_ino)
        finally:
            os.close(fd)
    except OSError:
        return None


def file_version(path, state, volume):
    """Obtain a change token for the exact file, requiring a closed writer on Windows."""
    return _file_version(path, state, volume, attributes_only=False)


def preview_version_hint(path, state, volume):
    """Probe NTFS metadata without opening file data. An open writer can still be
    buffering changes, so this token can only filter provisional display rows."""
    return _file_version(path, state, volume, attributes_only=True)


@dataclass(frozen=True, slots=True)
class FileEvidence:
    version: str | int | None
    digest: str
    # For explaining this observation only. Never becomes part of a durable version or baseline.
    kind: EvidenceKind = field(default=EvidenceKind.HASHED, compare=False)

    def observed(self, kind):
        return self if self.kind == kind else FileEvidence(self.version, self.digest, kind)

    def baseline(self, state):
        return dict(state, content_version=self.version)
