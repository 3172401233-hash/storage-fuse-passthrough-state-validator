"""Turn a :class:`~passthrough_fsm.fsm.PassthroughFSM` run into a
:class:`~passthrough_fsm.model.ValidationReport`.

The analyzer is the "validator" with oracle access to the modeled backend:
it compares every read's visible bytes against the backend truth, turns
stale reads into wrong-mapping findings and emits recommended recovery
actions on top of the actions the state machine already executed.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

from .model import (
    ACTION_INVALIDATE_RANGE,
    ACTION_REMAP_PASSTHROUGH,
    ACTION_REOPEN_HANDLE,
    ISSUE_CACHE_VERSION_LAG,
    ISSUE_DANGLING_PASSTHROUGH,
    ISSUE_HANDLE_GENERATION,
    ISSUE_STALE_CACHE_MAPPING,
    ISSUE_UNEXPECTED_STALE_PATH,
    PATH_DAEMON_CACHE,
    STATUS_RECOMMENDED,
    MappingIssue,
    RecoveryAction,
    ValidationReport,
)


def build_report(fsm: Any) -> ValidationReport:
    stale_reads = [read for read in fsm.reads if read.stale]

    issues: List[MappingIssue] = list(fsm.issues)
    recommended: List[RecoveryAction] = []

    def recommend(kind: str, target: str, reason: str, detail: Dict[str, Any]) -> RecoveryAction:
        action = RecoveryAction(
            seq=fsm._next_action_seq(),
            kind=kind,
            target=target,
            reason=reason,
            detail=detail,
            status=STATUS_RECOMMENDED,
        )
        recommended.append(action)
        return action

    # 1) Stale reads through the daemon cache => the cache->backend page
    #    mapping is wrong (the passthrough-write invalidation hole).
    for read in stale_reads:
        if read.source == PATH_DAEMON_CACHE:
            issues.append(
                MappingIssue(
                    kind=ISSUE_STALE_CACHE_MAPPING,
                    inode=read.inode,
                    target="read:%d" % read.seq,
                    detail={
                        "handle": read.handle_id,
                        "offset": read.offset,
                        "length": read.length,
                        "stale_kind": read.stale_kind,
                        "cache_page_versions": list(read.cache_page_versions),
                        "backend_version": read.backend_version,
                        "visible_hex": read.visible.hex(),
                        "expected_hex": read.expected.hex(),
                    },
                    severity="error",
                    caused_read_seq=read.seq,
                )
            )
            recommend(
                ACTION_INVALIDATE_RANGE,
                "inode:%d" % read.inode,
                "Stale read #%d (%s): drop cached pages and refetch from backend"
                % (read.seq, read.stale_kind),
                {
                    "read_seq": read.seq,
                    "offset": read.offset,
                    "length": read.length,
                    "stale_kind": read.stale_kind,
                },
            )
        else:
            # Direct/passthrough paths must always observe backend truth; a
            # mismatch there indicates a deeper mapping/model fault.
            issues.append(
                MappingIssue(
                    kind=ISSUE_UNEXPECTED_STALE_PATH,
                    inode=read.inode,
                    target="read:%d" % read.seq,
                    detail={
                        "handle": read.handle_id,
                        "source": read.source,
                        "stale_kind": read.stale_kind,
                        "visible_hex": read.visible.hex(),
                        "expected_hex": read.expected.hex(),
                    },
                    severity="error",
                    caused_read_seq=read.seq,
                )
            )
            recommend(
                "inspect_direct_path",
                "inode:%d" % read.inode,
                "Stale bytes observed on a non-cache path (#%d)" % read.seq,
                {"read_seq": read.seq, "source": read.source},
            )

    # 2) Latent stale cache tags: pages still cached whose version predates
    #    the current backend version (they may not have been read yet).
    for inode, cache in fsm.caches.items():
        backend = fsm.backends.get(inode)
        if backend is None:
            continue
        for page in cache.lagging_pages(backend.version):
            issues.append(
                MappingIssue(
                    kind=ISSUE_CACHE_VERSION_LAG,
                    inode=inode,
                    target="cache-page:%d" % page.index,
                    detail={
                        "page_index": page.index,
                        "cached_version": page.version,
                        "backend_version": backend.version,
                        "offset": page.index * fsm.page_size,
                    },
                    severity="warning",
                )
            )

    # 3) Remediation recommendations for structural mapping/handle faults.
    for issue in issues:
        if issue.kind == ISSUE_DANGLING_PASSTHROUGH and issue.severity == "error":
            recommend(
                ACTION_REMAP_PASSTHROUGH,
                issue.target,
                "Dangling passthrough mapping after daemon restart: reopen and re-map",
                dict(issue.detail),
            )
        elif issue.kind == ISSUE_HANDLE_GENERATION and issue.severity == "error":
            recommend(
                ACTION_REOPEN_HANDLE,
                issue.target,
                "Handle from an old daemon generation: reopen the file",
                dict(issue.detail),
            )
        elif issue.kind == ISSUE_CACHE_VERSION_LAG and issue.severity == "warning":
            recommend(
                ACTION_INVALIDATE_RANGE,
                "inode:%d" % issue.inode,
                "Cache page tag lags backend version; invalidate before next read",
                dict(issue.detail),
            )

    actions = list(fsm.actions) + recommended
    backend_versions = {inode: backend.version for inode, backend in sorted(fsm.backends.items())}

    return ValidationReport(
        reads=list(fsm.reads),
        stale_reads=stale_reads,
        wrong_mappings=issues,
        recovery_actions=actions,
        backend_versions=backend_versions,
        restart_count=fsm.restart_count,
        page_size=fsm.page_size,
    )


def report_to_json(report: ValidationReport, indent: int = 2) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False)


def format_report(report: ValidationReport) -> str:
    """Human-readable text rendering of the validator report."""
    lines: List[str] = []
    summary = report.summary()
    lines.append("=" * 72)
    lines.append("FUSE passthrough coherence state-machine report")
    lines.append("=" * 72)
    lines.append(
        "reads=%(reads)d stale_reads=%(stale_reads)d wrong_mappings=%(wrong_mappings)d "
        "(errors=%(error_mappings)d) actions=%(recovery_actions)d "
        "recommended=%(recommended_actions)d restarts=%(restarts)d healthy=%(healthy)s"
        % summary
    )
    lines.append("backend_versions=%s" % json.dumps(summary["backend_versions"], sort_keys=True))

    lines.append("")
    lines.append("- Reads (visible content) -")
    for read in report.reads:
        if read.error:
            flag = "ERR  "
        elif read.stale:
            flag = "STALE"
        else:
            flag = "ok   "
        error = " error=%s" % read.error if read.error else ""
        kind = " [%s]" % read.stale_kind if read.stale_kind else ""
        lines.append(
            "  #%02d %s handle=%-8s inode=%d off=%-4d len=%-4d via=%-22s"
            " visible=%r expected=%r%s%s"
            % (
                read.seq,
                flag,
                read.handle_id,
                read.inode,
                read.offset,
                read.length,
                read.source,
                read.visible_text,
                read.expected_text,
                kind,
                error,
            )
        )

    lines.append("")
    lines.append("- Stale reads -")
    if not report.stale_reads:
        lines.append("  (none)")
    for read in report.stale_reads:
        lines.append(
            "  #%d handle=%s inode=%d [%s] got=%r want=%r"
            % (read.seq, read.handle_id, read.inode, read.stale_kind,
               read.visible_text, read.expected_text)
        )

    lines.append("")
    lines.append("- Wrong mappings -")
    if not report.wrong_mappings:
        lines.append("  (none)")
    for issue in report.wrong_mappings:
        lines.append(
            "  [%s/%s] %s -> %s %s"
            % (issue.severity, issue.kind, issue.inode, issue.target,
               json.dumps(issue.detail, ensure_ascii=False, sort_keys=True))
        )

    lines.append("")
    lines.append("- Recovery actions -")
    if not report.recovery_actions:
        lines.append("  (none)")
    for action in report.recovery_actions:
        lines.append(
            "  #%02d [%s] %-38s %s :: %s"
            % (action.seq, action.status, action.kind, action.target, action.reason)
        )

    lines.append("=" * 72)
    lines.append("verdict: %s" % ("HEALTHY" if report.healthy else "ANOMALIES DETECTED"))
    lines.append("=" * 72)
    return "\n".join(lines)
