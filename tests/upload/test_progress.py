"""Aligned progress, total accounting and transient warnings."""

import io
import json
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import requests
from requests import Request, Session

from lma_tools.upload import cli
from lma_tools.upload.progress import (
    OrderedProgress,
    ProgressBoard,
    SharedColumns,
    TransferSession,
    UploadBody,
    UploadCancelled,
    watch_transfer,
)
from lma_tools.upload.recovery import RecoveryPolicy, upload_with_recovery
from tests.helpers import TtyBuffer
from tests.upload.helpers import ID, response


class ColumnTests(unittest.TestCase):
    def assert_aligned(self, bars, width):
        lines = [str(bar) for bar in bars]
        self.assertEqual(len({line.index("|") for line in lines}), 1)
        self.assertEqual(len({line.rindex("|") for line in lines}), 1)
        self.assertEqual(len({len(line) for line in lines}), 1)
        for line in lines:
            self.assertLessEqual(len(line), width)
            self.assertIn("B/s", line)
            self.assertTrue(line.endswith("]"), line)
        return lines

    def test_file_rows_share_columns_across_metrics_and_resize(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = []
            with patch.dict("os.environ", TERM="xterm"):
                board = ProgressBoard(TtyBuffer())
                try:
                    for index, name in enumerate(
                        [
                            "short.flac",
                            "artist2026-01-01.long.s1t01.flac",
                            "another.s1t02.flac",
                        ]
                    ):
                        path = Path(tmp) / name
                        with path.open("wb") as handle:
                            handle.truncate(1024 ** (index + 1))
                        row = board.row(path, index)
                        rows.append(row)
                        row.bar.dynamic_ncols = None
                        row.bar.ncols = 160
                        row.bar.n = 123 * (index + 1)
                        row.bar._ema_dn = lambda n=index: 10 ** (n + 1)
                        row.bar._ema_dt = lambda: 1
                    board._redraw()
                    bars = [row.bar for row in rows]
                    lines = self.assert_aligned(bars, 160)
                    self.assertIn("short.flac ", lines[0])
                    rows[1].status("ack")
                    self.assert_aligned(bars, 160)
                    for bar in bars:
                        bar.ncols = 80
                    board._redraw()
                    self.assert_aligned(bars, 80)
                    rows[1].close()
                    self.assert_aligned([rows[0].bar, rows[2].bar], 80)
                finally:
                    for row in rows:
                        row.close()

    def test_historical_eta_padding_shrinks_in_both_progress_views(self):
        for statuses in (
            ("assembling", "complete"),
            ("2/4 completed, 1 running", "2/4 completed"),
        ):
            with self.subTest(statuses=statuses):
                bars = []
                columns = SharedColumns()
                try:
                    for status in statuses:
                        bar = OrderedProgress(
                            total=882 * 1024**2,
                            desc="artist2026-11-14.long-name",
                            ncols=180,
                            file=TtyBuffer(),
                            delay=1,
                        )
                        bar.n = 1
                        bar._ema_dn = lambda: 1e-20
                        bar._ema_dt = lambda: 1
                        bar.set_postfix_str(status, refresh=False)
                        bars.append(bar)
                    columns.prepare(bars)
                    old_width = columns.widths["remaining"]
                    self.assertLessEqual(old_width, 7)
                    for bar in bars:
                        bar.n = bar.total
                        bar._ema_dn = lambda: 100
                    for width in (95, 180, 95):
                        for bar in bars:
                            bar.ncols = width
                        columns.prepare(bars)
                        self.assertEqual(
                            columns.widths["remaining"],
                            7 if width >= 120 else 5,
                        )
                        lines = self.assert_aligned(bars, width)
                        self.assertTrue(
                            all(
                                "<00:00," in line.replace(" ", "")
                                for line in lines
                            )
                        )
                finally:
                    for bar in bars:
                        bar.close()

    def test_normal_transfer_updates_keep_column_boundaries(self):
        bar = OrderedProgress(
            total=250 * 1024**2,
            desc="artist2026-11-14.recording.flac",
            ncols=140,
            file=TtyBuffer(),
            delay=1,
        )
        columns = SharedColumns()
        try:
            layouts = []
            for rate, status in (
                (None, "waiting"),
                (32 * 1024, "part 1/16"),
                (150 * 1024, "ack 1/16"),
                (2 * 1024**2, "retrying part"),
                (500 * 1024, "assembling"),
                (100 * 1024, "complete"),
            ):
                bar.n = 16 * 1024**2 if rate else 0
                bar._ema_dn = lambda rate=rate: rate
                bar._ema_dt = lambda rate=rate: 1 if rate else 0
                bar.set_postfix_str(status, refresh=False)
                columns.prepare([bar])
                layouts.append(
                    (
                        columns.label_width,
                        columns.bar_width,
                        dict(columns.widths),
                    )
                )
                self.assertLess(len(str(bar)), 140)
            self.assertTrue(all(row == layouts[0] for row in layouts))
        finally:
            bar.close()

    def test_resume_counts_checkpointed_bytes_without_an_inflated_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"x" * 100)
            with patch.dict("os.environ", TERM="xterm"):
                row = ProgressBoard(TtyBuffer()).row(path, 1)
                try:
                    row.resume(80)
                    values = row.bar.format_dict
                    self.assertEqual(values["n"], 80)
                    self.assertEqual(values["upload_rate"], "0.00 B/s")
                    row.advance(10)
                    self.assertEqual(row.bar.n, 90)
                finally:
                    row.close()

    def test_dashboard_rows_use_longest_label_and_same_bar_width(self):
        bars = []
        columns = SharedColumns(timing=False)
        try:
            for index, name in enumerate(
                [
                    "short2026-01-01",
                    "longer-artist2026-01-01.recording",
                    "third2026-01-02",
                ]
            ):
                bar = OrderedProgress(
                    total=1024 ** (index + 1),
                    desc=name,
                    file=TtyBuffer(),
                    ncols=140,
                    delay=1,
                )
                bar.n = index + 1
                bar.set_postfix_str(
                    f"{index}/12 confirmed, uploading", refresh=False
                )
                bars.append(bar)
            columns.prepare(bars)
            lines = self.assert_aligned(bars, 140)
            self.assertEqual(lines[0].index("|"), len(bars[1].desc) + 5)
            bars[-1].set_description_str("a-much-longer-show2026-01-02", False)
            columns.prepare(bars)
            self.assert_aligned(bars, 140)
        finally:
            for bar in bars:
                bar.close()


class ShowTotalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.files = [Path(temporary.name) / name for name in ("a", "b")]
        for path in self.files:
            path.write_bytes(b"x" * 100)
        environment = patch.dict("os.environ", TERM="xterm")
        environment.start()
        self.addCleanup(environment.stop)

    def board(self, stream=None, **kwargs):
        board = ProgressBoard(
            stream if stream is not None else TtyBuffer(),
            files=self.files,
            **kwargs,
        )
        self.addCleanup(board.close)
        return board

    def test_assembly_retains_average_across_part_resets_and_waits(self):
        board = self.board()
        row = board.row(self.files[0], 1)
        with patch(
            "lma_tools.upload.progress.monotonic", return_value=10
        ) as clock:
            row.resume(0)
            clock.return_value = 12
            row.advance(40)
            clock.return_value = 13
            row.resume(40)
            clock.return_value = 20
            row.advance(60)
            clock.return_value = 25
            row.resume(100)
            row.status("completing")
            self.assertEqual(row.bar.format_dict["rate"], 10)
            clock.return_value = 300
            row.finish("assembling")
            self.assertEqual(row.bar.format_dict["rate"], 10)
            self.assertEqual(board.row(self.files[0], 1), row)
            row.status("assembling")
            board.complete(self.files[0].name)
            self.assertEqual(row.bar.format_dict["rate"], 10)

    def test_assembly_average_excludes_restored_bytes(self):
        for offset in (80, 100):
            with self.subTest(offset=offset):
                board = self.board()
                row = board.row(self.files[0], 1)
                with patch(
                    "lma_tools.upload.progress.monotonic", return_value=10
                ) as clock:
                    row.resume(offset)
                    clock.return_value = 20
                    if offset < 100:
                        row.advance(100 - offset)
                    row.resume(100)
                    clock.return_value = 300
                    row.status("assembling")
                    self.assertEqual(
                        row.bar.format_dict["rate"], (100 - offset) / 10
                    )

    def test_cursor_is_hidden_until_board_closes(self):
        board = self.board()
        stream = board.stream
        self.assertTrue(stream.getvalue().endswith("\x1b[?25l"))
        board.close()
        self.assertTrue(stream.getvalue().endswith("\x1b[?25h"))
        output = stream.getvalue()
        board.close()
        self.assertEqual(stream.getvalue(), output)

    def test_cursor_is_restored_if_final_redraw_fails(self):
        board = self.board()
        with patch.object(board, "_redraw", side_effect=OSError("terminal")):
            with self.assertRaises(OSError):
                board.close()
        self.assertTrue(board.stream.getvalue().endswith("\x1b[?25h"))

    def test_total_uses_live_samples_then_freezes_final_average(self):
        board = self.board()
        row = board.row(self.files[0], 0)
        with patch(
            "lma_tools.upload.progress.monotonic", return_value=10
        ) as clock:
            row.begin()
            clock.return_value = 12
            row.advance(20)
            self.assertEqual(board._rate(), 10)
            clock.return_value = 14
            row.advance(60)
            self.assertGreater(board._rate(), 10)
            self.assertNotEqual(board._rate(), 20)
            board.complete("b")
            clock.return_value = 20
            row.advance(20)
            self.assertEqual(board._rate(), 10)
            row.status("assembling")
            clock.return_value = 200
            self.assertEqual(board._rate(), 10)
            board.complete("a")
            self.assertEqual(board._rate(), 10)

    def test_upload_redraw_never_adds_scrollback_lines(self):
        stream = TtyBuffer()
        board = self.board(stream=stream)
        board.stop.set()
        board.thread.join()
        bars = [board.total, *(row.bar for row in board.rows)]
        for width in (180, 95, 160, 95):
            for bar in bars:
                bar.dynamic_ncols = None
                bar.ncols = width
            stream.seek(0)
            stream.truncate()
            board._redraw()
            self.assertNotIn("\n", stream.getvalue())
            self.assertNotIn("\x1b[2J", stream.getvalue())
            self.assertEqual(stream.getvalue().count("TOTAL"), 1)

    def test_refresh_thread_redraws_while_transport_is_idle(self):
        board = self.board()
        refreshed = Event()
        with patch.object(board, "_redraw", side_effect=refreshed.set):
            self.assertTrue(refreshed.wait(2))
        board.close()
        self.assertFalse(board.thread.is_alive())

    def test_retries_reset_only_unconfirmed_progress(self):
        board = self.board()
        first = board.row(self.files[0], 0)
        second = board.row(self.files[1], 1)
        first.begin()
        first.advance(80)
        board.complete("b")
        second.close()
        self.assertEqual(board.total.n, 180)
        first.begin()
        self.assertEqual(board.total.n, 100)
        first.advance(150)
        self.assertEqual(board.total.n, 200)
        self.assertEqual(board.wire, 230)
        board.complete("a")
        board.complete("a")
        first.begin()
        first.advance(1)
        first.close()
        self.assertEqual(board.total.n, 200)
        self.assertEqual(board.rows, [first, second])
        self.assertFalse(board.total.disable)
        board.close()
        board.close()
        self.assertTrue(board.total.disable)

    def test_resume_and_skips_never_inflate_wire_rate(self):
        board = self.board()
        row = board.row(self.files[0], 0)
        board.started = 10
        with patch(
            "lma_tools.upload.progress.monotonic", return_value=20
        ) as clock:
            row.resume(80)
            board.complete("b")
            self.assertEqual(board.total.n, 180)
            self.assertEqual(board.total.format_dict["rate"], 0)
            row.advance(10)
            self.assertEqual(board.total.n, 190)
            clock.return_value = 21
            self.assertEqual(board.total.format_dict["rate"], 10)
            row.resume(90)
            self.assertEqual(board.wire, 10)
            row.begin()
            self.assertEqual(row.bar._resume_offset, 0)
            self.assertEqual(board.total.n, 100)

    def test_total_and_rows_share_columns_and_survive_resize_messages(self):
        board = self.board()
        rows = [board.row(path, i) for i, path in enumerate(self.files)]
        bars = [board.total, *(row.bar for row in rows)]
        for width in (160, 80, 120):
            for bar in bars:
                bar.dynamic_ncols = None
                bar.ncols = width
            with patch.object(board.separator, "display") as separator:
                board._redraw()
            separator.assert_called_once_with(msg="-" * (width - 1), pos=1)
            lines = [str(bar) for bar in bars]
            self.assertEqual([abs(bar.pos) for bar in bars], [0, 2, 3])
            self.assertEqual(len({line.index("|") for line in lines}), 1)
            self.assertEqual(len({line.rindex("|") for line in lines}), 1)
            self.assertTrue(all(len(line) < width for line in lines))
            board.message("Keep this status")
        rows[0].close()
        self.assertEqual(abs(rows[1].bar.pos), 3)
        self.assertIn("Keep this status", board.stream.getvalue())
        self.assertNotIn("\x1b[J", board.stream.getvalue())
        self.assertNotIn("\x1b[2J", board.stream.getvalue())

    def test_reflow_taller_than_screen_restores_the_actual_anchor(self):
        board = self.board()
        bars = [board.total, *(row.bar for row in board.rows)]
        for bar in bars:
            bar.dynamic_ncols = None
            bar.ncols = 180
        board._redraw()
        for bar in bars:
            bar._rendered_width = 179
            bar.ncols = 95
        stream = board.stream
        stream.seek(0)
        stream.truncate()
        board.columns.prepare(bars)
        # Model a four-row viewport: the eight reflowed rows cannot fit.
        row, saved = 2, None
        controls = re.findall(r"\x1b(?:[78]|\[[0-9]*[AB])", stream.getvalue())
        for control in controls:
            if control == "\x1b7":
                saved = row
            elif control == "\x1b8":
                row = saved
            else:
                count = int(control[2:-1] or "1")
                row = max(
                    0,
                    min(3, row + count * (1 if control.endswith("B") else -1)),
                )
        self.assertEqual(row, 1)
        self.assertNotIn("\n", stream.getvalue())

    def test_file_row_restores_anchor_when_downward_movement_clips(self):
        board = self.board()
        stream = board.stream
        stream.seek(0)
        stream.truncate()
        board.rows[0].bar.moveto(60)
        board.rows[0].bar.moveto(-60)
        self.assertEqual(stream.getvalue(), "\x1b7\x1b[60B\x1b8")

    def test_resize_clears_every_reflowed_upload_row(self):
        board = self.board()
        bars = [board.total, *(row.bar for row in board.rows)]
        for bar in bars:
            bar.dynamic_ncols = None
            bar.ncols = 180
        board._redraw()
        for bar in bars:
            bar._rendered_width = 179
            bar.ncols = 95
        stream = board.stream
        stream.seek(0)
        stream.truncate()
        board._redraw()
        # Three bars plus separator each reflow to two physical rows.
        self.assertEqual(stream.getvalue().count("\x1b[2K"), 8)
        self.assertNotIn("\x1b[2J", stream.getvalue())
        self.assertNotIn("\x1b[J", stream.getvalue())
        for bar in bars:
            self.assertLess(len(str(bar)), 95)

    def test_disabled_output_stays_plain_and_accounts_locally(self):
        for stream in (io.StringIO(), TtyBuffer()):
            with patch.dict("os.environ", TERM="dumb"):
                board = self.board(stream)
            row = board.row(self.files[0], 0)
            row.begin()
            row.resume(40)
            row.advance(10)
            row.finish("complete")
            board.complete("a")
            board.close()
            self.assertIsNone(board.total)
            self.assertEqual(board.confirmed, {"a"})
            self.assertEqual(board.wire, 10)
            self.assertEqual(stream.getvalue(), "a: Complete\n")

    def test_transport_observer_counts_once_and_restores_body(self):
        tracker = Mock()
        board = self.board(tracker=tracker)
        row = board.row(self.files[0], 0)
        session = Session()
        self.addCleanup(session.close)
        body = io.BytesIO(b"x" * 100)
        request = Request("PUT", "https://example.org/a", data=body).prepare()
        session.send = Mock(side_effect=lambda req: req.body.read())
        original = session.send
        with watch_transfer(session, self.files[0], tracker, row):
            self.assertEqual(session.send(request), b"x" * 100)
        self.assertIs(session.send, original)
        self.assertIs(request.body, body)
        self.assertEqual(board.total.n, 100)
        self.assertEqual(board.wire, 100)
        tracker.begin.assert_called_once_with("a")
        tracker.advance.assert_called_once_with("a", 100)
        board.complete("a")
        tracker.complete.assert_not_called()

    def test_concurrent_updates_and_refreshes_do_not_deadlock(self):
        board = self.board()
        rows = [board.row(path, i) for i, path in enumerate(self.files)]

        def upload(row):
            row.begin()
            for _ in range(100):
                row.advance(1)
            board.complete(row.path.name)
            row.close()

        def refresh():
            for _ in range(100):
                with board.lock:
                    board.total.refresh()

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(upload, row) for row in rows]
            futures.append(pool.submit(refresh))
            for future in futures:
                future.result(timeout=5)
        self.assertEqual(board.total.n, 200)
        self.assertEqual(board.wire, 200)

    def test_optional_file_inventory_controls_total_creation(self):
        legacy = ProgressBoard(TtyBuffer())
        self.addCleanup(legacy.close)
        self.assertIsNone(legacy.total)
        board = ProgressBoard(TtyBuffer(), files=[])
        self.addCleanup(board.close)
        self.assertEqual(board.total.total, 0)

    def test_full_inventory_waits_and_completed_rows_keep_their_positions(
        self,
    ):
        board = self.board()
        self.assertEqual([row.path for row in board.rows], self.files)
        self.assertEqual(
            [row.bar.postfix for row in board.rows], ["waiting", "waiting"]
        )
        self.assertEqual(
            [row.bar.format_dict["elapsed"] for row in board.rows], [0, 0]
        )
        row = board.row(self.files[0], 1)
        row.begin()
        row.advance(100)
        board.complete("a")
        row.close()
        self.assertEqual(len(board.rows), 2)
        self.assertEqual(row.bar.postfix, "complete")
        self.assertEqual(board.rows[1].bar.postfix, "waiting")
        board.complete("b", "skipped")
        self.assertEqual(board.rows[1].bar.n, 100)
        self.assertEqual(board.rows[1].bar.postfix, "skipped")
        self.assertEqual([abs(r.bar.pos) for r in board.rows], [2, 3])
        board.close()
        final = (
            board.stream.getvalue().replace("\x1b[?25h", "").splitlines()[-4:]
        )
        self.assertIn("TOTAL", final[0])
        self.assertIn("complete", final[-2])
        self.assertIn("skipped", final[-1])


class TransientWarningTests(unittest.TestCase):
    def test_interactive_warning_is_replaced_by_transfer_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "track.flac"
            path.write_bytes(b"x" * 100)
            stream = TtyBuffer()
            with patch.dict("os.environ", TERM="xterm"):
                board = ProgressBoard(stream=stream, files=[path])
            try:
                row = board.row(path, 1)
                row.status("waiting for item")
                row.message("Multipart initiate: NoSuchBucket", transient=True)
                self.assertNotIn("NoSuchBucket", stream.getvalue())
                row.status("part 1/2")
                self.assertNotIn("waiting for item", str(row.bar))
                self.assertEqual(len(board.columns.bars), 2)
                self.assertIs(board.columns.bars[0], board.total)
            finally:
                board.close()

    def test_plain_output_retains_warning_for_redirected_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "track.flac"
            path.write_bytes(b"x")
            stream = io.StringIO()
            board = ProgressBoard(stream=stream, files=[path])
            try:
                row = board.row(path, 1)
                row.message("Retry details", transient=True)
            finally:
                board.close()
            self.assertIn("track.flac: Retry details", stream.getvalue())

    def test_first_transfer_status_uses_the_live_board(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "notes.txt"
            path.write_text("show")
            with patch.dict("os.environ", TERM="xterm"):
                board = ProgressBoard(stream=TtyBuffer(), files=[path])
            journal = Mock()
            journal.resume_state.return_value = None
            item = Mock(identifier="artist2026-11-07", exists=True, files=[])
            output = io.StringIO()
            with (
                patch.object(cli, "ProgressBoard", return_value=board),
                patch.object(cli, "corroborate_log", return_value=False),
                patch.object(cli, "upload_with_recovery", return_value={}),
                patch.object(board, "message", wraps=board.message) as notify,
                redirect_stdout(output),
            ):
                cli.upload_files(Mock(), item, [path], {}, journal, 0, 0)
            self.assertEqual(output.getvalue(), "")
            notify.assert_not_called()
            self.assertIn("notes.txt", board.stream.getvalue())
            self.assertIn("complete", board.stream.getvalue())
            self.assertTrue(board.closed)
            self.assertTrue(board.separator.disable)


class ProgressTests(unittest.TestCase):
    def test_resize_rebuilds_grid_before_tqdm_can_pad_to_old_width(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("long-band-name-" * 6 + ".flac")
            path.write_bytes(b"audio-data")
            stream = TtyBuffer()
            with patch.dict("os.environ", TERM="xterm"):
                row = ProgressBoard(stream).row(path, 0)
                try:
                    row.bar.dynamic_ncols = None
                    for width in (160, 80, 160, 80):
                        row.bar.ncols = width
                        stream.seek(0)
                        stream.truncate()
                        row.bar.refresh()
                        text = stream.getvalue()
                        self.assertIn("\x1b[J", text)
                        self.assertNotIn("\x1b[2J", text)
                        self.assertNotIn("\x1b[H", text)
                        plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
                        for line in plain.split("\r"):
                            self.assertLess(len(line), width)
                finally:
                    row.close()

    def test_transport_reads_count_bytes_and_cooperate_with_cancel(self):
        row = Mock()
        stop = Event()
        body = UploadBody(io.BytesIO(b"abcdef"), row, stop)
        self.assertEqual(body.read(4), b"abcd")
        self.assertEqual(body.read(), b"ef")
        self.assertEqual(sum(c.args[0] for c in row.advance.call_args_list), 6)
        stop.set()
        with self.assertRaises(UploadCancelled):
            body.read()

    def test_redirected_put_resets_progress_without_wrapping_twice(self):
        row = Mock()
        session = TransferSession(
            row, Event(), config={"s3": {"access": "test", "secret": "test"}}
        )
        self.addCleanup(session.close)
        request = requests.Request(
            "PUT",
            "https://s3.us.archive.org/item/file",
            data=io.BytesIO(b"data"),
        ).prepare()
        original = request.body
        calls = []

        def transport(active, prepared, **kwargs):
            calls.append(prepared.url)
            if len(calls) == 1:
                redirected = prepared.copy()
                redirected.url = "https://alternate.archive.org/item/file"
                return active.send(redirected)
            self.assertEqual(prepared.body.read(), b"data")
            return response()

        with patch("requests.sessions.Session.send", new=transport):
            session.send(request)
        self.assertIs(request.body, original)
        self.assertEqual(row.begin.call_count, 2)
        self.assertEqual(sum(c.args[0] for c in row.advance.call_args_list), 4)

    def test_bars_use_local_byte_speed_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio-data")
            stream = TtyBuffer()
            with patch.dict("os.environ", TERM="xterm"):
                board = ProgressBoard(stream)
                rows = [board.row(path, slot) for slot in (0, 1)]
                try:
                    self.assertEqual([abs(r.bar.pos) for r in rows], [0, 1])
                    rows[0].begin()
                    rows[0].advance(10)
                    self.assertEqual(rows[0].bar.n, 10)
                    self.assertEqual(
                        rows[0].bar.format_dict["uploaded"], "10.00"
                    )
                    self.assertIn(
                        "B/s", rows[0].bar.format_dict["upload_rate"]
                    )
                    self.assertIn("ack", rows[0].bar.postfix)
                    rows[0].begin()
                    self.assertEqual(rows[0].bar.n, 0)
                finally:
                    for row in rows:
                        row.close()
            self.assertIn("one.flac", stream.getvalue())

    def test_active_rows_sort_by_file_order_and_close_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio")
            with patch.dict("os.environ", TERM="xterm"):
                board = ProgressBoard(TtyBuffer())
                third = board.row(path, 3)
                first = board.row(path, 1)
                second = board.row(path, 2)
                try:
                    self.assertEqual(board.rows, [first, second, third])
                    self.assertEqual(
                        [abs(row.bar.pos) for row in board.rows], [0, 1, 2]
                    )
                    second.close()
                    fourth = board.row(path, 4)
                    self.assertEqual(board.rows, [first, third, fourth])
                    self.assertEqual(
                        [abs(row.bar.pos) for row in board.rows], [0, 1, 2]
                    )
                    fourth.close()
                finally:
                    first.close()
                    second.close()
                    third.close()
                self.assertEqual(board.rows, [])

    def test_long_names_keep_rates_visible_on_narrow_terminals(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ("band2026-01-01." * 9 + "s1t01.flac")
            path.write_bytes(b"audio-data")
            with patch.dict("os.environ", TERM="xterm"):
                row = ProgressBoard(TtyBuffer()).row(path, 1)
                try:
                    row.bar.dynamic_ncols = None
                    row.bar.ncols = 80
                    for state in ("checking", "", "verifying", "ack"):
                        row.status(state)
                        text = str(row.bar)
                        self.assertLessEqual(len(text), 80)
                        self.assertIn("B/s", text)
                        self.assertIn("s1t01.flac", text)
                        self.assertIn("…", text)
                finally:
                    row.close()

    def test_tty_finishing_does_not_append_duplicate_status_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio")
            stream = TtyBuffer()
            with patch.dict("os.environ", TERM="xterm"):
                row = ProgressBoard(stream).row(path, 1)
                try:
                    row.finish("complete")
                    self.assertEqual(row.bar.postfix, "complete")
                    self.assertNotIn("one.flac: Complete", stream.getvalue())
                    row.message("Warning: remote confirmation delayed")
                    self.assertIn(
                        "Warning: remote confirmation", stream.getvalue()
                    )
                finally:
                    row.close()

    def test_non_tty_finishing_retains_plain_status_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio")
            stream = io.StringIO()
            row = ProgressBoard(stream).row(path, 1)
            row.finish("skipped")
            row.close()
            self.assertEqual(stream.getvalue(), "one.flac: Skipped\n")

    def test_redirected_progress_contains_no_cursor_escape_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio")
            stream = io.StringIO()
            board = ProgressBoard(stream)
            row = board.row(path, 0)
            row.begin()
            row.advance(5)
            row.message("Complete")
            row.close()
            self.assertNotIn("\033", stream.getvalue())

    def test_cancelling_recovery_interrupts_a_long_wait_without_resend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.flac"
            path.write_bytes(b"audio")
            digest, size, stamp = cli.file_md5(path)
            cancel, waiting = Event(), Event()
            send = Mock(side_effect=requests.ReadTimeout("lost"))
            session = Mock()

            def notify(text, **kwargs):
                if "Waiting" in text:
                    waiting.set()

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    upload_with_recovery,
                    send,
                    session,
                    ID,
                    path,
                    digest,
                    size,
                    stamp,
                    Mock(),
                    RecoveryPolicy(delay=60),
                    notify=notify,
                    cancel=cancel,
                )
                self.assertTrue(waiting.wait(3))
                cancel.set()
                with self.assertRaises(UploadCancelled):
                    future.result(timeout=3)
            send.assert_called_once()
            session.get_metadata.assert_not_called()

    def test_concurrent_journal_records_are_complete_json_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = cli.Journal(Path(tmp) / "log", ID)
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [
                    pool.submit(journal.append, "test", index=i)
                    for i in range(80)
                ]
                for future in futures:
                    future.result(timeout=5)
            lines = [
                line for line in journal.path.read_text().splitlines() if line
            ]
            records = [json.loads(line) for line in lines]
            self.assertEqual(
                sorted(r["index"] for r in records), list(range(80))
            )


class CompactSizeTests(unittest.TestCase):
    def test_total_selects_one_decimal_unit_for_both_amounts(self):
        with OrderedProgress(
            total=1_670_000_000,
            file=io.StringIO(),
            disable=False,
        ) as bar:
            bar.n = 389_200_000
            values = bar.format_dict
            self.assertEqual(values["uploaded"].strip(), "0.39")
            self.assertEqual(values["expected"], "1.67 GB")
            self.assertEqual(len(values["uploaded"]), 4)

    def test_preparation_label_is_only_printed_without_a_bar(self):
        from lma_tools.upload import prepare

        for tty in (True, False):
            with (
                self.subTest(tty=tty),
                patch.object(prepare.sys.stderr, "isatty", return_value=tty),
                patch.dict("os.environ", {"TERM": "xterm"}),
                patch.object(prepare, "tqdm") as progress,
                redirect_stdout(io.StringIO()) as output,
            ):
                prepare._commit_progress("Backing up files", [])
            self.assertEqual(
                output.getvalue(), "" if tty else "Backing up files...\n"
            )
            self.assertEqual(progress.call_args.kwargs["disable"], not tty)
