"""Regression tests using disposable, synthetic OpenCode databases."""

import argparse
import io
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import ocdbc


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "history #1?.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.args = argparse.Namespace(path=str(self.path), force=True, no_backup=False,
                                       skip_fuser=False)

    def legacy(self):
        self.db.executescript("""
            CREATE TABLE session(id TEXT PRIMARY KEY, time_created INTEGER);
            CREATE TABLE message(id TEXT, session_id TEXT, data TEXT);
            CREATE TABLE part(data TEXT);
            INSERT INTO session VALUES ('shared', 1000);
            INSERT INTO message VALUES ('old', 'shared', '{"time":{"created":1000}}');
            INSERT INTO part VALUES ('old part');
        """)

    def current(self):
        self.db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER);
            CREATE TABLE session_message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE session_part(message_id TEXT, ordinal INTEGER, data TEXT);
            INSERT INTO session_v2 VALUES ('shared', NULL, 1000);
            INSERT INTO session_message VALUES ('m1', 'shared', 1000, 'abcd');
            INSERT INTO session_message VALUES ('m2', 'child', 2000, '你好');
            INSERT INTO session_part VALUES ('m2', 0, '中文');
            INSERT INTO session_part VALUES ('m2', 1, '!');
        """)
        with self.db:
            self.db.execute("INSERT INTO session_v2 VALUES ('child', 'shared', ?)",
                            (int(time.time() * 1000),))

    def test_legacy_timestamp_and_counts(self):
        self.legacy()
        stats = ocdbc.collect_stats(self.path)
        self.assertEqual(stats["generation"], "1.x")
        self.assertEqual(stats["session_rows"], 1)
        self.assertEqual(stats["part_rows"], 1)
        self.assertEqual(stats["largest_messages"][0][3], "1970-01-01 00:00:01")

    def test_current_bytes_dates_and_children(self):
        self.current()
        stats = ocdbc.collect_stats(self.path)
        self.assertEqual(stats["session_age"], [("0–7 days", 1), ("90+ days", 1)])
        self.assertEqual(stats["session_oldest"], "1970-01-01 00:00:01")
        self.assertGreater(stats["session_newest"], stats["session_oldest"])
        self.assertEqual(stats["message_data_total"], 10)
        self.assertEqual(stats["message_data_avg"], 5)
        self.assertEqual(stats["message_data_max"], 6)
        self.assertEqual(stats["part_data_total"], 7)
        self.assertEqual(stats["largest_messages"][0], ("m2", "child", 6, "1970-01-01 00:00:02"))

    def test_upgraded_report_uses_only_current_history(self):
        self.legacy()
        self.current()
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            ocdbc.cmd_analyze(self.args)
        report = output.getvalue()
        self.assertEqual(errors.getvalue(), "")
        self.assertIn("OpenCode 2.x", report)
        self.assertRegex(report, r"Total:\s+2\b")
        for table in ("session_message", "session_part", "session_v2"):
            self.assertRegex(report, rf"{table}\s+2\b")
        self.assertNotIn("old ", report)

    def test_empty_current_history_does_not_revive_legacy_sessions(self):
        self.legacy()
        self.db.executescript("""
            CREATE TABLE session_v2(id TEXT, time_created INTEGER);
            CREATE TABLE session_message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE session_part(data TEXT);
        """)
        stats = ocdbc.collect_stats(self.path)
        self.assertEqual(stats["session_rows"], 0)
        self.assertEqual(stats["message_data_avg"], 0)
        self.assertEqual(stats["largest_messages"], [])

    def test_partial_upgrade_never_mixes_legacy_messages(self):
        self.legacy()
        self.db.execute("CREATE TABLE session_v2(id TEXT, time_created INTEGER)")
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            ocdbc.cmd_analyze(self.args)
        self.assertIn("session_message", errors.getvalue())
        self.assertRegex(output.getvalue(), r"session_message\s+N/A")
        self.assertNotIn("old ", output.getvalue())

    def test_analyze_reads_only_committed_wal_records(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.current()
        self.db.execute("INSERT INTO session_v2 VALUES ('pending', NULL, 2000)")
        before = self.path.read_bytes()
        stats = ocdbc.collect_stats(self.path)
        self.assertEqual(stats["session_rows"], 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(self.db.in_transaction)

    def test_read_only_connection_cannot_create_a_missing_database(self):
        missing = self.path.with_name("missing.db")
        with self.assertRaises(sqlite3.OperationalError):
            ocdbc.collect_stats(missing)
        self.assertFalse(missing.exists())

    @patch("ocdbc.check_db_locked", return_value=["123"])
    def test_refuse_busy_database(self, locked):
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            ocdbc.cmd_vacuum(self.args)
        locked.assert_called_once_with(self.args.path)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @patch("ocdbc.check_db_locked", return_value=[])
    def test_vacuum_and_backup_preserve_both_histories(self, _locked):
        self.legacy()
        self.current()
        expected = list(self.db.iterdump())
        self.db.close()
        output = io.StringIO()
        with redirect_stdout(output):
            ocdbc.cmd_vacuum(self.args)
        self.assertIn("auto_vacuum set to INCREMENTAL", output.getvalue())
        backup, = self.path.parent.glob("*.backup.*")
        for path in (backup, self.path):
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(list(db.iterdump()), expected)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
        stats = ocdbc.collect_stats(self.path)
        self.assertEqual(stats["auto_vacuum"], 2)
        self.assertEqual(stats["journal_mode"], "wal")
