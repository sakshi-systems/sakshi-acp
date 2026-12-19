"""Process identities and the system queries that produce them."""

import sys
from dataclasses import dataclass, field
from typing import Protocol

from ..types import UnsupportedPlatform


@dataclass(frozen=True)
class ProcessRecord:
    """A process identified by PID and start time in Unix-epoch microseconds."""

    pid: int
    parent: int = field(compare=False)
    uid: int = field(compare=False)
    started: int
    command_name: str = field(compare=False)


class ProcessReaderProtocol(Protocol):
    def read(self, pid: int) -> ProcessRecord | None:
        """Read one process, or return None if it has vanished."""
        ...

    def children(self, pid: int) -> list[ProcessRecord]:
        """Read the direct children of a process."""
        ...

    def of_user(self, uid: int) -> list[ProcessRecord]:
        """Read the processes of a real user ID."""
        ...

    def now(self) -> int:
        """Return the current time in Unix-epoch microseconds."""
        ...


def process_reader() -> ProcessReaderProtocol:
    """Construct the process reader for the current platform."""
    if sys.platform == "darwin":
        from .darwin import DarwinReader

        return DarwinReader()
    if sys.platform.startswith("linux"):
        from .linux import LinuxReader

        return LinuxReader()
    raise UnsupportedPlatform(sys.platform)
