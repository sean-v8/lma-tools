"""A transient derive failure must not permanently stop task polling."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lma_tools.upload import dashboard, tasks


class DeriveRecoveryTests(unittest.TestCase):
    def test_saved_failure_is_rechecked_and_replaced_by_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "run.json"
            job = dict(
                identifier="artist2026-11-29",
                started=100,
                heartbeat=200,
                status="deriving",
                total=100,
                sent=100,
                confirmed=100,
                completed=1,
                files=1,
                rate=12,
                transfer_finished=True,
            )
            original = json.dumps(job)
            path.write_text(original)
            path.with_suffix(".done").write_text(
                json.dumps(
                    dict(
                        identifier=job["identifier"],
                        started=100,
                        status="derive failed",
                        finished=300,
                    )
                )
            )
            rows = dashboard.read_jobs(root, now=100000)
            self.assertEqual(len(rows), 1)
            self.assertFalse(rows[0].get("_task_complete"))
            with patch.object(tasks.Thread, "start"):
                monitor = tasks.TaskMonitor()
            key = (job["identifier"], 100)
            history = dashboard.DashboardJobs(opened=100000)
            monitor.states[key] = "derive failed"
            monitor.finished[key] = 300
            rows = monitor.update(rows)
            self.assertFalse(rows[0].get("_task_complete"))
            self.assertEqual(len(history.update(rows)), 1)
            self.assertIsNone(tasks.saved_completion(rows[0]))
            monitor.states[key] = "deriving"
            rows = monitor.update(rows)
            self.assertEqual(rows[0]["status"], "deriving")
            monitor.states[key] = "verified"
            monitor.finished[key] = 100010
            rows = monitor.update(rows)
            self.assertEqual(rows[0]["status"], "verified")
            self.assertTrue(rows[0]["_task_complete"])
            self.assertEqual(
                tasks.saved_completion(rows[0])["finished"], 100010
            )
            self.assertEqual(path.read_text(), original)
            restarted = dashboard.DashboardJobs(opened=100020)
            self.assertEqual(
                restarted.update(dashboard.read_jobs(root, now=100020)), []
            )

    def test_failed_snapshot_survives_expiry_for_rechecking(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            job = dict(
                identifier="artist",
                started=100,
                heartbeat=200,
                status="derive failed",
                total=1,
                sent=1,
                confirmed=1,
                completed=1,
                files=1,
                rate=0,
            )
            (root / "run.json").write_text(json.dumps(job))
            rows = dashboard.read_jobs(root, now=100000)
            with patch.object(tasks.Thread, "start"):
                monitor = tasks.TaskMonitor()
            monitor.update(rows)
            self.assertIn(("artist", 100), monitor.pending)

    def test_failure_poll_does_not_record_completion_time(self):
        with patch.object(tasks.Thread, "start"):
            monitor = tasks.TaskMonitor()
        key = ("artist", 100)
        monitor.pending.add(key)
        monitor.finished[key] = 200
        with (
            patch.object(monitor.stop, "wait", side_effect=[False, True]),
            patch.object(tasks, "ArchiveSession"),
            patch.object(tasks, "task_status", return_value="derive failed"),
        ):
            monitor._run()
        self.assertEqual(monitor.states[key], "derive failed")
        self.assertNotIn(key, monitor.finished)
