"""Verify Darwin process records with controlled native calls."""

import ctypes
import os
import struct
import sys
from dataclasses import replace

import pytest

from sakshi_acp.platforms import ProcessRecord, process_reader
from sakshi_acp.types import UnsupportedPlatform

if sys.platform != "darwin":
    pytest.skip("Darwin process reader requires macOS", allow_module_level=True)

from sakshi_acp.platforms import darwin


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
    struct.pack_into("=qi", payload, 0, 1_700_000_000, 321)
    struct.pack_into("=i", payload, 560, 42)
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
    assert records[0].parent == 42
    assert records[0].started == 1_700_000_000_000_321
    assert records[1].command_name == "next"


def test_clock_uses_epoch_microseconds(monkeypatch):
    monkeypatch.setattr(darwin.time, "time_ns", lambda: 1_700_000_000_000_321_999)
    assert darwin.DarwinReader().now() == 1_700_000_000_000_321


def test_factory_selects_darwin_and_refuses_other_platforms(monkeypatch):
    assert isinstance(process_reader(), darwin.DarwinReader)
    monkeypatch.setattr(sys, "platform", "freebsd")
    with pytest.raises(UnsupportedPlatform, match=r"freebsd.*macOS and Linux") as raised:
        process_reader()
    assert raised.value.platform == "freebsd"
