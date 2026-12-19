"""Verify Linux process records against a captured procfs and ps output."""

import os
import shutil
import sys
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest

from sakshi_acp.platforms import process_reader
from sakshi_acp.platforms.linux import LinuxReader

_FIXTURES = Path(__file__).parent / "fixtures"
_PROC = _FIXTURES / "linux-proc"
_PIDS = [755748, 755749, 755750, 755751]
_CHILDREN = [755750, 755751]


@pytest.fixture
def proc_copy(tmp_path):
    return shutil.copytree(_PROC, tmp_path / "proc")


def test_records_match_captured_ps():
    reader = LinuxReader(str(_PROC), clock_tick=100)
    starts = {}
    for line in (_FIXTURES / "linux-proc-ps.txt").read_text().splitlines()[1:]:
        pid, parent, uid, weekday, month, day, time, year, command = line.split(maxsplit=8)
        ps_start = parsedate_to_datetime(
            f"{weekday} {month} {day} {time} {year}"
        ).replace(tzinfo=timezone.utc)
        record = reader.read(int(pid))
        assert record is not None
        assert (record.pid, record.parent, record.uid) == (int(pid), int(parent), int(uid))
        assert record.command_name == command
        assert record.started // 1_000_000 == int(ps_start.timestamp())
        starts[record.pid] = record.started

    assert sorted(starts) == _PIDS
    assert starts[755750] - starts[755749] == 40_000
    assert starts[755751] - starts[755749] == 540_000
    assert reader.now() == int((1796807765 + 796624.84) * 1_000_000)
    assert reader.now() >= max(starts.values())


def test_listings_read_only_pid_entries(monkeypatch):
    reader = LinuxReader(str(_PROC), clock_tick=100)
    assert reader.read(1) is None
    read = reader.read
    visited = []

    def track_read(pid):
        visited.append(pid)
        return read(pid)

    monkeypatch.setattr(reader, "read", track_read)
    assert sorted(record.pid for record in reader.children(755749)) == _CHILDREN
    assert sorted(visited) == _PIDS
    visited.clear()
    assert sorted(record.pid for record in reader.of_user(1002)) == _PIDS
    assert sorted(visited) == _PIDS


def test_command_bytes_survive_reads_and_listings(proc_copy):
    command = b"a) b (c\xff"
    process = proc_copy / "755750"
    for name in ("stat", "status"):
        path = process / name
        path.write_bytes(path.read_bytes().replace(b"a) b (c", command, 1))

    reader = LinuxReader(str(proc_copy), clock_tick=100)
    record = reader.read(755750)
    assert record is not None
    assert os.fsencode(record.command_name) == command
    assert sorted(record.pid for record in reader.children(755749)) == _CHILDREN
    assert sorted(record.pid for record in reader.of_user(1002)) == _PIDS


def test_listings_filter_by_real_uid(proc_copy):
    status = proc_copy / "755750" / "status"
    status.write_bytes(status.read_bytes().replace(b"Uid:\t1002\t1002", b"Uid:\t2001\t1002"))

    reader = LinuxReader(str(proc_copy), clock_tick=100)
    record = reader.read(755750)
    assert record is not None
    assert record.uid == 2001
    assert [record.pid for record in reader.of_user(2001)] == [755750]
    assert sorted(record.pid for record in reader.of_user(1002)) == [755748, 755749, 755751]
    assert reader.of_user(2002) == []


@pytest.mark.parametrize("remove_status", [False, True])
def test_pid_reuse_between_stat_and_status(proc_copy, monkeypatch, remove_status):
    pid = 755750
    reader = LinuxReader(str(proc_copy), clock_tick=100)
    original = reader.read(pid)
    assert original is not None

    process = proc_copy / str(pid)
    retired = proc_copy / "retired"
    replacement = proc_copy / "replacement"
    shutil.copytree(process, replacement)
    stat = replacement / "stat"
    stat.write_bytes(stat.read_bytes().replace(b" 79662404 ", b" 79662414 "))
    status = replacement / "status"
    status.write_bytes(status.read_bytes().replace(b"Uid:\t1002", b"Uid:\t2001"))
    open_file = os.open

    def swap_before_status(path, flags, *args, **kwargs):
        if path == "status":
            process.rename(retired)
            replacement.rename(process)
            if remove_status:
                (retired / "status").unlink()
        return open_file(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap_before_status)
        record = reader.read(pid)

    reused = reader.read(pid)
    assert reused is not None
    assert reused.started != original.started
    assert reused.uid != original.uid
    if remove_status:
        assert record is None
    else:
        assert record is not None
        assert record.started == original.started
        assert record.uid == original.uid


@pytest.mark.parametrize("platform", ["linux", "linux2"])
def test_factory_selects_linux(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    assert isinstance(process_reader(), LinuxReader)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="requires live Linux procfs")
def test_current_process_matches_os():
    pid = os.getpid()
    record = LinuxReader().read(pid)
    assert record is not None
    assert (record.pid, record.parent, record.uid) == (pid, os.getppid(), os.getuid())
