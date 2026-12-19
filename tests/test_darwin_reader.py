"""Verify Darwin process records against ps, os, and controlled native calls."""

import ctypes
import errno
import os
import struct
import subprocess
import sys
from dataclasses import replace
from datetime import timezone
from email.utils import parsedate_to_datetime

import pytest

from sakshi_acp.platforms import ProcessRecord, process_reader
from sakshi_acp.types import UnsupportedPlatform

if sys.platform != "darwin":
    pytest.skip("Darwin process reader requires macOS", allow_module_level=True)

from sakshi_acp.platforms import darwin


def test_current_process_matches_os_and_ps():
    reader = process_reader()
    pid = os.getpid()
    record = reader.read(pid)
    assert record is not None
    assert (record.pid, record.parent, record.uid) == (pid, os.getppid(), os.getuid())

    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    command = subprocess.check_output(["ps", "-p", str(pid), "-o", "comm="], text=True, env=env)
    # uv invokes Python through a symlink, which ps can report as the command path.
    assert record.command_name == os.path.basename(os.path.realpath(command.strip()))[:16]
    start = subprocess.check_output(["ps", "-p", str(pid), "-o", "lstart="], text=True, env=env)
    ps_start = parsedate_to_datetime(start.strip()).replace(tzinfo=timezone.utc)
    assert int(ps_start.timestamp()) * 1_000_000 <= record.started <= reader.now()

    assert reader.read(pid) == record
    assert record in reader.of_user(os.getuid())


def test_child_is_listed_until_it_exits_and_is_reaped():
    reader = process_reader()
    command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as child:
        try:
            records = reader.children(os.getpid())
            assert child.pid in [record.pid for record in records]
            child.communicate(timeout=5)
            assert reader.read(child.pid) is None
        finally:
            if child.poll() is None:
                child.kill()


def test_process_record_identity_uses_pid_and_start():
    record = ProcessRecord(123, 1, 501, 456, "python")
    for changed in (
        replace(record, parent=2),
        replace(record, uid=502),
        replace(record, command_name="sh"),
    ):
        assert changed == record
        assert hash(changed) == hash(record)
    assert replace(record, pid=124) != record
    assert replace(record, started=457) != record


def test_children_filters_vanished_and_reparented_processes(monkeypatch):
    parent = 100
    valid = ProcessRecord(101, parent, 501, 456, "python")
    reparented = ProcessRecord(103, 1, 501, 456, "python")

    def list_children(pid, buffer, size):
        assert pid == parent
        buffer[:3] = [101, 102, 103]
        return 3

    reader = darwin.DarwinReader()
    monkeypatch.setattr(darwin, "_proc_listchildpids", list_children)
    monkeypatch.setattr(reader, "read", {101: valid, 102: None, 103: reparented}.__getitem__)
    assert reader.children(parent) == [valid]


@pytest.mark.parametrize("error", [None, errno.EPERM])
def test_zero_child_count_uses_errno_from_the_current_call(monkeypatch, error):
    def list_children(pid, buffer, size):
        assert ctypes.get_errno() == 0
        if error is not None:
            ctypes.set_errno(error)
        return 0

    monkeypatch.setattr(darwin, "_proc_listchildpids", list_children)
    reader = darwin.DarwinReader()
    previous = ctypes.get_errno()
    try:
        ctypes.set_errno(errno.EINVAL)
        if error is None:
            assert reader.children(100) == []
        else:
            with pytest.raises(OSError) as raised:
                reader.children(100)
            assert raised.value.errno == error
    finally:
        ctypes.set_errno(previous)


def test_children_retries_a_full_buffer_before_reading_pids(monkeypatch):
    parent = 100
    sizes = []
    reads = []
    final_pids = list(range(201, 221))

    def list_children(pid, buffer, size):
        assert pid == parent
        assert ctypes.get_errno() == 0
        sizes.append(size)
        if len(sizes) == 1:
            buffer[:] = list(range(101, 117))
            ctypes.set_errno(errno.EINVAL)
            return len(buffer)
        buffer[:len(final_pids)] = final_pids
        return len(final_pids)

    def read(pid):
        reads.append(pid)
        return ProcessRecord(pid, parent, 501, 456, "python")

    reader = darwin.DarwinReader()
    monkeypatch.setattr(darwin, "_proc_listchildpids", list_children)
    monkeypatch.setattr(reader, "read", read)
    records = reader.children(parent)
    assert sizes == [16 * ctypes.sizeof(ctypes.c_int), 32 * ctypes.sizeof(ctypes.c_int)]
    assert reads == final_pids
    assert [record.pid for record in records] == final_pids


@pytest.mark.parametrize(("uid", "mib_uid"), [(501, 501), (0xFFFF_FFFF, -1)])
def test_of_user_returns_matching_real_uids_and_preserves_command_bytes(monkeypatch, uid, mib_uid):
    command = b"worker-1234567\xe2\x82"
    payload = bytearray(3 * 648 + 1)
    for offset, pid, record_uid, name in (
        (0, 123, uid, command),
        (648, 124, 502, b"changed-user"),
        (1296, 125, uid, b"next"),
    ):
        struct.pack_into("=i", payload, offset + 40, pid)
        struct.pack_into("=I", payload, offset + 392, record_uid)
        payload[offset + 243:offset + 243 + len(name)] = name
    payload[1296 + 248] = ord("x")  # Bytes after the command's first NUL are ignored.

    calls = []

    def sysctl(mib, length, buffer, size_ptr, new, newlen):
        calls.append(list(mib[:length]))
        size = ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_size_t))
        if buffer is None:
            size[0] = 648
        else:
            assert size[0] >= len(payload)
            ctypes.memmove(buffer, bytes(payload), len(payload))
            size[0] = len(payload)
        return 0

    monkeypatch.setattr(darwin, "_sysctl", sysctl)
    records = darwin.DarwinReader().of_user(uid)
    assert calls == [[1, 14, 6, mib_uid], [1, 14, 6, mib_uid]]
    assert [record.pid for record in records] == [123, 125]
    assert [record.uid for record in records] == [uid, uid]
    assert os.fsencode(records[0].command_name) == command
    assert records[1].command_name == "next"


def test_factory_selects_darwin_and_refuses_other_platforms(monkeypatch):
    assert isinstance(process_reader(), darwin.DarwinReader)
    monkeypatch.setattr(sys, "platform", "freebsd")
    with pytest.raises(UnsupportedPlatform, match=r"freebsd.*macOS and Linux") as raised:
        process_reader()
    assert raised.value.platform == "freebsd"
