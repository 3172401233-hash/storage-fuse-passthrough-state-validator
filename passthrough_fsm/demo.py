"""Built-in scenarios used by ``python -m passthrough_fsm --demo ...`` and
by the README walkthrough.  They are pure in-process simulations."""

from __future__ import annotations

import copy
from typing import Any, Dict, List


def _fixed(tag: str, fill: str, total: int = 20) -> str:
    """Build a fixed-width marker string so same-length rewrites exercise
    pure content drift rather than EOF/length changes."""
    if len(tag) >= total:
        return tag[:total]
    return tag + fill * (total - len(tag))


def mixed_io_events() -> List[Dict[str, Any]]:
    old = _fixed("OLD:", "A")
    new = _fixed("NEW:", "B")
    return [
        {"type": "seed", "inode": 1, "data": old},
        {"type": "open", "id": "cached_reader", "inode": 1, "mode": "r", "cache": "cached"},
        {"type": "open", "id": "direct_reader", "inode": 1, "mode": "r", "direct_io": True},
        {"type": "open", "id": "pt_writer", "inode": 1, "mode": "r+", "passthrough": True},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 64},
        {"type": "read", "handle": "direct_reader", "offset": 0, "length": 64},
        {"type": "write", "handle": "pt_writer", "offset": 0, "data": new},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 64},
        {"type": "read", "handle": "direct_reader", "offset": 0, "length": 64},
        {"type": "invalidate", "inode": 1, "reason": "daemon noticed backend version drift"},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 64},
    ]


def truncate_events() -> List[Dict[str, Any]]:
    return [
        {"type": "seed", "inode": 2, "data": "0123456789ABCDEF"},
        {"type": "open", "id": "cached_reader", "inode": 2, "mode": "r", "cache": "cached"},
        {"type": "open", "id": "pt_truncator", "inode": 2, "mode": "r+", "passthrough": True},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 16},
        {"type": "truncate", "inode": 2, "size": 6, "source": "passthrough",
         "handle": "pt_truncator"},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 16},
        {"type": "read", "handle": "cached_reader", "offset": 4, "length": 8},
        {"type": "invalidate", "inode": 2, "reason": "truncate invalidation"},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 16},
        {"type": "read", "handle": "cached_reader", "offset": 4, "length": 8},
        # Coherent truncation through the normal FUSE path is safe.
        {"type": "truncate", "inode": 2, "size": 3, "source": "fuse"},
        {"type": "read", "handle": "cached_reader", "offset": 0, "length": 16},
    ]


def restart_events() -> List[Dict[str, Any]]:
    v1 = _fixed("RESTART-V1:", "a")
    v2 = _fixed("RESTART-V2:", "b")
    v3 = _fixed("RESTART-V3:", "c")
    return [
        {"type": "seed", "inode": 3, "data": v1},
        {"type": "open", "id": "cached_old", "inode": 3, "mode": "r", "cache": "cached"},
        {"type": "open", "id": "pt_old", "inode": 3, "mode": "r+", "passthrough": True},
        {"type": "read", "handle": "cached_old", "offset": 0, "length": 64},
        {"type": "write", "handle": "pt_old", "offset": 0, "data": v2},
        {"type": "read", "handle": "cached_old", "offset": 0, "length": 64},
        {"type": "restart"},
        {"type": "read", "handle": "cached_old", "offset": 0, "length": 64},
        {"type": "read", "handle": "pt_old", "offset": 0, "length": 64},
        {"type": "open", "id": "cached_new", "inode": 3, "mode": "r", "cache": "cached"},
        {"type": "open", "id": "pt_new", "inode": 3, "mode": "r+", "passthrough": True},
        {"type": "read", "handle": "cached_new", "offset": 0, "length": 64},
        {"type": "write", "handle": "pt_new", "offset": 0, "data": v3},
        {"type": "read", "handle": "cached_new", "offset": 0, "length": 64},
        {"type": "invalidate", "inode": 3, "reason": "post-restart resync invalidation"},
        {"type": "read", "handle": "cached_new", "offset": 0, "length": 64},
    ]


DEMOS: Dict[str, Any] = {
    "mixed": mixed_io_events,
    "truncate": truncate_events,
    "restart": restart_events,
}


def build_demo(name: str) -> List[Dict[str, Any]]:
    if name not in DEMOS:
        raise KeyError("unknown demo %r; choose from %s" % (name, sorted(DEMOS)))
    return copy.deepcopy(DEMOS[name]())
