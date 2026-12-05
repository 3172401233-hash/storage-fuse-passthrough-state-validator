"""Command line entry point: ``python -m passthrough_fsm [scenario.json]``.

Without arguments it runs the built-in ``mixed`` demo and prints the text
report.  Use ``--demo {mixed,truncate,restart}`` for the themed scenarios,
``--json`` for machine-readable output and ``--check`` to exit non-zero when
the report contains stale reads or error-level mapping faults.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from .demo import DEMOS, build_demo
from .report import format_report, report_to_json
from .scenario import load_scenario, run_scenario


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m passthrough_fsm",
        description="Validate FUSE passthrough cache coherence (simulation only).",
    )
    parser.add_argument(
        "scenario",
        nargs="?",
        help="path to a JSON scenario file (list of events or {page_size, events})",
    )
    parser.add_argument(
        "--demo",
        choices=sorted(DEMOS.keys()),
        help="run one of the built-in demos instead of a scenario file",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--page-size",
        type=int,
        default=None,
        help="override the cache page size (default: 4096, demos use 8)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit with code 1 if the report is not healthy",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.demo:
        events = build_demo(args.demo)
        page_size = args.page_size or 8
        result = run_scenario(events, page_size=page_size)
    elif args.scenario:
        doc = load_scenario(args.scenario)
        page_size = args.page_size or int(doc.get("page_size", 4096))
        result = run_scenario(doc["events"], page_size=page_size)
    else:
        events = build_demo("mixed")
        page_size = args.page_size or 8
        result = run_scenario(events, page_size=page_size)

    if args.json:
        print(report_to_json(result.report))
    else:
        print(format_report(result.report))

    if args.check and not result.report.healthy:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
