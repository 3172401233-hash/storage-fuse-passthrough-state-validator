"""Per-inode daemon page cache model.

Pages are fixed-size chunks of the backend file.  Each cached page is tagged
with the backend version it was fetched at.  Invalidation events drop the
pages covering a byte range; passthrough writes deliberately do *not* call
invalidation, which is exactly the coherence hole under test.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from .backend import BackendFile
from .model import CachedPage


class PageCache:
    def __init__(self, inode: int, page_size: int = 4096):
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        self.inode = int(inode)
        self.page_size = int(page_size)
        self.pages: Dict[int, CachedPage] = {}

    # -- page indexing -----------------------------------------------------

    def page_index(self, offset: int) -> int:
        return offset // self.page_size

    def covering_indices(self, offset: int, length: int) -> List[int]:
        if length <= 0:
            return [self.page_index(offset)]
        start = self.page_index(offset)
        end = self.page_index(offset + length - 1)
        return list(range(start, end + 1))

    # -- fetch / serve -----------------------------------------------------

    def fetch_page(self, backend: BackendFile, index: int) -> CachedPage:
        start = index * self.page_size
        data = backend.read_at(start, self.page_size)
        page = CachedPage(index=index, version=backend.version, data=data)
        self.pages[index] = page
        return page

    def ensure_covering(self, backend: BackendFile, offset: int, length: int) -> None:
        """Load every missing page covering ``[offset, offset+length)``."""
        for index in self.covering_indices(offset, length):
            if index not in self.pages:
                self.fetch_page(backend, index)

    def read_cached(self, offset: int, length: int) -> Optional[bytes]:
        """Assemble a read from cached pages.

        Returns ``None`` if any covering page is missing (cache miss).  A
        cached last page may be shorter than ``page_size`` because it was
        fetched at an earlier (shorter) EOF; its stored length is what the
        cache believes the file tail to be.
        """
        if length <= 0:
            return b""
        out = bytearray()
        pos = offset
        remaining = length
        while remaining > 0:
            index = self.page_index(pos)
            local = pos - index * self.page_size
            page = self.pages.get(index)
            if page is None:
                return None
            available = len(page.data) - local
            if available <= 0:
                # Page exists but the request starts past its stored tail:
                # the cached snapshot reaches EOF here.
                break
            take = min(remaining, available)
            out.extend(page.data[local:local + take])
            pos += take
            remaining -= take
            if take < available:
                break
        return bytes(out)

    def used_page_versions(self, offset: int, length: int) -> List[int]:
        versions = []
        for index in self.covering_indices(offset, length):
            page = self.pages.get(index)
            if page is not None:
                versions.append(page.version)
        return versions

    # -- invalidation ------------------------------------------------------

    def invalidate_range(self, offset: Optional[int], length: Optional[int]) -> List[int]:
        """Drop pages overlapping ``[offset, offset+length)``.

        With ``offset is None`` (or ``length is None`` meaning whole file) all
        pages are dropped.  Returns the dropped page indices.
        """
        if offset is None or length is None:
            dropped = sorted(self.pages.keys())
            self.pages.clear()
            return dropped
        indices = set(self.covering_indices(offset, length))
        dropped = sorted(index for index in self.pages if index in indices)
        for index in dropped:
            del self.pages[index]
        return dropped

    def invalidate_all(self) -> List[int]:
        return self.invalidate_range(None, None)

    def lagging_pages(self, backend_version: int) -> List[CachedPage]:
        """Cached pages whose tag predates the current backend version."""
        return [page for page in self.pages.values() if page.version < backend_version]

    def __len__(self) -> int:
        return len(self.pages)
