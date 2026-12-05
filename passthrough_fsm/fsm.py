"""Passthrough coherence state machine.

The machine owns four pieces of state for every inode:

* :class:`~passthrough_fsm.backend.BackendFile` - the underlying file
  (source of truth, monotonic version);
* :class:`~passthrough_fsm.cache.PageCache` - the daemon's page cache with
  per-page version tags;
* :class:`~passthrough_fsm.model.OpenHandle` - shared open handles with
  mode / direct-I/O / cache policy / passthrough flags;
* :class:`~passthrough_fsm.model.PassthroughMapping` - the direct
  kernel<->backend mapping leased to a passthrough handle.

Transition rules encoded here:

* A passthrough write/truncate executes directly on the backend and does
  **not** touch the daemon cache or emit invalidation (the modeled defect).
* A normal FUSE write/truncate is serviced by the daemon and invalidates the
  overlapping cache pages, so shared cached readers stay coherent.
* A ``direct_io`` / ``cache=direct`` read always goes to the backend and is
  immune to the stale cache.
* An explicit invalidate event drops cache pages (range or all).
* A daemon restart drops daemon memory (cache + handles + mappings), bumps
  the generation, marks old mappings dangling and emits recovery actions.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .backend import BackendFile
from .cache import PageCache
from .model import (
    ACTION_COHERENT_WRITE_INVALIDATE,
    ACTION_DROP_ON_RESTART,
    ACTION_ESTABLISH_PASSTHROUGH,
    ACTION_INVALIDATE_ALL,
    ACTION_INVALIDATE_KERNEL_PAGES,
    ACTION_INVALIDATE_RANGE,
    ACTION_MARK_MAPPINGS_DANGLING,
    ACTION_OPEN_TRUNCATE_INVALIDATE,
    ACTION_REJECT_STALE_HANDLE,
    ACTION_REMAP_PASSTHROUGH,
    ACTION_RESYNC_BACKEND_VERSION,
    ACTION_TRUNCATE_INVALIDATE,
    E_ACCES,
    E_BADF,
    E_IO,
    E_STALE,
    ISSUE_DANGLING_PASSTHROUGH,
    ISSUE_HANDLE_GENERATION,
    MAPPING_ACTIVE,
    MAPPING_CLOSED,
    MAPPING_DANGLING,
    PATH_BACKEND_FETCH,
    PATH_DAEMON_CACHE,
    PATH_DIRECT_BACKEND,
    PATH_ERROR,
    PATH_PASSTHROUGH_BACKEND,
    STALE_CONTENT_DRIFT,
    STALE_TRUNCATED_EOF,
    STATUS_EXECUTED,
    CachePolicy,
    OpenHandle,
    PassthroughMapping,
    ReadObservation,
    RecoveryAction,
    TruncateResult,
    WriteResult,
    decode_bytes,
    normalize_cache_policy,
    parse_open_mode,
)
from .report import build_report


class FSMError(RuntimeError):
    """Usage error in a scenario/program driving the state machine."""


class PassthroughFSM:
    def __init__(self, page_size: int = 4096):
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        self.page_size = int(page_size)

        self.backends: Dict[int, BackendFile] = {}
        self.caches: Dict[int, PageCache] = {}
        self.all_handles: Dict[str, OpenHandle] = {}
        self.active_handles: Dict[str, OpenHandle] = {}
        self.mappings: Dict[str, PassthroughMapping] = {}
        self.handle_mapping: Dict[str, str] = {}

        # Daemon generation: bumped on every restart.  Handles/mappings from
        # older generations are invalid even if their ids are reused later
        # (ids must be unique per open call in a scenario).
        self.generation = 0
        self.restart_count = 0

        self._event_seq = 0
        self._read_seq = 0
        self._write_seq = 0
        self._truncate_seq = 0
        self._action_seq = 0
        self._fd_next = 1000

        self.reads: List[ReadObservation] = []
        self.write_results: List[WriteResult] = []
        self.truncate_results: List[TruncateResult] = []
        self.issues = []  # type: List[Any]
        self.actions: List[RecoveryAction] = []
        self.trace: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------

    def _event_id(self) -> int:
        self._event_seq += 1
        return self._event_seq

    def _next_action_seq(self) -> int:
        self._action_seq += 1
        return self._action_seq

    def _trace(self, event: str, **fields: Any) -> Dict[str, Any]:
        record = {"index": len(self.trace) + 1, "event": event}
        record.update(fields)
        self.trace.append(record)
        return record

    def add_action(
        self,
        kind: str,
        target: str,
        reason: str,
        detail: Optional[Dict[str, Any]] = None,
        status: str = STATUS_EXECUTED,
    ) -> RecoveryAction:
        action = RecoveryAction(
            seq=self._next_action_seq(),
            kind=kind,
            target=target,
            reason=reason,
            detail=dict(detail or {}),
            status=status,
        )
        self.actions.append(action)
        return action

    def add_issue(
        self,
        kind: str,
        inode: int,
        target: str,
        detail: Optional[Dict[str, Any]] = None,
        severity: str = "error",
        caused_read_seq: Optional[int] = None,
    ):
        from .model import MappingIssue

        issue = MappingIssue(
            kind=kind,
            inode=int(inode),
            target=target,
            detail=dict(detail or {}),
            severity=severity,
            caused_read_seq=caused_read_seq,
        )
        self.issues.append(issue)
        return issue

    def get_backend(self, inode: int, create: bool = True) -> Optional[BackendFile]:
        inode = int(inode)
        backend = self.backends.get(inode)
        if backend is None and create:
            backend = BackendFile(inode)
            self.backends[inode] = backend
        return backend

    def get_cache(self, inode: int) -> PageCache:
        inode = int(inode)
        cache = self.caches.get(inode)
        if cache is None:
            cache = PageCache(inode, self.page_size)
            self.caches[inode] = cache
        return cache

    def _usable_passthrough_mapping(
        self, handle: OpenHandle
    ) -> Optional[PassthroughMapping]:
        """Return the active mapping for ``handle`` or ``None`` if it is
        missing/closed/dangling/from an old daemon generation."""
        mapping_id = self.handle_mapping.get(handle.handle_id)
        mapping = self.mappings.get(mapping_id) if mapping_id else None
        if mapping is None:
            return None
        if mapping.state != MAPPING_ACTIVE or mapping.generation != self.generation:
            return None
        return mapping

    def _record_dangling(
        self, handle: OpenHandle, read_seq: Optional[int] = None
    ) -> PassthroughMapping:
        mapping_id = self.handle_mapping.get(handle.handle_id, "pt:%s" % handle.handle_id)
        mapping = self.mappings.get(mapping_id)
        self.add_issue(
            ISSUE_DANGLING_PASSTHROUGH,
            handle.inode,
            "mapping:%s" % mapping_id,
            {
                "handle": handle.handle_id,
                "mapping_state": mapping.state if mapping else "missing",
                "mapping_generation": mapping.generation if mapping else None,
                "current_generation": self.generation,
                "backend_fd": mapping.backend_fd if mapping else None,
                "read_seq": read_seq,
            },
            caused_read_seq=read_seq,
        )
        self.add_action(
            ACTION_REJECT_STALE_HANDLE,
            "handle:%s" % handle.handle_id,
            "passthrough mapping is dangling; kernel direct I/O cannot be served",
            {"read_seq": read_seq, "error": E_IO, "mapping": mapping_id},
        )
        self.add_action(
            ACTION_REMAP_PASSTHROUGH,
            "mapping:%s" % mapping_id,
            "reopen the file and re-negotiate the passthrough mapping after recovery",
            {"handle": handle.handle_id, "inode": handle.inode},
        )
        return mapping  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # scenario setup
    # ------------------------------------------------------------------

    def seed(self, inode: int, data: Any) -> BackendFile:
        """Seed (or replace) the underlying file content."""
        if not isinstance(data, bytes):
            data = decode_bytes(data)
        backend = self.get_backend(inode)
        change = backend.seed(data)
        cache = self.caches.get(int(inode))
        dropped = cache.invalidate_all() if cache is not None else []
        if cache is not None:
            self.add_action(
                ACTION_INVALIDATE_ALL,
                "inode:%s" % inode,
                "backend content was seeded/replaced; dropping daemon cache",
                {"dropped_pages": dropped, "version": backend.version},
            )
        self._trace(
            "seed",
            inode=int(inode),
            version=backend.version,
            size=backend.size,
            change=change.to_dict(),
        )
        return backend

    def external_write(self, inode: int, offset: int, data: Any) -> WriteResult:
        """Mutate the backend directly from outside the FUSE daemon.

        This models a passthrough writer / another process writing the
        underlying file without any FUSE request reaching the daemon, so no
        cache invalidation happens.
        """
        self._write_seq += 1
        seq = self._write_seq
        if not isinstance(data, bytes):
            data = decode_bytes(data)
        backend = self.get_backend(inode)
        written = backend.write_at(int(offset), data)
        result = WriteResult(
            seq=seq,
            handle_id="<external>",
            inode=int(inode),
            offset=int(offset),
            written=written,
            source=PATH_PASSTHROUGH_BACKEND,
            backend_version=backend.version,
        )
        self.write_results.append(result)
        self._trace(
            "external_backend_write",
            seq=seq,
            inode=int(inode),
            offset=int(offset),
            length=len(data),
            backend_version=backend.version,
            cache_invalidated=False,
        )
        return result

    # ------------------------------------------------------------------
    # open / close
    # ------------------------------------------------------------------

    def open(
        self,
        handle_id: str,
        inode: int,
        mode: Any = "r",
        direct_io: bool = False,
        cache: Any = None,
        passthrough: bool = False,
    ) -> OpenHandle:
        """Open a FUSE handle for ``inode``.

        Parameters mirror the task inputs: ``mode`` (open mode),
        ``direct_io`` (O_DIRECT/FOPEN_DIRECT_IO), ``cache`` (cache policy),
        ``passthrough`` (kernel direct-to-backend mapping).
        """
        if handle_id in self.all_handles:
            raise FSMError("handle id already used: %r" % (handle_id,))

        mode_enum = parse_open_mode(mode)
        policy = normalize_cache_policy(cache, direct_io=bool(direct_io))
        inode = int(inode)
        backend = self.get_backend(inode)

        if mode_enum.truncates_on_open:
            backend.truncate(0)
            cache_obj = self.get_cache(inode)
            dropped = cache_obj.invalidate_all()
            self.add_action(
                ACTION_OPEN_TRUNCATE_INVALIDATE,
                "inode:%d" % inode,
                "open with O_TRUNC reset the underlying file",
                {"dropped_pages": dropped, "new_version": backend.version},
            )

        handle = OpenHandle(
            handle_id=str(handle_id),
            inode=inode,
            mode=mode_enum,
            direct_io=bool(direct_io),
            cache_policy=policy,
            passthrough=bool(passthrough),
            generation=self.generation,
            opened_seq=self._event_id(),
        )
        self.all_handles[handle.handle_id] = handle
        self.active_handles[handle.handle_id] = handle

        mapping = None
        if handle.passthrough:
            self._fd_next += 1
            mapping_id = "pt:%s" % handle.handle_id
            mapping = PassthroughMapping(
                mapping_id=mapping_id,
                handle_id=handle.handle_id,
                inode=inode,
                backend_fd=self._fd_next,
                opened_version=backend.version,
                generation=self.generation,
                state=MAPPING_ACTIVE,
            )
            self.mappings[mapping_id] = mapping
            self.handle_mapping[handle.handle_id] = mapping_id
            handle.backend_fd = self._fd_next
            self.add_action(
                ACTION_ESTABLISH_PASSTHROUGH,
                "mapping:%s" % mapping_id,
                "daemon installed a direct kernel<->backend passthrough mapping",
                {
                    "handle": handle.handle_id,
                    "inode": inode,
                    "backend_fd": self._fd_next,
                    "opened_version": backend.version,
                    "generation": self.generation,
                },
            )

        self._trace(
            "open",
            handle=handle.to_dict(),
            mapping=mapping.to_dict() if mapping is not None else None,
        )
        return handle

    def close(self, handle_id: str) -> Optional[OpenHandle]:
        handle = self.all_handles.get(str(handle_id))
        if handle is None:
            return None
        if handle.alive:
            handle.alive = False
            handle.death_reason = "closed"
            self.active_handles.pop(handle.handle_id, None)
        mapping_id = self.handle_mapping.get(handle.handle_id)
        mapping = self.mappings.get(mapping_id) if mapping_id else None
        if mapping is not None and mapping.state == MAPPING_ACTIVE:
            mapping.state = MAPPING_CLOSED
        self._trace("close", handle=handle.handle_id, inode=handle.inode)
        return handle

    # ------------------------------------------------------------------
    # read
    # ------------------------------------------------------------------

    def read(self, handle_id: str, offset: int = 0, length: int = 4096) -> ReadObservation:
        """Compute the visible bytes of one read through ``handle_id``."""
        self._read_seq += 1
        seq = self._read_seq
        offset = int(offset)
        length = int(length)
        handle = self.all_handles.get(str(handle_id))
        inode = handle.inode if handle is not None else -1
        backend = self.backends.get(inode) if inode >= 0 else None
        expected = backend.read_at(offset, length) if backend is not None else b""
        backend_version = backend.version if backend is not None else 0

        if handle is None:
            obs = ReadObservation(
                seq=seq,
                handle_id=str(handle_id),
                inode=-1,
                offset=offset,
                length=length,
                visible=b"",
                expected=expected,
                source=PATH_ERROR,
                backend_version=0,
                error=E_BADF,
                note="unknown handle id",
            )
            self.reads.append(obs)
            self._trace("read_error", seq=seq, handle=str(handle_id), error=E_BADF)
            return obs

        if not handle.alive or handle.generation != self.generation:
            reason = handle.death_reason or "generation_%d" % handle.generation
            if reason == "closed" and handle.generation == self.generation:
                obs = ReadObservation(
                    seq=seq,
                    handle_id=handle.handle_id,
                    inode=handle.inode,
                    offset=offset,
                    length=length,
                    visible=b"",
                    expected=expected,
                    source=PATH_ERROR,
                    backend_version=backend_version,
                    error=E_BADF,
                    note="handle was closed",
                )
                self.reads.append(obs)
                self._trace("read_closed_handle", seq=seq, handle=handle.handle_id)
                return obs
            obs = ReadObservation(
                seq=seq,
                handle_id=handle.handle_id,
                inode=handle.inode,
                offset=offset,
                length=length,
                visible=b"",
                expected=expected,
                source=PATH_ERROR,
                backend_version=backend_version,
                error=E_STALE,
                note="handle belongs to a previous daemon generation (%s)" % reason,
            )
            self.reads.append(obs)
            self.add_issue(
                ISSUE_HANDLE_GENERATION,
                handle.inode,
                "handle:%s" % handle.handle_id,
                {
                    "handle_generation": handle.generation,
                    "current_generation": self.generation,
                    "death_reason": reason,
                    "read_seq": seq,
                },
                caused_read_seq=seq,
            )
            self.add_action(
                ACTION_REJECT_STALE_HANDLE,
                "handle:%s" % handle.handle_id,
                "Read on a handle invalidated by restart/close was rejected",
                {"read_seq": seq, "error": E_STALE, "reason": reason},
            )
            self._trace(
                "read_stale_handle",
                seq=seq,
                handle=handle.handle_id,
                reason=reason,
            )
            return obs

        page_versions: List[int] = []

        if handle.passthrough:
            mapping = self._usable_passthrough_mapping(handle)
            if mapping is None:
                self._record_dangling(handle, read_seq=seq)
                obs = ReadObservation(
                    seq=seq,
                    handle_id=handle.handle_id,
                    inode=handle.inode,
                    offset=offset,
                    length=length,
                    visible=b"",
                    expected=expected,
                    source=PATH_ERROR,
                    backend_version=backend_version,
                    error=E_IO,
                    note="passthrough mapping is dangling; direct read failed",
                )
                self.reads.append(obs)
                self._trace("read_dangling_mapping", seq=seq, handle=handle.handle_id)
                return obs
            data = backend.read_at(offset, length)
            source = PATH_PASSTHROUGH_BACKEND

        elif handle.direct_io or handle.cache_policy is CachePolicy.DIRECT:
            # Direct I/O bypasses the daemon page cache and always observes
            # the current backend content.
            data = backend.read_at(offset, length)
            source = PATH_DIRECT_BACKEND

        else:
            cache = self.get_cache(handle.inode)
            cached = cache.read_cached(offset, length)
            if cached is None:
                cache.ensure_covering(backend, offset, length)  # type: ignore[arg-type]
                data = cache.read_cached(offset, length) or b""
                source = PATH_BACKEND_FETCH
            else:
                data = cached
                source = PATH_DAEMON_CACHE
            page_versions = cache.used_page_versions(offset, length)

        stale = data != expected
        stale_kind: Optional[str] = None
        if stale:
            # Length mismatch is the signature of a truncation/EOF-boundary
            # mistake; same-length bytes mismatch is content drift.
            if len(data) != len(expected):
                stale_kind = STALE_TRUNCATED_EOF
            else:
                stale_kind = STALE_CONTENT_DRIFT

        obs = ReadObservation(
            seq=seq,
            handle_id=handle.handle_id,
            inode=handle.inode,
            offset=offset,
            length=length,
            visible=data,
            expected=expected,
            source=source,
            backend_version=backend_version,
            cache_page_versions=page_versions,
            stale=stale,
            stale_kind=stale_kind,
        )
        self.reads.append(obs)
        self._trace(
            "read",
            seq=seq,
            handle=handle.handle_id,
            inode=handle.inode,
            offset=offset,
            length=length,
            source=source,
            stale=stale,
            stale_kind=stale_kind,
            visible_hex=data.hex(),
            expected_hex=expected.hex(),
            cache_page_versions=page_versions,
            backend_version=backend_version,
        )
        return obs

    # ------------------------------------------------------------------
    # write
    # ------------------------------------------------------------------

    def write(self, handle_id: str, offset: int, data: Any) -> WriteResult:
        self._write_seq += 1
        seq = self._write_seq
        if not isinstance(data, bytes):
            data = decode_bytes(data)
        offset = int(offset)
        handle = self.all_handles.get(str(handle_id))

        if handle is None:
            result = WriteResult(
                seq=seq,
                handle_id=str(handle_id),
                inode=-1,
                offset=offset,
                written=0,
                source=PATH_ERROR,
                backend_version=0,
                error=E_BADF,
            )
            self.write_results.append(result)
            self._trace("write_error", seq=seq, handle=str(handle_id), error=E_BADF)
            return result

        backend = self.get_backend(handle.inode)

        if not handle.alive or handle.generation != self.generation:
            if handle.death_reason == "closed" and handle.generation == self.generation:
                result = WriteResult(
                    seq=seq,
                    handle_id=handle.handle_id,
                    inode=handle.inode,
                    offset=offset,
                    written=0,
                    source=PATH_ERROR,
                    backend_version=backend.version,
                    error=E_BADF,
                )
                self.write_results.append(result)
                self._trace("write_closed_handle", seq=seq, handle=handle.handle_id)
                return result
            result = WriteResult(
                seq=seq,
                handle_id=handle.handle_id,
                inode=handle.inode,
                offset=offset,
                written=0,
                source=PATH_ERROR,
                backend_version=backend.version,
                error=E_STALE,
            )
            self.write_results.append(result)
            self.add_issue(
                ISSUE_HANDLE_GENERATION,
                handle.inode,
                "handle:%s" % handle.handle_id,
                {"write_seq": seq, "handle_generation": handle.generation,
                 "current_generation": self.generation},
            )
            self._trace("write_stale_handle", seq=seq, handle=handle.handle_id)
            return result

        if not handle.mode.can_write:
            result = WriteResult(
                seq=seq,
                handle_id=handle.handle_id,
                inode=handle.inode,
                offset=offset,
                written=0,
                source=PATH_ERROR,
                backend_version=backend.version,
                error=E_ACCES,
            )
            self.write_results.append(result)
            self._trace("write_denied", seq=seq, handle=handle.handle_id, mode=handle.mode.value)
            return result

        if handle.mode.appends:
            offset = backend.size

        if handle.passthrough:
            mapping = self._usable_passthrough_mapping(handle)
            if mapping is None:
                self._record_dangling(handle)
                result = WriteResult(
                    seq=seq,
                    handle_id=handle.handle_id,
                    inode=handle.inode,
                    offset=offset,
                    written=0,
                    source=PATH_ERROR,
                    backend_version=backend.version,
                    error=E_IO,
                )
                self.write_results.append(result)
                self._trace("write_dangling_mapping", seq=seq, handle=handle.handle_id)
                return result

            # THE modeled defect: kernel writes the backend directly.  The
            # daemon is never invoked, so its cache stays tagged at the old
            # version and no invalidate event is generated.
            written = backend.write_at(offset, data)
            result = WriteResult(
                seq=seq,
                handle_id=handle.handle_id,
                inode=handle.inode,
                offset=offset,
                written=written,
                source=PATH_PASSTHROUGH_BACKEND,
                backend_version=backend.version,
            )
            self.write_results.append(result)
            self._trace(
                "passthrough_write",
                seq=seq,
                handle=handle.handle_id,
                inode=handle.inode,
                offset=offset,
                length=len(data),
                backend_version=backend.version,
                cache_invalidated=False,
            )
            return result

        # Ordinary FUSE write: the request reaches the daemon, which writes
        # the backend and keeps its cache coherent.
        written = backend.write_at(offset, data)
        cache = self.get_cache(handle.inode)
        dropped = cache.invalidate_range(offset, len(data))
        self.add_action(
            ACTION_COHERENT_WRITE_INVALIDATE,
            "inode:%d" % handle.inode,
            "FUSE write through daemon invalidated overlapping cache pages",
            {
                "write_seq": seq,
                "offset": offset,
                "length": len(data),
                "dropped_pages": dropped,
                "backend_version": backend.version,
            },
        )
        result = WriteResult(
            seq=seq,
            handle_id=handle.handle_id,
            inode=handle.inode,
            offset=offset,
            written=written,
            source="fuse_write",
            backend_version=backend.version,
        )
        self.write_results.append(result)
        self._trace(
            "fuse_write",
            seq=seq,
            handle=handle.handle_id,
            inode=handle.inode,
            offset=offset,
            length=len(data),
            backend_version=backend.version,
            dropped_pages=dropped,
        )
        return result

    # ------------------------------------------------------------------
    # truncate
    # ------------------------------------------------------------------

    def truncate(
        self,
        inode: int,
        size: int,
        source: str = "fuse",
        handle_id: Optional[str] = None,
    ) -> TruncateResult:
        """Truncate ``inode`` to ``size``.

        ``source="fuse"`` models a daemon-handled setattr (coherent: cache is
        dropped).  ``source="passthrough"`` models a direct kernel
        ``ftruncate`` on a passthrough fd (cache is *not* invalidated).
        """
        self._truncate_seq += 1
        seq = self._truncate_seq
        inode = int(inode)
        size = int(size)
        backend = self.get_backend(inode)

        if source not in ("fuse", "passthrough", "backend"):
            raise FSMError("unknown truncate source: %r" % (source,))

        if source == "passthrough" and handle_id is not None:
            handle = self.all_handles.get(str(handle_id))
            if handle is None or not handle.alive or handle.generation != self.generation:
                result = TruncateResult(
                    seq=seq, inode=inode, size=size, source=source,
                    backend_version=backend.version, error=E_STALE,
                )
                self.truncate_results.append(result)
                self._trace("truncate_stale_handle", seq=seq, handle=handle_id)
                return result
            if handle.passthrough and self._usable_passthrough_mapping(handle) is None:
                self._record_dangling(handle)
                result = TruncateResult(
                    seq=seq, inode=inode, size=size, source=source,
                    backend_version=backend.version, error=E_IO,
                )
                self.truncate_results.append(result)
                return result

        backend.truncate(size)

        if source == "fuse":
            cache = self.get_cache(inode)
            dropped = cache.invalidate_all()
            self.add_action(
                ACTION_TRUNCATE_INVALIDATE,
                "inode:%d" % inode,
                "FUSE setattr truncate dropped the whole daemon cache",
                {"size": size, "dropped_pages": dropped, "version": backend.version},
            )
            result = TruncateResult(
                seq=seq,
                inode=inode,
                size=size,
                source=source,
                backend_version=backend.version,
                invalidated_pages=dropped,
            )
            self._trace(
                "fuse_truncate", seq=seq, inode=inode, size=size,
                version=backend.version, dropped=dropped,
            )
        else:
            # Direct backend/passthrough truncate: no daemon notification.
            result = TruncateResult(
                seq=seq,
                inode=inode,
                size=size,
                source=source,
                backend_version=backend.version,
                invalidated_pages=[],
            )
            self._trace(
                "passthrough_truncate",
                seq=seq,
                inode=inode,
                size=size,
                version=backend.version,
                cache_invalidated=False,
            )

        self.truncate_results.append(result)
        return result

    # ------------------------------------------------------------------
    # invalidation events
    # ------------------------------------------------------------------

    def invalidate(
        self,
        inode: int,
        offset: Optional[int] = None,
        length: Optional[int] = None,
        reason: str = "fuse_lowlevel_notify_inval_inode",
    ) -> List[int]:
        """Apply a FUSE invalidate event (inode-wide or a byte range)."""
        inode = int(inode)
        cache = self.caches.get(inode)
        dropped = cache.invalidate_range(offset, length) if cache is not None else []
        kind = ACTION_INVALIDATE_ALL if offset is None or length is None else ACTION_INVALIDATE_RANGE
        self.add_action(
            kind,
            "inode:%d" % inode,
            "invalidate event applied: %s" % reason,
            {
                "offset": offset,
                "length": length,
                "dropped_pages": dropped,
                "reason": reason,
            },
        )
        # The same notification would ask the kernel to drop its page cache;
        # record that side effect as a paired recovery action.
        self.add_action(
            ACTION_INVALIDATE_KERNEL_PAGES,
            "inode:%d" % inode,
            "kernel page-cache invalidation notified for the same range",
            {"offset": offset, "length": length, "dropped_daemon_pages": dropped},
        )
        self._trace(
            "invalidate",
            inode=inode,
            offset=offset,
            length=length,
            dropped=dropped,
            reason=reason,
        )
        return dropped

    def recover_inode(self, inode: int, reason: str = "validator remediation") -> List[int]:
        """Full recovery for one inode: drop cache and resync version tag."""
        dropped = self.invalidate(inode, reason=reason)
        backend = self.get_backend(inode)
        self.add_action(
            ACTION_RESYNC_BACKEND_VERSION,
            "inode:%d" % inode,
            "daemon re-statted the underlying file and resynced version",
            {"version": backend.version, "size": backend.size},
        )
        return dropped

    # ------------------------------------------------------------------
    # daemon restart
    # ------------------------------------------------------------------

    def restart(self) -> Dict[str, Any]:
        """Simulate a FUSE daemon restart with recovery bookkeeping."""
        old_generation = self.generation
        self.restart_count += 1
        self.generation += 1

        dead_handles = sorted(self.all_handles.keys())
        for handle in self.all_handles.values():
            if handle.generation == old_generation and handle.alive:
                handle.alive = False
                handle.death_reason = "daemon_restart"
        self.active_handles.clear()

        dangling_mappings: List[str] = []
        for mapping in self.mappings.values():
            if mapping.generation == old_generation and mapping.state == MAPPING_ACTIVE:
                mapping.state = MAPPING_DANGLING
                dangling_mappings.append(mapping.mapping_id)
                self.add_issue(
                    ISSUE_DANGLING_PASSTHROUGH,
                    mapping.inode,
                    "mapping:%s" % mapping.mapping_id,
                    {
                        "handle": mapping.handle_id,
                        "backend_fd": mapping.backend_fd,
                        "opened_version": mapping.opened_version,
                        "generation": mapping.generation,
                        "current_generation": self.generation,
                    },
                )

        dropped_pages_by_inode: Dict[int, List[int]] = {}
        for inode, cache in list(self.caches.items()):
            dropped = cache.invalidate_all()
            dropped_pages_by_inode[inode] = dropped
            self.add_action(
                ACTION_DROP_ON_RESTART,
                "inode:%d" % inode,
                "daemon restart lost all in-memory cache pages",
                {"dropped_pages": dropped},
            )
            backend = self.backends.get(inode)
            self.add_action(
                ACTION_RESYNC_BACKEND_VERSION,
                "inode:%d" % inode,
                "new daemon re-opened/re-statted the persistent backend file",
                {
                    "version": backend.version if backend else None,
                    "size": backend.size if backend else None,
                },
            )
            self.add_action(
                ACTION_INVALIDATE_KERNEL_PAGES,
                "inode:%d" % inode,
                "restart recovery requests kernel page-cache invalidation",
                {"dropped_daemon_pages": dropped},
            )
        self.caches.clear()

        self.add_action(
            ACTION_MARK_MAPPINGS_DANGLING,
            "daemon",
            "all pre-restart handles/passthrough leases are invalidated",
            {
                "old_generation": old_generation,
                "new_generation": self.generation,
                "dead_handles": dead_handles,
                "dangling_mappings": dangling_mappings,
            },
        )
        self.add_action(
            ACTION_REMAP_PASSTHROUGH,
            "daemon",
            "clients must reopen files; passthrough mappings are re-negotiated on new opens",
            {"restart_count": self.restart_count},
        )

        record = self._trace(
            "daemon_restart",
            restart_count=self.restart_count,
            old_generation=old_generation,
            new_generation=self.generation,
            dead_handles=dead_handles,
            dangling_mappings=dangling_mappings,
            dropped_pages_by_inode={str(k): v for k, v in dropped_pages_by_inode.items()},
        )
        return record

    # ------------------------------------------------------------------
    # analysis
    # ------------------------------------------------------------------

    def analyze(self):
        """Build the :class:`~passthrough_fsm.model.ValidationReport`."""
        return build_report(self)
