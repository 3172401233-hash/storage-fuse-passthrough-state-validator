"""Tests for the FUSE passthrough coherence state machine.

Run with::

    python -m unittest -v

These tests exercise the in-process simulation only; no real FUSE mount is
created and no /dev/fuse access is attempted.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from passthrough_fsm import (
    PassthroughFSM,
    build_report,
    format_report,
    report_to_json,
    run_scenario,
    run_scenario_file,
)
from passthrough_fsm.demo import build_demo
from passthrough_fsm.model import (
    ACTION_COHERENT_WRITE_INVALIDATE,
    ACTION_DROP_ON_RESTART,
    ACTION_INVALIDATE_ALL,
    ACTION_INVALIDATE_RANGE,
    ACTION_MARK_MAPPINGS_DANGLING,
    ACTION_REMAP_PASSTHROUGH,
    ACTION_REOPEN_HANDLE,
    ACTION_RESYNC_BACKEND_VERSION,
    E_ACCES,
    E_BADF,
    E_STALE,
    ISSUE_CACHE_VERSION_LAG,
    ISSUE_DANGLING_PASSTHROUGH,
    ISSUE_HANDLE_GENERATION,
    ISSUE_STALE_CACHE_MAPPING,
    MAPPING_DANGLING,
    PATH_BACKEND_FETCH,
    PATH_DAEMON_CACHE,
    PATH_DIRECT_BACKEND,
    PATH_ERROR,
    PATH_PASSTHROUGH_BACKEND,
    STATUS_RECOMMENDED,
    STALE_CONTENT_DRIFT,
    STALE_TRUNCATED_EOF,
    normalize_cache_policy,
    parse_open_mode,
)
from passthrough_fsm.scenario import ScenarioError


ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = ROOT / "passthrough_fsm"

OLD = b"OLD-VERSION-CONTENT"  # 19 bytes
NEW = b"NEW-VERSION-CONTENT"  # same length -> pure content drift


def make_fsm(page_size: int = 8) -> PassthroughFSM:
    return PassthroughFSM(page_size=page_size)


class TestInputParsing(unittest.TestCase):
    def test_open_modes(self):
        self.assertEqual(parse_open_mode("r").can_read, True)
        self.assertEqual(parse_open_mode("r").can_write, False)
        self.assertTrue(parse_open_mode("w").can_write)
        self.assertTrue(parse_open_mode("w").truncates_on_open)
        self.assertFalse(parse_open_mode("r+").truncates_on_open)
        self.assertTrue(parse_open_mode("a").appends)
        self.assertTrue(parse_open_mode("a+").can_read)
        self.assertEqual(parse_open_mode("rb+").value, "r+")

    def test_open_mode_from_os_flags(self):
        mode = parse_open_mode(os.O_RDWR | os.O_TRUNC)
        self.assertTrue(mode.truncates_on_open)
        self.assertTrue(mode.can_read and mode.can_write)
        append_mode = parse_open_mode(os.O_WRONLY | os.O_APPEND)
        self.assertTrue(append_mode.appends)
        self.assertEqual(parse_open_mode(os.O_RDONLY).can_write, False)

    def test_cache_policy_normalization(self):
        self.assertEqual(normalize_cache_policy(None).value, "cached")
        self.assertEqual(normalize_cache_policy(True).value, "cached")
        self.assertEqual(normalize_cache_policy(False).value, "direct")
        self.assertEqual(normalize_cache_policy("WRITEBACK").value, "writeback")
        self.assertEqual(normalize_cache_policy("no-cache").value, "direct")
        # direct_io forces the direct policy even if cache says cached.
        self.assertEqual(normalize_cache_policy("cached", direct_io=True).value, "direct")

    def test_bad_inputs_raise(self):
        with self.assertRaises(ValueError):
            parse_open_mode("xyz")
        with self.assertRaises(ValueError):
            normalize_cache_policy("banana")


class TestBackendAndPageCache(unittest.TestCase):
    def test_backend_versions_and_eof(self):
        backend = make_fsm().get_backend(1)
        self.assertEqual(backend.version, 0)
        backend.seed(b"abcdef")
        self.assertEqual(backend.version, 1)
        self.assertEqual(backend.read_at(0, 3), b"abc")
        self.assertEqual(backend.read_at(10, 4), b"")
        self.assertEqual(backend.read_at(4, 10), b"ef")
        backend.write_at(2, b"XY")
        self.assertEqual(backend.version, 2)
        self.assertEqual(backend.read_at(0, 6), b"abXYef")
        backend.truncate(3)
        self.assertEqual(backend.version, 3)
        self.assertEqual(backend.snapshot(), b"abX")

    def test_page_cache_invalidation_granularity(self):
        fsm = make_fsm(page_size=4)
        fsm.seed(1, b"0123456789ABCDEF")
        cache = fsm.get_cache(1)
        cache.ensure_covering(fsm.backends[1], 0, 16)
        self.assertEqual(sorted(cache.pages), [0, 1, 2, 3])
        self.assertEqual(cache.read_cached(0, 4), b"0123")
        self.assertEqual(cache.read_cached(4, 4), b"4567")
        dropped = cache.invalidate_range(4, 4)  # only page 1
        self.assertEqual(dropped, [1])
        self.assertEqual(sorted(cache.pages), [0, 2, 3])
        self.assertIsNone(cache.read_cached(4, 4))  # miss after invalidation
        dropped_all = cache.invalidate_all()
        self.assertEqual(dropped_all, [0, 2, 3])
        self.assertEqual(len(cache), 0)


class TestMixedIoStaleRead(unittest.TestCase):
    """The headline scenario: passthrough write bypasses daemon cache while
    a shared cached reader keeps seeing old bytes; direct-I/O reader is fresh.
    """

    def setUp(self):
        self.fsm = make_fsm(page_size=8)
        self.fsm.seed(1, OLD)
        self.cached = self.fsm.open("cached_reader", 1, mode="r", cache="cached")
        self.direct = self.fsm.open("direct_reader", 1, mode="r", direct_io=True)
        self.pt_writer = self.fsm.open(
            "pt_writer", 1, mode="r+", passthrough=True
        )
        # A second cached handle shares the same inode cache (shared open).
        self.second_cached = self.fsm.open("cached_reader_2", 1, mode="r")

    def test_initial_reads_are_fresh(self):
        first = self.fsm.read("cached_reader", 0, len(OLD))
        self.assertFalse(first.stale)
        self.assertEqual(first.visible, OLD)
        self.assertEqual(first.source, PATH_BACKEND_FETCH)

        direct_read = self.fsm.read("direct_reader", 0, len(OLD))
        self.assertFalse(direct_read.stale)
        self.assertEqual(direct_read.visible, OLD)
        self.assertEqual(direct_read.source, PATH_DIRECT_BACKEND)

        # Second cached handle hits the shared cache.
        second = self.fsm.read("cached_reader_2", 0, len(OLD))
        self.assertEqual(second.source, PATH_DAEMON_CACHE)
        self.assertEqual(second.visible, OLD)

    def test_passthrough_write_causes_stale_cached_reads(self):
        self.fsm.read("cached_reader", 0, len(OLD))
        write_result = self.fsm.write("pt_writer", 0, NEW)
        self.assertEqual(write_result.error, None)
        self.assertEqual(write_result.source, PATH_PASSTHROUGH_BACKEND)
        self.assertEqual(write_result.backend_version, 2)

        # The daemon cache still carries pages tagged at version 1.
        lagging = self.fsm.caches[1].lagging_pages(self.fsm.backends[1].version)
        self.assertTrue(lagging)
        self.assertTrue(all(page.version == 1 for page in lagging))

        stale_one = self.fsm.read("cached_reader", 0, len(NEW))
        self.assertTrue(stale_one.stale)
        self.assertEqual(stale_one.stale_kind, STALE_CONTENT_DRIFT)
        self.assertEqual(stale_one.visible, OLD)
        self.assertEqual(stale_one.expected, NEW)
        self.assertEqual(stale_one.source, PATH_DAEMON_CACHE)

        stale_two = self.fsm.read("cached_reader_2", 0, len(NEW))
        self.assertTrue(stale_two.stale)
        self.assertEqual(stale_two.visible, OLD)

        # Direct I/O reader bypasses the stale cache and sees the write.
        fresh_direct = self.fsm.read("direct_reader", 0, len(NEW))
        self.assertFalse(fresh_direct.stale)
        self.assertEqual(fresh_direct.visible, NEW)
        self.assertEqual(fresh_direct.source, PATH_DIRECT_BACKEND)

        # The passthrough handle itself reads truth directly.
        pt_read = self.fsm.read("pt_writer", 0, len(NEW))
        self.assertFalse(pt_read.stale)
        self.assertEqual(pt_read.visible, NEW)
        self.assertEqual(pt_read.source, PATH_PASSTHROUGH_BACKEND)

        report = build_report(self.fsm)
        self.assertEqual(len(report.stale_reads), 2)
        issue_kinds = [issue.kind for issue in report.wrong_mappings]
        self.assertIn(ISSUE_STALE_CACHE_MAPPING, issue_kinds)
        self.assertIn(ISSUE_CACHE_VERSION_LAG, issue_kinds)

        recommended = [
            action
            for action in report.recovery_actions
            if action.status == STATUS_RECOMMENDED
            and action.kind == ACTION_INVALIDATE_RANGE
        ]
        self.assertTrue(recommended, "validator must recommend cache invalidation")

        # Report is JSON serialisable.
        encoded = report_to_json(report)
        parsed = json.loads(encoded)
        self.assertEqual(parsed["summary"]["stale_reads"], 2)

    def test_invalidate_event_recovers_cached_reader(self):
        self.fsm.read("cached_reader", 0, len(OLD))
        self.fsm.write("pt_writer", 0, NEW)
        stale = self.fsm.read("cached_reader", 0, len(NEW))
        self.assertTrue(stale.stale)

        dropped = self.fsm.invalidate(1, reason="test invalidate")
        self.assertTrue(dropped)

        recovered = self.fsm.read("cached_reader", 0, len(NEW))
        self.assertFalse(recovered.stale)
        self.assertEqual(recovered.visible, NEW)
        self.assertEqual(recovered.source, PATH_BACKEND_FETCH)

        actions = self.fsm.actions
        self.assertTrue(
            any(a.kind == ACTION_INVALIDATE_ALL and a.status == "executed" for a in actions)
        )
        self.assertTrue(
            any(a.kind == "invalidate_kernel_pages" for a in actions)
        )

        # Historical stale read remains in the trace; the latest read is good.
        report = build_report(self.fsm)
        self.assertEqual(len(report.stale_reads), 1)
        self.assertEqual(report.reads[-1].stale, False)

    def test_partial_range_invalidation_only_refetches_touched_pages(self):
        fsm = make_fsm(page_size=4)
        fsm.seed(1, b"0123456789ABCDEF")
        reader = fsm.open("r", 1, mode="r")
        writer = fsm.open("w", 1, mode="r+", passthrough=True)
        self.assertEqual(fsm.read("r", 0, 16).visible, b"0123456789ABCDEF")
        fsm.write("w", 4, b"XXXX")  # touches only page index 1
        fsm.invalidate(1, offset=4, length=4)

        self.assertEqual(fsm.read("r", 0, 4).visible, b"0123")       # page 0 cached, unchanged
        touched = fsm.read("r", 4, 4)
        self.assertEqual(touched.visible, b"XXXX")                    # page 1 refetched
        self.assertEqual(touched.source, PATH_BACKEND_FETCH)
        self.assertEqual(fsm.read("r", 8, 4).visible, b"89AB")       # page 2 cached, unchanged
        report = build_report(fsm)
        self.assertEqual(report.stale_reads, [])
        self.assertTrue(report.healthy)


class TestSharedOpensAndFusePath(unittest.TestCase):
    def test_normal_fuse_write_is_coherent_across_shared_readers(self):
        fsm = make_fsm(page_size=8)
        fsm.seed(1, OLD)
        fsm.open("r1", 1, mode="r")
        fsm.open("r2", 1, mode="r")
        fuse_writer = fsm.open("fw", 1, mode="r+")
        self.assertEqual(fsm.read("r1", 0, len(OLD)).source, PATH_BACKEND_FETCH)
        self.assertEqual(fsm.read("r2", 0, len(OLD)).source, PATH_DAEMON_CACHE)

        result = fsm.write("fw", 0, NEW)
        self.assertEqual(result.source, "fuse_write")
        self.assertIsNone(result.error)

        action_kinds = [a.kind for a in fsm.actions]
        self.assertIn(ACTION_COHERENT_WRITE_INVALIDATE, action_kinds)

        self.assertEqual(fsm.read("r1", 0, len(NEW)).visible, NEW)
        self.assertEqual(fsm.read("r2", 0, len(NEW)).visible, NEW)
        report = build_report(fsm)
        self.assertEqual(report.stale_reads, [])
        self.assertTrue(report.healthy)

    def test_read_only_handle_cannot_write(self):
        fsm = make_fsm()
        fsm.seed(1, OLD)
        fsm.open("ro", 1, mode="r")
        result = fsm.write("ro", 0, b"x")
        self.assertEqual(result.error, E_ACCES)
        self.assertEqual(result.written, 0)

    def test_unknown_handle_is_bad_file_descriptor(self):
        fsm = make_fsm()
        obs = fsm.read("ghost", 0, 4)
        self.assertEqual(obs.error, E_BADF)
        self.assertEqual(obs.source, PATH_ERROR)
        self.assertEqual(obs.visible, b"")

    def test_closed_handle_returns_ebadf_without_generation_issue(self):
        fsm = make_fsm()
        fsm.seed(1, OLD)
        fsm.open("r", 1, mode="r")
        fsm.close("r")
        obs = fsm.read("r", 0, 4)
        self.assertEqual(obs.error, E_BADF)
        self.assertEqual(obs.source, PATH_ERROR)
        self.assertFalse(
            any(issue.kind == ISSUE_HANDLE_GENERATION for issue in fsm.issues)
        )
        write_result = fsm.write("r", 0, b"x")
        self.assertEqual(write_result.error, E_BADF)

    def test_close_event_through_scenario_runner(self):
        result = run_scenario([
            {"type": "seed", "inode": 1, "data": "abc"},
            {"type": "open", "id": "r", "inode": 1, "mode": "r"},
            {"type": "close", "handle": "r"},
            {"type": "read", "handle": "r", "offset": 0, "length": 3},
        ])
        self.assertEqual(result.report.reads[-1].error, E_BADF)

    def test_open_truncates_on_o_trunc(self):
        fsm = make_fsm()
        fsm.seed(1, b"abcdefghij")
        fsm.open("truncating", 1, mode="w")
        self.assertEqual(fsm.backends[1].size, 0)
        self.assertTrue(
            any(a.kind == "open_o_trunc_cache_invalidate" for a in fsm.actions)
        )

    def test_append_mode_writes_at_eof(self):
        fsm = make_fsm()
        fsm.seed(1, b"abc")
        fsm.open("app", 1, mode="a")
        fsm.write("app", 0, b"def")  # offset is ignored for append
        self.assertEqual(fsm.backends[1].snapshot(), b"abcdef")


class TestTruncation(unittest.TestCase):
    def test_passthrough_truncate_creates_eof_stale_reads(self):
        fsm = make_fsm(page_size=4)
        fsm.seed(2, b"0123456789ABCDEF")
        fsm.open("reader", 2, mode="r")
        fsm.open("truncator", 2, mode="r+", passthrough=True)

        before = fsm.read("reader", 0, 16)
        self.assertEqual(before.visible, b"0123456789ABCDEF")

        result = fsm.truncate(2, 6, source="passthrough", handle_id="truncator")
        self.assertIsNone(result.error)
        self.assertEqual(result.backend_version, 2)
        self.assertEqual(result.invalidated_pages, [])  # no daemon invalidation

        full = fsm.read("reader", 0, 16)
        self.assertTrue(full.stale)
        self.assertEqual(full.stale_kind, STALE_TRUNCATED_EOF)
        self.assertEqual(full.visible, b"0123456789ABCDEF")
        self.assertEqual(full.expected, b"012345")

        tail = fsm.read("reader", 4, 8)
        self.assertTrue(tail.stale)
        self.assertEqual(tail.stale_kind, STALE_TRUNCATED_EOF)
        self.assertEqual(tail.visible, b"456789AB")
        self.assertEqual(tail.expected, b"45")

        # Invalidation makes the cache refetch the shortened file.
        fsm.invalidate(2)
        self.assertEqual(fsm.read("reader", 0, 16).visible, b"012345")
        self.assertEqual(fsm.read("reader", 4, 8).visible, b"45")

        report = build_report(fsm)
        self.assertEqual(len(report.stale_reads), 2)
        self.assertTrue(
            any(i.kind == ISSUE_STALE_CACHE_MAPPING for i in report.wrong_mappings)
        )

    def test_fuse_truncate_is_coherent(self):
        fsm = make_fsm(page_size=4)
        fsm.seed(2, b"0123456789ABCDEF")
        fsm.open("reader", 2, mode="r")
        fsm.read("reader", 0, 16)

        result = fsm.truncate(2, 6, source="fuse")
        self.assertEqual(result.invalidated_pages, [0, 1, 2, 3])

        read = fsm.read("reader", 0, 16)
        self.assertFalse(read.stale)
        self.assertEqual(read.visible, b"012345")
        report = build_report(fsm)
        self.assertEqual(report.stale_reads, [])

    def test_truncate_event_through_scenario_runner(self):
        events = build_demo("truncate")
        result = run_scenario(events, page_size=8)
        self.assertEqual(len(result.report.stale_reads), 2)
        self.assertEqual(
            {r.stale_kind for r in result.report.stale_reads},
            {STALE_TRUNCATED_EOF},
        )
        # Final coherent FUSE truncate leaves the last read correct.
        self.assertFalse(result.report.reads[-1].stale)


class TestDaemonRestart(unittest.TestCase):
    def test_restart_invalidates_state_and_recovery_reopens(self):
        fsm = make_fsm(page_size=8)
        v1 = b"R1" + b"a" * 18
        v2 = b"R2" + b"b" * 18
        v3 = b"R3" + b"c" * 18
        fsm.seed(3, v1)
        fsm.open("cached_old", 3, mode="r")
        fsm.open("pt_old", 3, mode="r+", passthrough=True)
        self.assertEqual(fsm.read("cached_old", 0, 64).visible, v1)
        fsm.write("pt_old", 0, v2)
        stale = fsm.read("cached_old", 0, 64)
        self.assertTrue(stale.stale)

        record = fsm.restart()
        self.assertEqual(fsm.restart_count, 1)
        self.assertEqual(fsm.generation, 1)
        self.assertFalse(fsm.all_handles["cached_old"].alive)
        self.assertEqual(fsm.all_handles["cached_old"].death_reason, "daemon_restart")
        self.assertEqual(
            fsm.mappings["pt:pt_old"].state, MAPPING_DANGLING
        )
        self.assertEqual(fsm.caches, {})
        self.assertIn("daemon_restart", [t["event"] for t in fsm.trace])

        action_kinds = [a.kind for a in fsm.actions]
        for expected in (
            ACTION_DROP_ON_RESTART,
            ACTION_RESYNC_BACKEND_VERSION,
            "invalidate_kernel_pages",
            ACTION_MARK_MAPPINGS_DANGLING,
            ACTION_REMAP_PASSTHROUGH,
        ):
            self.assertIn(expected, action_kinds, "missing recovery action %s" % expected)

        # Old handles are rejected with ESTALE and produce mapping issues.
        old_read = fsm.read("cached_old", 0, 64)
        self.assertEqual(old_read.error, E_STALE)
        self.assertEqual(old_read.source, PATH_ERROR)
        old_pt_read = fsm.read("pt_old", 0, 64)
        self.assertEqual(old_pt_read.error, E_STALE)

        report = build_report(fsm)
        issue_kinds = [i.kind for i in report.wrong_mappings]
        self.assertIn(ISSUE_DANGLING_PASSTHROUGH, issue_kinds)
        self.assertIn(ISSUE_HANDLE_GENERATION, issue_kinds)
        self.assertIn(ISSUE_STALE_CACHE_MAPPING, issue_kinds)

        reopen_kinds = [
            a.kind
            for a in report.recovery_actions
            if a.status == STATUS_RECOMMENDED
        ]
        self.assertIn(ACTION_REOPEN_HANDLE, reopen_kinds)
        self.assertIn(ACTION_REMAP_PASSTHROUGH, reopen_kinds)

        # New daemon: reopen and re-establish the passthrough mapping.
        fsm.open("cached_new", 3, mode="r")
        fsm.open("pt_new", 3, mode="r+", passthrough=True)
        fresh_after_restart = fsm.read("cached_new", 0, 64)
        self.assertFalse(fresh_after_restart.stale)
        self.assertEqual(fresh_after_restart.visible, v2)

        # The structural hole still exists until an invalidate event.
        fsm.write("pt_new", 0, v3)
        stale_again = fsm.read("cached_new", 0, 64)
        self.assertTrue(stale_again.stale)
        self.assertEqual(stale_again.visible, v2)

        fsm.invalidate(3)
        recovered = fsm.read("cached_new", 0, 64)
        self.assertFalse(recovered.stale)
        self.assertEqual(recovered.visible, v3)

    def test_dangling_mapping_read_branch(self):
        fsm = make_fsm()
        fsm.seed(4, OLD)
        fsm.open("pt", 4, mode="r+", passthrough=True)
        # Simulate the kernel still using a mapping the daemon generation
        # no longer owns (mapping lease orphaned without a handle reset).
        fsm.mappings["pt:pt"].state = MAPPING_DANGLING
        obs = fsm.read("pt", 0, len(OLD))
        self.assertEqual(obs.error, "EIO")
        self.assertEqual(obs.source, PATH_ERROR)
        self.assertTrue(
            any(i.kind == ISSUE_DANGLING_PASSTHROUGH and i.caused_read_seq == obs.seq
                for i in fsm.issues)
        )

    def test_restart_demo_scenario(self):
        result = run_scenario(build_demo("restart"), page_size=8)
        report = result.report
        self.assertEqual(report.restart_count, 1)
        self.assertEqual(len(report.stale_reads), 2)
        kinds = [i.kind for i in report.wrong_mappings]
        self.assertIn(ISSUE_DANGLING_PASSTHROUGH, kinds)
        self.assertIn(ISSUE_HANDLE_GENERATION, kinds)
        text = format_report(report)
        self.assertIn("daemon", text.lower())
        json.loads(report_to_json(report))  # must be JSON-safe


class TestScenarioFilesAndCli(unittest.TestCase):
    def test_example_scenario_files(self):
        expected = {
            "mixed_io.json": 1,
            "truncate.json": 2,
            "restart.json": 2,
            "coherent.json": 0,
        }
        for filename, stale_count in expected.items():
            path = ROOT / "examples" / filename
            self.assertTrue(path.exists(), "missing example %s" % path)
            result = run_scenario_file(str(path))
            self.assertEqual(
                len(result.report.stale_reads),
                stale_count,
                msg="%s stale count mismatch" % filename,
            )
            json.loads(report_to_json(result.report))

    def test_unknown_event_and_missing_field(self):
        with self.assertRaises(ScenarioError):
            run_scenario([{"type": "nope"}])
        with self.assertRaises(ScenarioError):
            run_scenario([{"type": "open"}])

    def test_cli_demo_json(self):
        proc = subprocess.run(
            [sys.executable, "-m", "passthrough_fsm", "--demo", "mixed", "--json"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["summary"]["stale_reads"], 1)
        self.assertTrue(payload["summary"]["healthy"] is False)

    def test_cli_text_and_check_exit_codes(self):
        proc = subprocess.run(
            [sys.executable, "-m", "passthrough_fsm", "--demo", "mixed"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("STALE", proc.stdout)
        self.assertIn("Recovery actions", proc.stdout)
        self.assertIn("Stale reads", proc.stdout)

        check_bad = subprocess.run(
            [sys.executable, "-m", "passthrough_fsm", "--demo", "mixed", "--check"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        self.assertEqual(check_bad.returncode, 1)

        check_good = subprocess.run(
            [sys.executable, "-m", "passthrough_fsm", "examples/coherent.json", "--check"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        self.assertEqual(check_good.returncode, 0, msg=check_good.stdout + check_good.stderr)


class TestReadmeAndPythonCompat(unittest.TestCase):
    def test_readme_documents_simulation_and_test_command(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("python -m unittest", readme)
        self.assertIn("3.8", readme)
        # Must explicitly state that no real FUSE mount is performed.
        self.assertTrue(
            ("不挂载" in readme and "FUSE" in readme)
            or ("no real FUSE" in readme.lower() and "mount" in readme.lower())
        )

    def test_package_syntax_is_python38_compatible(self):
        for path in sorted(PACKAGE_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            try:
                ast.parse(source, filename=str(path), feature_version=(3, 8))
            except SyntaxError as exc:
                self.fail("%s is not Python 3.8 grammar compatible: %s" % (path.name, exc))


if __name__ == "__main__":
    unittest.main(verbosity=2)
