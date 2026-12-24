"""Accepted upload continuations finalize without sending file data again."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from lma_tools.upload import continuation, multipart
from lma_tools.upload.cli import Journal
from lma_tools.upload.progress import UploadCancelled
from lma_tools.upload.recovery import RecoveryPolicy


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.file = self.root / "track.flac"
        self.file.write_bytes(b"audio")
        self.journal = Journal(self.root / "show.log", "artist")
        self.enterContext(
            patch.object(
                continuation, "state_directory", return_value=self.root
            )
        )

    def request(self):
        request = continuation.Continuation(
            "artist", [self.file], {"creator": "Artist"}, [], self.journal
        )
        request.ready()
        self.addCleanup(request.close)
        return request

    def test_pending_is_private_and_locked_until_worker_exits(self):
        request = self.request()
        self.assertEqual(request.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(BlockingIOError):
            continuation.claim(request.path)
        with patch.object(continuation.subprocess, "Popen") as spawn:
            continuation.resume_pending()
        spawn.assert_not_called()
        request.close()
        with patch.object(continuation.subprocess, "Popen") as spawn:
            continuation.resume_pending()
        spawn.assert_called_once()
        self.assertIn(str(request.path), spawn.call_args.args[0])

    def test_restart_waits_for_checksum_then_audits_before_derive(self):
        request = self.request()
        request.close()
        steps = []
        with (
            patch.object(continuation, "ArchiveSession") as sessions,
            patch.object(continuation, "ShowProgress") as progress,
            patch.object(
                continuation,
                "remote_state",
                side_effect=[("unknown", "HEAD"), ("match", "metadata")],
            ) as remote,
            patch.object(continuation.time, "sleep") as sleep,
            patch.object(
                continuation,
                "audit_upload",
                side_effect=lambda *a, **kw: (
                    steps.append("audit") or {"files": 1}
                ),
            ) as audit,
            patch.object(
                continuation,
                "queue_final_derive",
                side_effect=lambda *a: steps.append("derive"),
            ),
        ):
            continuation.finish(request.path)
        self.assertEqual(steps, ["audit", "derive"])
        sleep.assert_called_once_with(60)
        self.assertEqual(remote.call_count, 2)
        self.assertEqual(audit.call_args.args[3], {"creator": "Artist"})
        self.assertFalse(request.path.exists())
        progress.return_value.close.assert_called_once_with("deriving")
        session = sessions.return_value.__enter__.return_value
        session.upload_file.assert_not_called()
        self.assertIn("run_ok", [e["event"] for e in self.journal.events()])

    def test_changed_local_files_block_without_audit_or_derive(self):
        request = self.request()
        request.close()
        self.file.write_bytes(b"changed")
        with (
            patch.object(continuation, "ArchiveSession"),
            patch.object(continuation, "ShowProgress"),
            patch.object(continuation, "audit_upload") as audit,
            patch.object(continuation, "queue_final_derive") as derive,
        ):
            continuation.finish(request.path)
        audit.assert_not_called()
        derive.assert_not_called()
        self.assertTrue(request.path.with_suffix(".blocked").exists())

    def test_failed_audit_never_submits_derive(self):
        request = self.request()
        request.close()
        with (
            patch.object(continuation, "ArchiveSession"),
            patch.object(continuation, "ShowProgress"),
            patch.object(
                continuation,
                "remote_state",
                return_value=("match", "metadata"),
            ),
            patch.object(
                continuation,
                "audit_upload",
                side_effect=ValueError("different metadata"),
            ),
            patch.object(continuation, "queue_final_derive") as derive,
        ):
            continuation.finish(request.path)
        derive.assert_not_called()
        self.assertTrue(request.path.with_suffix(".blocked").exists())

    def test_persisted_payload_has_no_credentials(self):
        request = self.request()
        payload = json.loads(request.path.read_text())
        self.assertEqual(payload["inventory"]["track.flac"]["size"], 5)
        self.assertNotIn("session", payload)
        self.assertNotIn("config", payload)

    def test_live_assembly_wait_outlasts_retry_budget(self):
        upload = object.__new__(multipart.MultipartUpload)
        upload.policy = RecoveryPolicy(retries=0, checks=1)
        upload.cancel = None
        upload.progress = Mock()
        upload.path = self.file
        upload.size = 5
        upload.stamp = self.file.stat().st_mtime_ns
        upload.digest = "digest"
        upload.identifier = "artist"
        upload.session = Mock()
        upload.journal = Mock()
        upload.state = {"upload_id": "accepted"}
        with (
            patch.object(
                multipart,
                "remote_state",
                side_effect=[("unknown", "HEAD"), ("match", "metadata")],
            ),
            patch.object(multipart.time, "sleep") as sleep,
        ):
            result = upload.verify(wait_forever=True)
        self.assertTrue(result["multipart"])
        sleep.assert_called_once_with(60)
        upload.cancel = Mock()
        upload.cancel.is_set.return_value = False
        upload.cancel.wait.return_value = True
        with (
            patch.object(
                multipart, "remote_state", return_value=("unknown", "HEAD")
            ),
            self.assertRaises(UploadCancelled),
        ):
            upload.verify(wait_forever=True)
