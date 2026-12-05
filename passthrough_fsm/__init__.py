"""FUSE passthrough state-machine validator (pure simulation, no FUSE mount).

Public API
----------

* :class:`PassthroughFSM` - the state machine driving opens, reads, writes,
  truncates, invalidations and daemon restarts.
* :func:`run_scenario` / :func:`run_scenario_file` - run a declarative event
  stream and get a :class:`ValidationReport`.
* :func:`build_report` / :func:`format_report` / :func:`report_to_json` -
  analysis and rendering.
* Domain types and constants in :mod:`passthrough_fsm.model`.

This package models the coherence bug where FUSE passthrough lets the kernel
write the backing file directly while the daemon cache stays stale; it does
**not** mount a real FUSE filesystem.
"""

from __future__ import annotations

from .fsm import FSMError, PassthroughFSM
from .model import (
    CachePolicy,
    OpenMode,
    ReadObservation,
    RecoveryAction,
    MappingIssue,
    ValidationReport,
    normalize_cache_policy,
    parse_open_mode,
)
from .report import build_report, format_report, report_to_json
from .scenario import ScenarioError, ScenarioResult, apply_event, run_scenario, run_scenario_file

__all__ = [
    "PassthroughFSM",
    "FSMError",
    "run_scenario",
    "run_scenario_file",
    "apply_event",
    "ScenarioResult",
    "ScenarioError",
    "build_report",
    "format_report",
    "report_to_json",
    "ValidationReport",
    "ReadObservation",
    "RecoveryAction",
    "MappingIssue",
    "OpenMode",
    "CachePolicy",
    "parse_open_mode",
    "normalize_cache_policy",
    "__version__",
]

__version__ = "1.0.0"
