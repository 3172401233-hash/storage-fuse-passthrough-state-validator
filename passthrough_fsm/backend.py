"""The simulated underlying (backend) files.

In the real system these are regular files on the backing filesystem that the
FUSE daemon opens; with passthrough the kernel can also address them directly
through a passed file descriptor.  Here they are in-memory byte arrays with a
monotonic version counter (a stand-in for mtime/ctime/change cookies).
"""

from __future__ import annotations

from typing import List

from .model import BackendChange


class BackendFile:
    """Source-of-truth file content and version."""

    def __init__(self, inode: int, data: bytes = b""):
        self.inode = int(inode)
        self._data = bytearray(data)
        # Version 0 = empty file that has never been seeded; ``seed`` bumps it.
        self.version = 1 if data else 0
        self.changes: List[BackendChange] = []
        self._change_seq = 0

    @property
    def size(self) -> int:
        return len(self._data)

    def _record(self, kind: str, offset: int, length: int) -> BackendChange:
        self._change_seq += 1
        change = BackendChange(
            seq=self._change_seq,
            inode=self.inode,
            version=self.version,
            kind=kind,
            offset=offset,
            length=length,
        )
        self.changes.append(change)
        return change

    def seed(self, data: bytes) -> BackendChange:
        """Replace all content (scenario setup / external restore)."""
        self._data = bytearray(data)
        self.version += 1
        return self._record("seed", 0, len(data))

    def read_at(self, offset: int, length: int) -> bytes:
        """Return up to ``length`` bytes starting at ``offset``.

        Reads at/after EOF return ``b""``; short reads at EOF are returned
        naturally, matching regular file semantics.
        """
        if offset < 0:
            raise ValueError("negative offset: %r" % (offset,))
        if length < 0:
            raise ValueError("negative length: %r" % (length,))
        return bytes(self._data[offset:offset + length])

    def write_at(self, offset: int, data: bytes) -> int:
        """Write ``data`` at ``offset``, extending the file with zeroes."""
        if offset < 0:
            raise ValueError("negative offset: %r" % (offset,))
        if not data:
            return 0
        if offset > len(self._data):
            self._data.extend(b"\x00" * (offset - len(self._data)))
        end = offset + len(data)
        if end > len(self._data):
            self._data.extend(b"\x00" * (end - len(self._data)))
        self._data[offset:end] = data
        self.version += 1
        self._record("write", offset, len(data))
        return len(data)

    def truncate(self, size: int) -> BackendChange:
        """Set the file length to ``size`` (shrink drops tail, grow zero-fills)."""
        if size < 0:
            raise ValueError("negative size: %r" % (size,))
        old_size = len(self._data)
        if size < old_size:
            del self._data[size:]
        elif size > old_size:
            self._data.extend(b"\x00" * (size - old_size))
        self.version += 1
        return self._record("truncate", 0, size)

    def snapshot(self) -> bytes:
        return bytes(self._data)
