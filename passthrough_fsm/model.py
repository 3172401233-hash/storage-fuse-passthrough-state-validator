"""Domain types and constants for the FUSE passthrough state machine.

The package is a *deterministic simulation/validator* of FUSE passthrough
cache coherence.  It never mounts a real FUSE filesystem and never opens
``/dev/fuse``; every "backend file" and "mapping" is an in-process model.

Compatibility: Python 3.8.2 (stdlib only).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# Error tokens (string mirrors of the errno names used by the FUSE layer)
# ---------------------------------------------------------------------------

E_OK = "OK"
E_IO = "EIO"
E_STALE = "ESTALE"
E_BADF = "EBADF"
E_ACCES = "EACCES"
E_NOENT = "ENOENT"
E_INVAL = "EINVAL"


# ---------------------------------------------------------------------------
# I/O path labels (where a read's visible bytes actually came from)
# ---------------------------------------------------------------------------

PATH_DAEMON_CACHE = "daemon_cache"
PATH_BACKEND_FETCH = "backend_fetch"
PATH_DIRECT_BACKEND = "direct_backend"
PATH_PASSTHROUGH_BACKEND = "passthrough_backend"
PATH_ERROR = "error"


# ---------------------------------------------------------------------------
# Stale-read / mapping-issue / recovery categories
# ---------------------------------------------------------------------------

STALE_CONTENT_DRIFT = "content_drift"
STALE_TRUNCATED_EOF = "truncated_beyond_eof"

ISSUE_STALE_CACHE_MAPPING = "stale_cache_mapping"
ISSUE_CACHE_VERSION_LAG = "cache_version_tag_lag"
ISSUE_DANGLING_PASSTHROUGH = "dangling_passthrough_mapping"
ISSUE_HANDLE_GENERATION = "handle_generation_mismatch"
ISSUE_UNEXPECTED_STALE_PATH = "unexpected_stale_path"

ACTION_INVALIDATE_RANGE = "invalidate_cache_range"
ACTION_INVALIDATE_ALL = "invalidate_all_cache"
ACTION_INVALIDATE_KERNEL_PAGES = "invalidate_kernel_pages"
ACTION_DROP_ON_RESTART = "drop_daemon_cache_on_restart"
ACTION_RESYNC_BACKEND_VERSION = "resync_backend_version"
ACTION_MARK_MAPPINGS_DANGLING = "mark_mappings_dangling"
ACTION_REJECT_STALE_HANDLE = "reject_stale_handle"
ACTION_REOPEN_HANDLE = "reopen_handle"
ACTION_REMAP_PASSTHROUGH = "reestablish_passthrough_mapping"
ACTION_ESTABLISH_PASSTHROUGH = "establish_passthrough_mapping"
ACTION_COHERENT_WRITE_INVALIDATE = "coherent_write_cache_invalidate"
ACTION_TRUNCATE_INVALIDATE = "fuse_truncate_cache_invalidate"
ACTION_OPEN_TRUNCATE_INVALIDATE = "open_o_trunc_cache_invalidate"

STATUS_EXECUTED = "executed"
STATUS_RECOMMENDED = "recommended"

MAPPING_ACTIVE = "active"
MAPPING_DANGLING = "dangling"
MAPPING_CLOSED = "closed"


class OpenMode(str, enum.Enum):
    """Python/os style open modes understood by the state machine."""

    READ_ONLY = "r"
    WRITE_ONLY = "w"
    READ_WRITE = "r+"
    WRITE_READ_TRUNC = "w+"
    APPEND_ONLY = "a"
    APPEND_READ_WRITE = "a+"

    @property
    def can_read(self) -> bool:
        return self in (
            OpenMode.READ_ONLY,
            OpenMode.READ_WRITE,
            OpenMode.WRITE_READ_TRUNC,
            OpenMode.APPEND_READ_WRITE,
        )

    @property
    def can_write(self) -> bool:
        return self in (
            OpenMode.WRITE_ONLY,
            OpenMode.READ_WRITE,
            OpenMode.WRITE_READ_TRUNC,
            OpenMode.APPEND_ONLY,
            OpenMode.APPEND_READ_WRITE,
        )

    @property
    def truncates_on_open(self) -> bool:
        return self in (OpenMode.WRITE_ONLY, OpenMode.WRITE_READ_TRUNC)

    @property
    def appends(self) -> bool:
        return self in (OpenMode.APPEND_ONLY, OpenMode.APPEND_READ_WRITE)


class CachePolicy(str, enum.Enum):
    """Cache behaviour of an open handle.

    ``CACHED``   - normal FUSE cached path; the daemon page cache may serve
                    reads and is the coherence point that can go stale.
    ``DIRECT``   - O_DIRECT / FOPEN_DIRECT_IO semantics: I/O goes straight to
                    the backend file, the daemon cache is bypassed.
    ``WRITEBACK``- cached path with write-back style handling; in this
                    deterministic model writes through the FUSE path are made
                    coherent immediately (cache pages invalidated).
    """

    CACHED = "cached"
    DIRECT = "direct"
    WRITEBACK = "writeback"


# os flag bit values (stable across Linux; defined here so the module does not
# depend on the host platform's ``os`` module semantics).
_OS_O_ACCMODE = 0o3
_OS_O_RDONLY = 0o0
_OS_O_WRONLY = 0o1
_OS_O_RDWR = 0o2
_OS_O_TRUNC = 0o1000
_OS_O_APPEND = 0o2000


def parse_open_mode(spec: Any) -> OpenMode:
    """Normalise an open-mode input.

    Accepts ``"r"``/``"w"``/``"r+"``/``"w+"``/``"a"``/``"a+"`` strings or
    integer ``os.O_*`` flag combinations.  Raises ``ValueError`` for unknown
    modes.
    """
    if isinstance(spec, OpenMode):
        return spec
    if isinstance(spec, int) and not isinstance(spec, bool):
        access = spec & _OS_O_ACCMODE
        trunc = bool(spec & _OS_O_TRUNC)
        append = bool(spec & _OS_O_APPEND)
        if append:
            return OpenMode.APPEND_READ_WRITE if access == _OS_O_RDWR else OpenMode.APPEND_ONLY
        if access == _OS_O_RDONLY:
            return OpenMode.READ_ONLY
        if access == _OS_O_WRONLY:
            return OpenMode.WRITE_READ_TRUNC if trunc else OpenMode.WRITE_ONLY
        if access == _OS_O_RDWR:
            return OpenMode.WRITE_READ_TRUNC if trunc else OpenMode.READ_WRITE
        raise ValueError("unsupported open mode flags: %r" % (spec,))
    if isinstance(spec, str):
        token = spec.strip().lower()
        mapping = {
            "r": OpenMode.READ_ONLY,
            "rb": OpenMode.READ_ONLY,
            "w": OpenMode.WRITE_ONLY,
            "wb": OpenMode.WRITE_ONLY,
            "r+": OpenMode.READ_WRITE,
            "rb+": OpenMode.READ_WRITE,
            "r+b": OpenMode.READ_WRITE,
            "w+": OpenMode.WRITE_READ_TRUNC,
            "wb+": OpenMode.WRITE_READ_TRUNC,
            "w+b": OpenMode.WRITE_READ_TRUNC,
            "a": OpenMode.APPEND_ONLY,
            "ab": OpenMode.APPEND_ONLY,
            "a+": OpenMode.APPEND_READ_WRITE,
            "ab+": OpenMode.APPEND_READ_WRITE,
        }
        if token in mapping:
            return mapping[token]
    raise ValueError("unsupported open mode: %r" % (spec,))


def normalize_cache_policy(cache: Any, direct_io: bool = False) -> CachePolicy:
    """Normalise the ``cache`` input and reconcile it with ``direct_io``."""
    if direct_io:
        # O_DIRECT / FOPEN_DIRECT_IO always bypasses the cache in the model.
        return CachePolicy.DIRECT
    if cache is None:
        return CachePolicy.CACHED
    if isinstance(cache, CachePolicy):
        return cache
    if isinstance(cache, bool):
        return CachePolicy.CACHED if cache else CachePolicy.DIRECT
    if isinstance(cache, str):
        token = cache.strip().lower().replace("-", "_")
        if token in ("cached", "cache", "enabled", "yes", "true", "writeback", "write_back"):
            return CachePolicy.WRITEBACK if token in ("writeback", "write_back") else CachePolicy.CACHED
        if token in ("direct", "none", "nocache", "no_cache", "disabled", "false", "no"):
            return CachePolicy.DIRECT
    raise ValueError("unsupported cache policy: %r" % (cache,))


def decode_bytes(value: Any, encoding: str = "utf-8") -> bytes:
    """Decode a scenario data field (``str``/``bytes``/``hex``/``b64``)."""
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode(encoding)
    if isinstance(value, dict):
        if "hex" in value:
            return bytes.fromhex(value["hex"])
        if "b64" in value:
            import base64

            return base64.b64decode(value["b64"])
        if "text" in value:
            return value["text"].encode(encoding)
    raise ValueError("cannot decode data value: %r" % (value,))


def bytes_to_json(value: bytes) -> Dict[str, Any]:
    """JSON-safe representation of a byte string."""
    return {"hex": value.hex(), "text": value.decode("utf-8", "replace")}


@dataclass
class BackendChange:
    """One mutation applied to an underlying (backend) file."""

    seq: int
    inode: int
    version: int
    kind: str  # seed | write | truncate
    offset: int
    length: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "inode": self.inode,
            "version": self.version,
            "kind": self.kind,
            "offset": self.offset,
            "length": self.length,
        }


@dataclass
class CachedPage:
    """A page of the daemon-side cache, tagged with the backend version it
    was fetched at."""

    index: int
    version: int
    data: bytes

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "version": self.version,
            "length": len(self.data),
            "data": bytes_to_json(self.data),
        }


@dataclass
class OpenHandle:
    """A FUSE file handle (``fh``) with its open parameters."""

    handle_id: str
    inode: int
    mode: OpenMode
    direct_io: bool
    cache_policy: CachePolicy
    passthrough: bool
    generation: int
    opened_seq: int
    alive: bool = True
    backend_fd: Optional[int] = None
    death_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "handle_id": self.handle_id,
            "inode": self.inode,
            "mode": self.mode.value,
            "direct_io": self.direct_io,
            "cache": self.cache_policy.value,
            "passthrough": self.passthrough,
            "generation": self.generation,
            "opened_seq": self.opened_seq,
            "alive": self.alive,
            "backend_fd": self.backend_fd,
            "death_reason": self.death_reason,
        }


@dataclass
class PassthroughMapping:
    """The kernel<->backend direct mapping established for a passthrough
    handle (the simulated equivalent of handing a backend fd to the kernel)."""

    mapping_id: str
    handle_id: str
    inode: int
    backend_fd: int
    opened_version: int
    generation: int
    state: str = MAPPING_ACTIVE

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mapping_id": self.mapping_id,
            "handle_id": self.handle_id,
            "inode": self.inode,
            "backend_fd": self.backend_fd,
            "opened_version": self.opened_version,
            "generation": self.generation,
            "state": self.state,
        }


@dataclass
class ReadObservation:
    """The computed result of one read, including oracle comparison."""

    seq: int
    handle_id: str
    inode: int
    offset: int
    length: int
    visible: bytes
    expected: bytes
    source: str
    backend_version: int
    cache_page_versions: List[int] = field(default_factory=list)
    error: Optional[str] = None
    stale: bool = False
    stale_kind: Optional[str] = None
    note: str = ""

    @property
    def visible_text(self) -> str:
        return self.visible.decode("utf-8", "replace")

    @property
    def expected_text(self) -> str:
        return self.expected.decode("utf-8", "replace")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "handle": self.handle_id,
            "inode": self.inode,
            "offset": self.offset,
            "length": self.length,
            "source": self.source,
            "error": self.error,
            "visible": bytes_to_json(self.visible),
            "expected": bytes_to_json(self.expected),
            "stale": self.stale,
            "stale_kind": self.stale_kind,
            "backend_version": self.backend_version,
            "cache_page_versions": list(self.cache_page_versions),
            "note": self.note,
        }


@dataclass
class WriteResult:
    seq: int
    handle_id: str
    inode: int
    offset: int
    written: int
    source: str
    backend_version: int
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "handle": self.handle_id,
            "inode": self.inode,
            "offset": self.offset,
            "written": self.written,
            "source": self.source,
            "backend_version": self.backend_version,
            "error": self.error,
        }


@dataclass
class TruncateResult:
    seq: int
    inode: int
    size: int
    source: str
    backend_version: int
    invalidated_pages: List[int] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "inode": self.inode,
            "size": self.size,
            "source": self.source,
            "backend_version": self.backend_version,
            "invalidated_pages": list(self.invalidated_pages),
            "error": self.error,
        }


@dataclass
class MappingIssue:
    """A detected wrong/stale mapping (cache tag, passthrough lease or
    handle generation)."""

    kind: str
    inode: int
    target: str
    detail: Dict[str, Any] = field(default_factory=dict)
    severity: str = "error"  # error | warning
    caused_read_seq: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "inode": self.inode,
            "target": self.target,
            "detail": self.detail,
            "caused_read_seq": self.caused_read_seq,
        }


@dataclass
class RecoveryAction:
    """A coherence/recovery action executed by the FSM or recommended by
    the validator."""

    seq: int
    kind: str
    target: str
    reason: str
    detail: Dict[str, Any] = field(default_factory=dict)
    status: str = STATUS_EXECUTED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "target": self.target,
            "reason": self.reason,
            "detail": self.detail,
            "status": self.status,
        }


@dataclass
class ValidationReport:
    """Aggregated validator output: every read, the stale reads, the wrong
    mappings and the recovery actions."""

    reads: List[ReadObservation]
    stale_reads: List[ReadObservation]
    wrong_mappings: List[MappingIssue]
    recovery_actions: List[RecoveryAction]
    backend_versions: Dict[int, int]
    restart_count: int
    page_size: int

    @property
    def healthy(self) -> bool:
        return not self.stale_reads and not any(
            issue.severity == "error" for issue in self.wrong_mappings
        )

    def summary(self) -> Dict[str, Any]:
        return {
            "reads": len(self.reads),
            "stale_reads": len(self.stale_reads),
            "wrong_mappings": len(self.wrong_mappings),
            "error_mappings": sum(1 for m in self.wrong_mappings if m.severity == "error"),
            "recovery_actions": len(self.recovery_actions),
            "recommended_actions": sum(
                1 for a in self.recovery_actions if a.status == STATUS_RECOMMENDED
            ),
            "restarts": self.restart_count,
            "backend_versions": dict(self.backend_versions),
            "healthy": self.healthy,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary(),
            "reads": [r.to_dict() for r in self.reads],
            "stale_reads": [r.to_dict() for r in self.stale_reads],
            "wrong_mappings": [m.to_dict() for m in self.wrong_mappings],
            "recovery_actions": [a.to_dict() for a in self.recovery_actions],
        }
