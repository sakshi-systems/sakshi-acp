"""Read Linux process records from procfs."""

import os
from collections.abc import Iterator
from functools import partial
from pathlib import Path

from . import ProcessRecord


class LinuxReader:
    user_end_guard = r"""
# Redirection opens this shell's own status.
cap_eff_seen=
while :; do
    if ! read -r key value extra; then
        [ -z "$key$value$extra" ] || exit 1
        break
    fi
    case "$key" in
        CapEff:*)
            [ "$key" = CapEff: ] && [ -z "$cap_eff_seen$extra" ] &&
                [ "$value" = 0000000000000000 ] || exit 1
            cap_eff_seen=yes
            ;;
    esac
done < /proc/self/status || exit 1
[ "$cap_eff_seen" = yes ] || exit 1
"""

    def __init__(self, proc_root: str = "/proc", clock_tick: int | None = None):
        self._proc_root = Path(proc_root)
        self._clock_tick = os.sysconf("SC_CLK_TCK") if clock_tick is None else clock_tick
        self._boot_time: int | None = None

    def _btime(self) -> int:
        if self._boot_time is None:
            with (self._proc_root / "stat").open("rb") as stat:
                for line in stat:
                    if line.startswith(b"btime "):
                        self._boot_time = int(line.split()[1])
                        break
                else:
                    raise ValueError("Missing btime in proc stat")
        return self._boot_time

    def read(self, pid: int) -> ProcessRecord | None:
        try:
            # Keep both reads tied to the same process even if its PID is reused.
            directory = os.open(self._proc_root / str(pid), os.O_RDONLY | os.O_DIRECTORY)
            try:
                opener = partial(os.open, dir_fd=directory)
                with open("stat", "rb", opener=opener) as stat_file:
                    stat = stat_file.read()
                with open("status", "rb", opener=opener) as status_file:
                    status = status_file.read()
            finally:
                os.close(directory)
        except (FileNotFoundError, ProcessLookupError):
            return None

        command_end = stat.rindex(b")")
        command = os.fsdecode(stat[stat.index(b"(") + 1:command_end])
        fields = stat[command_end + 1:].split()
        parent = int(fields[4 - 3])
        ticks = int(fields[22 - 3])
        for line in status.splitlines():
            if line.startswith(b"Uid:"):
                uid = int(line[len(b"Uid:"):].split()[0])
                break
        else:
            raise ValueError(f"Missing Uid in proc status for PID {pid}")
        started = int((self._btime() + ticks / self._clock_tick) * 1_000_000)
        return ProcessRecord(pid, parent, uid, started, command)

    def _records(self) -> Iterator[ProcessRecord]:
        for entry in self._proc_root.iterdir():
            if entry.name.isascii() and entry.name.isdecimal():
                record = self.read(int(entry.name))
                if record is not None:
                    yield record

    def children(self, pid: int) -> list[ProcessRecord]:
        return [record for record in self._records() if record.parent == pid]

    def of_user(self, uid: int) -> list[ProcessRecord]:
        return [record for record in self._records() if record.uid == uid]

    def now(self) -> int:
        uptime = float((self._proc_root / "uptime").read_bytes().split()[0])
        return int((self._btime() + uptime) * 1_000_000)
