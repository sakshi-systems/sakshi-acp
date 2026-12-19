"""Read Darwin's LP64 process records through sysctl and libproc."""

import ctypes
import ctypes.util
import errno
import os
import struct
import time

from . import ProcessRecord

_CTL_KERN = 1
_KERN_PROC = 14
_KERN_PROC_PID = 1
_KERN_PROC_RUID = 6
_RECORD_SIZE = 648
_MAX_PID = (1 << 31) - 1
_MAX_UID = (1 << 32) - 1

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_sysctl = _libc.sysctl
_sysctl.argtypes = (
    ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
)
_sysctl.restype = ctypes.c_int

_proc_listchildpids = _libc.proc_listchildpids
_proc_listchildpids.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
_proc_listchildpids.restype = ctypes.c_int


def _decode(buffer: ctypes.Array, offset: int = 0) -> ProcessRecord:
    # Offsets in the LP64 kinfo_proc layout returned by KERN_PROC.
    seconds, microseconds = struct.unpack_from("=qi", buffer, offset)
    pid, = struct.unpack_from("=i", buffer, offset + 40)
    uid, = struct.unpack_from("=I", buffer, offset + 392)
    parent, = struct.unpack_from("=i", buffer, offset + 560)
    command = buffer[offset + 243:offset + 260].split(b"\0", 1)[0]
    return ProcessRecord(pid, parent, uid, seconds * 1_000_000 + microseconds, os.fsdecode(command))


def _query(selector: int, value: int, buffer: ctypes.Array | None = None) -> int:
    # The MIB carries uid_t values in signed int slots with the same 32 bits.
    mib = (ctypes.c_int * 4)(_CTL_KERN, _KERN_PROC, selector, value)
    size = ctypes.c_size_t(0 if buffer is None else ctypes.sizeof(buffer))
    if _sysctl(mib, len(mib), buffer, ctypes.byref(size), None, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return size.value


class DarwinReader:
    user_end_guard = ""

    def read(self, pid: int) -> ProcessRecord | None:
        if not 0 <= pid <= _MAX_PID:
            raise ValueError(f"PID out of range: {pid}")
        buffer = ctypes.create_string_buffer(_RECORD_SIZE)
        try:
            size = _query(_KERN_PROC_PID, pid, buffer)
        except ProcessLookupError:
            return None
        if size == 0:
            return None
        if size != _RECORD_SIZE:
            raise OSError(errno.EIO, f"Unexpected kinfo_proc size: {size}")
        return _decode(buffer)

    def children(self, pid: int) -> list[ProcessRecord]:
        if not 0 <= pid <= _MAX_PID:
            raise ValueError(f"PID out of range: {pid}")
        capacity = 16
        while True:
            pids = (ctypes.c_int * capacity)()
            size = ctypes.sizeof(pids)
            ctypes.set_errno(0)
            count = _proc_listchildpids(pid, pids, size)
            error = ctypes.get_errno()
            if count < 0 or (count == 0 and error):
                raise OSError(error, os.strerror(error))
            if count < capacity:
                break
            capacity *= 2

        records = []
        for child_pid in pids[:count]:
            record = self.read(child_pid)
            if record is not None and record.parent == pid:
                records.append(record)
        return records

    def of_user(self, uid: int) -> list[ProcessRecord]:
        if not 0 <= uid <= _MAX_UID:
            raise ValueError(f"UID out of range: {uid}")
        size = _query(_KERN_PROC_RUID, uid)
        # Leave room for processes started after the sizing call.
        buffer = ctypes.create_string_buffer(size + 16 * _RECORD_SIZE)
        used = _query(_KERN_PROC_RUID, uid, buffer)
        records = []
        for index in range(used // _RECORD_SIZE):
            record = _decode(buffer, index * _RECORD_SIZE)
            # Credentials can change between the kernel's filter and its copy.
            if record.uid == uid:
                records.append(record)
        return records

    def now(self) -> int:
        return time.time_ns() // 1000
