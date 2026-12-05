"""Streaming availability is distinct from overall derive completion."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from requests import Timeout

from lma_tools.upload import playable


class PlayableTests(unittest.TestCase):
    def setUp(self):
        self.source = {"name": "song.flac", "md5": "a", "size": "100"}
        self.mp3 = {
            "name": "song.mp3",
            "md5": "b",
            "size": "20",
            "mtime": "10",
        }

    def plan(self, changed=False):
        return playable.streaming_plan(
            [Path("song.flac")],
            [self.source, self.mp3],
            {"song.flac": {"md5": "new" if changed else "a", "size": 100}},
        )

    def test_replacement_waits_for_fresh_evidence(self):
        plan = self.plan(changed=True)
        self.assertEqual(
            playable.streaming_states(plan, [self.mp3]),
            {"song.mp3": "awaiting refresh"},
        )
        for fresh in (dict(self.mp3, md5="new"), dict(self.mp3, mtime="11")):
            self.assertEqual(
                playable.streaming_states(plan, [fresh]),
                {"song.mp3": "playable"},
            )
        self.assertEqual(
            playable.streaming_states(self.plan(), [self.mp3]),
            {"song.mp3": "playable"},
        )

    def test_missing_empty_or_unchecksummed_mp3_is_not_playable(self):
        for entries in (
            [],
            [dict(self.mp3, size=0)],
            [dict(self.mp3, md5="")],
        ):
            self.assertEqual(
                playable.streaming_states(self.plan(), entries),
                {"song.mp3": "deriving"},
            )

    def test_playable_tracks_do_not_end_running_derive_monitor(self):
        output = io.StringIO()
        with (
            patch.object(playable, "ArchiveSession") as factory,
            patch.object(
                playable,
                "task_status",
                side_effect=["deriving", "deriving", "verified"],
            ),
            patch.object(playable.time, "sleep") as sleep,
            redirect_stdout(output),
        ):
            session = factory.return_value.__enter__.return_value
            session.get_metadata.return_value = {"files": [self.mp3]}
            playable.watch_streaming("item", self.plan())
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(output.getvalue().count("song.mp3: playable"), 1)
        self.assertIn("1/1 playable; deriving", output.getvalue())
        self.assertIn("1/1 playable; verified", output.getvalue())
        session.submit_task.assert_not_called()
        session.upload_file.assert_not_called()

    def test_poll_failure_retries_and_cancel_is_only_local(self):
        output = io.StringIO()
        with (
            patch.object(playable, "ArchiveSession") as factory,
            patch.object(
                playable.time, "sleep", side_effect=KeyboardInterrupt
            ),
            redirect_stdout(output),
        ):
            session = factory.return_value.__enter__.return_value
            session.get_metadata.side_effect = Timeout()
            playable.watch_streaming("item", self.plan())
        self.assertIn("Archive derivation continues", output.getvalue())
        session.submit_task.assert_not_called()

    def test_finished_task_reports_unconfirmed_replacement(self):
        output = io.StringIO()
        with (
            patch.object(playable, "ArchiveSession") as factory,
            patch.object(
                playable, "task_status", side_effect=["deriving", "verified"]
            ),
            patch.object(playable.time, "sleep"),
            redirect_stdout(output),
        ):
            session = factory.return_value.__enter__.return_value
            session.get_metadata.return_value = {"files": [self.mp3]}
            playable.watch_streaming("item", self.plan(changed=True))
        self.assertIn("0/1 playable", output.getvalue())
        self.assertIn("unconfirmed", output.getvalue())

    def test_show_lock_is_released_before_monitoring(self):
        from lma_tools.upload import cli
        from tests.upload.helpers import metadata_fixture

        with metadata_fixture(self) as (folder, _, _, args):

            def upload(arguments, *unused):
                arguments._streaming_watch = "item", {}
                return 0

            def watch(*unused):
                with cli.show_lock(folder):
                    pass

            with (
                patch.object(cli, "run_upload", side_effect=upload),
                patch.object(
                    playable, "watch_streaming", side_effect=watch
                ) as monitor,
            ):
                self.assertEqual(cli.main([*args, "-u"]), 0)
            monitor.assert_called_once()
