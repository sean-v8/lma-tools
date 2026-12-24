"""Remote verification must prove content rather than infer task success."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from lma_tools.upload import audit, cli

from .helpers import ID, metadata_fixture


class AuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "track.flac"
        self.path.write_bytes(b"audio")
        self.session = Mock()
        self.session.get_metadata.return_value = {
            "metadata": {"creator": "Artist", "collection": ["Band", "etree"]}
        }

    def test_followthrough_audit_outlasts_bounded_retry_window(self):
        with (
            patch.object(audit, "remote_state") as remote,
            patch.object(audit.time, "sleep") as sleep,
        ):
            remote.side_effect = [("different", "HEAD")] * 9 + [
                ("match", "metadata")
            ]
            result = audit.audit_upload(
                self.session, ID, [self.path], {}, wait_forever=True
            )
        self.assertEqual(result["files"], 1)
        self.assertEqual(remote.call_count, 10)
        self.assertEqual(sleep.call_args.args, (60,))

    def test_followthrough_audit_stops_if_local_file_changes(self):
        with (
            patch.object(
                audit, "remote_state", return_value=("different", "HEAD")
            ),
            patch.object(audit.time, "sleep") as sleep,
        ):
            sleep.side_effect = lambda delay: self.path.write_bytes(b"new")
            with self.assertRaisesRegex(ValueError, "Local files changed"):
                audit.audit_upload(
                    self.session, ID, [self.path], {}, wait_forever=True
                )

    def test_audit_confirms_files_and_required_collections(self):
        with patch.object(
            audit, "remote_state", return_value=("match", "HEAD")
        ):
            result = audit.audit_upload(
                self.session,
                ID,
                [self.path],
                {"creator": "Artist", "collection": ["Band", "etree"]},
            )
        self.assertEqual(result, {"files": 1, "fields": 2})
        self.session.submit_task.assert_not_called()

    def test_unknown_and_missing_checksums_never_verify(self):
        for state in ("unknown", "missing"):
            with (
                self.subTest(state=state),
                patch.object(
                    audit, "remote_state", return_value=(state, "HEAD")
                ),
                self.assertRaisesRegex(ValueError, "track.flac"),
            ):
                audit.audit_upload(
                    self.session, ID, [self.path], {}, attempts=1
                )

    def test_metadata_mismatch_retries_then_fails(self):
        with patch.object(audit.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "metadata: creator"):
                audit.audit_upload(
                    self.session, ID, [], {"creator": "Different"}
                )
        self.assertEqual(sleep.call_count, 7)

    def test_metadata_normalization_does_not_hide_real_changes(self):
        self.assertTrue(audit.equivalent("description", "A & B", "A &amp; B"))
        self.assertTrue(
            audit.equivalent("date", "2026-08-17", "2026-08-17T00:00:00Z")
        )
        self.assertFalse(audit.equivalent("creator", "A", "B"))
        self.assertFalse(
            audit.equivalent("collection", ["Band", "etree"], ["Band"])
        )

    def test_summary_distinguishes_missing_matching_changed_and_unknown(self):
        paths = []
        for name in ("upload", "skip", "replace", "check"):
            path = self.path.with_name(name + ".flac")
            path.write_bytes(name.encode())
            paths.append(path)
        evidence = audit.inventory(paths)
        item = Mock(
            files=[
                {"name": "skip.flac", **evidence["skip.flac"]},
                {"name": "replace.flac", "md5": "0" * 32, "size": "1"},
                {"name": "check.flac"},
            ]
        )
        with redirect_stdout(io.StringIO()):
            groups = audit.transfer_summary(item, paths)
        for name in ("upload", "skip", "replace", "check"):
            self.assertEqual(groups[name], [name + ".flac"])

    def test_audit_retries_stale_replacement_checksums(self):
        expected = audit.inventory([self.path])[self.path.name]
        for source in ("metadata", "HEAD"):
            with self.subTest(source=source):
                entry = {"name": self.path.name, "md5": "0" * 32, "size": 5}
                data = {"metadata": {}, "files": [entry]}
                self.session.get_metadata.return_value = data
                head = Mock(status_code=200)
                head.headers = {
                    "ETag": '"' + "0" * 32 + '"',
                    "Content-Length": "5",
                }
                self.session.head.return_value = head
                if source == "HEAD":
                    data["files"] = []

                def become_visible(_):
                    data["files"] = [{"name": self.path.name, **expected}]

                with patch.object(audit.time, "sleep") as sleep:
                    sleep.side_effect = become_visible
                    result = audit.audit_upload(
                        self.session, ID, [self.path], {}
                    )
                self.assertEqual(result, {"files": 1, "fields": 0})
                sleep.assert_called_once_with(2)
                self.session.send.assert_not_called()

    def test_persistent_checksum_mismatch_remains_an_audit_failure(self):
        self.session.get_metadata.return_value = {
            "metadata": {},
            "files": [{"name": self.path.name, "md5": "0" * 32, "size": 5}],
        }
        with patch.object(audit.time, "sleep") as sleep:
            with self.assertRaisesRegex(
                ValueError, "Post-upload audit not verified:.*different"
            ) as error:
                audit.audit_upload(self.session, ID, [self.path], {})
        self.assertNotIn("--force", str(error.exception))
        self.assertEqual(sleep.call_count, 7)
        self.assertEqual(self.session.get_metadata.call_count, 16)
        self.session.send.assert_not_called()
        self.session.submit_task.assert_not_called()

    def test_task_states_are_read_only(self):
        for summary, expected in (
            ({"queued": 1}, "deriving"),
            ({"running": 1}, "deriving"),
            ({"error": 1}, "derive failed"),
            ({"paused": 1}, "derive failed"),
            ({}, "verified"),
        ):
            with self.subTest(summary=summary):
                self.session.get_tasks_summary.return_value = summary
                self.assertEqual(audit.task_status(self.session, ID), expected)
        self.session.submit_task.assert_not_called()

    def test_audit_failure_prevents_final_derive_and_run_success(self):
        with metadata_fixture(self) as (folder, _, session, args):
            with patch.object(
                cli, "audit_upload", side_effect=ValueError("audit")
            ):
                with self.assertRaisesRegex(ValueError, "audit"):
                    cli.main(args)
            session.submit_task.assert_not_called()
            journal = cli.Journal(folder.parent / f"{ID}_lma.log", ID)
            self.assertNotIn("run_ok", [e["event"] for e in journal.events()])

    def test_dry_run_queries_without_editor_prompts_or_writes(self):
        with metadata_fixture(self) as (folder, item, session, args):
            before = {
                p: p.read_bytes()
                for p in folder.parent.rglob("*")
                if p.is_file()
            }
            with (
                patch.object(cli, "edit_review", side_effect=AssertionError),
                patch("builtins.input", side_effect=AssertionError),
            ):
                self.assertEqual(cli.main([*args, "--dry-run"]), 0)
            after = {
                p: p.read_bytes()
                for p in folder.parent.rglob("*")
                if p.is_file()
            }
            self.assertEqual(before, after)
            session.get_item.assert_called_once()
            item.modify_metadata.assert_not_called()
            item.upload_file.assert_not_called()
            session.submit_task.assert_not_called()

    def test_only_unresolved_files_are_rechecked(self):
        other = self.path.with_name("notes.txt")
        other.write_text("notes")
        calls = []

        def state(session, identifier, name, digest, size):
            calls.append(name)
            if name == "notes.txt" and calls.count(name) == 1:
                return "missing", "HEAD"
            return "match", "metadata"

        output = io.StringIO()
        with (
            patch.object(audit, "remote_state", side_effect=state),
            patch.object(audit.time, "sleep") as sleep,
            redirect_stdout(output),
        ):
            result = audit.audit_upload(
                self.session, ID, [self.path, other], {}
            )
        self.assertEqual(calls, ["track.flac", "notes.txt", "notes.txt"])
        self.assertEqual(result["files"], 2)
        sleep.assert_called_once_with(2)
        self.assertEqual(
            output.getvalue(), "Waiting for remote checksums...\n"
        )
        self.session.submit_task.assert_not_called()

    def test_backoff_is_capped_and_reports_checksum_evidence(self):
        self.session.get_metadata.return_value = {
            "files": [{"name": "track.flac", "md5": "0" * 32, "size": 99}],
        }
        with (
            patch.object(audit.time, "monotonic", return_value=0),
            patch.object(audit.time, "sleep") as sleep,
            self.assertRaises(ValueError) as error,
        ):
            audit.audit_upload(self.session, ID, [self.path], {})
        self.assertEqual(
            [c.args[0] for c in sleep.call_args_list],
            [2, 4, 8, 16, 30, 30, 30],
        )
        self.assertIn("expected MD5", str(error.exception))
        self.assertIn("remote metadata MD5 " + "0" * 32, str(error.exception))
        self.assertIn("size 99", str(error.exception))

    def test_elapsed_requests_reduce_remaining_wait(self):
        with (
            patch.object(
                audit, "remote_state", return_value=("unknown", "HEAD")
            ),
            patch.object(audit.time, "monotonic", side_effect=[0, 119, 120]),
            patch.object(audit.time, "sleep") as sleep,
            self.assertRaises(ValueError),
        ):
            audit.audit_upload(self.session, ID, [self.path], {})
        sleep.assert_called_once_with(1)
