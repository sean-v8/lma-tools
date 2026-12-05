"""Private per-run progress snapshots and a read-only tmux dashboard."""

import argparse
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path
from threading import Event, RLock, Thread
from uuid import uuid4

from tqdm import tqdm

from .progress import OrderedProgress, SharedColumns, TransferRate
from .tasks import TaskMonitor, saved_completion

LIVE = {"checking", "uploading", "assembling", "deriving"}


class DashboardJobs:
    """Retain observed runs for this view, without restoring old history."""

    def __init__(self, opened=None):
        self.opened = time.time() if opened is None else opened
        self.jobs = {}
        self.samples = {}
        self.latest = {}

    def update(self, jobs, now=None):
        now = time.time() if now is None else now
        for job in jobs:
            key = job["started"]
            if (
                key not in self.jobs
                and job["status"] not in LIVE | {"stale", "derive failed"}
                and job["heartbeat"] < self.opened
            ):
                continue
            identifier = job["identifier"]
            if key < self.latest.get(identifier, key):
                continue
            self.latest[identifier] = key
            for previous, retained in list(self.jobs.items()):
                if retained["identifier"] == identifier and previous != key:
                    del self.jobs[previous]
                    self.samples.pop(previous, None)
            job = dict(job)
            heartbeat, rate = self.samples.get(
                key, (job["heartbeat"], job["rate"])
            )
            if job["heartbeat"] > heartbeat:
                weight = -math.expm1(-(job["heartbeat"] - heartbeat) / 30)
                rate += weight * (job["rate"] - rate)
            self.samples[key] = job["heartbeat"], rate
            job["rate"] = (
                job["rate"]
                if job.get("transfer_finished") or job.get("rate_sampled")
                else rate
                if job["status"] in LIVE
                else 0
            )
            self.jobs[key] = job
        for job in self.jobs.values():
            if (
                job["status"] in {"checking", "uploading"}
                and now - job["heartbeat"] > 10
            ):
                job.update(status="stale", rate=0)
        return sorted(self.jobs.values(), key=lambda job: job["started"])


def total_progress(jobs):
    """Sum current work and retained successes, excluding stopped attempts."""
    included = [
        job
        for job in jobs
        if job["status"] in LIVE | {"done", "verified", "derive failed"}
    ]
    total = {
        key: sum(job[key] for job in included)
        for key in ("total", "sent", "confirmed", "completed", "files")
    }
    running = sum(job["status"] in LIVE for job in included)
    transferring = any(
        job["status"] in {"checking", "uploading"}
        and not job.get("transfer_finished")
        for job in included
    )
    total.update(
        started="total",
        identifier="TOTAL",
        elapsed=elapsed_time(included),
        rate=sum(
            job["rate"]
            for job in included
            if (
                job["status"] in {"checking", "uploading"}
                and not job.get("transfer_finished")
                if transferring
                else job["status"] in LIVE or job.get("transfer_finished")
            )
        ),
        status=f"{running} running"
        if running
        else "derive failed"
        if any(job["status"] == "derive failed" for job in included)
        else "done"
        if included
        else "idle",
    )
    return total


def elapsed_time(jobs, now=None):
    """Current-run wall time, frozen when work stops or loses its heartbeat."""
    if not jobs:
        return 0
    now = time.time() if now is None else now
    end = (
        now
        if any(job["status"] in LIVE for job in jobs)
        else max(job["heartbeat"] for job in jobs)
    )
    return max(0, end - min(job["started"] for job in jobs))


def status_text(job, counter_width=0):
    """Normal transfers need no status label beside their moving bar."""
    counter = f"{job['completed']}/{job['files']}"
    text = f"{counter:>{counter_width}} completed"
    state = job["status"]
    if state == "uploading":
        return text
    return text + ", " + {"checking": "check"}.get(state, state)


def state_directory():
    if directory := os.environ.get("LMA_UPLOAD_STATE_DIR"):
        return Path(directory).expanduser().resolve()
    base = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state"))
    return base.expanduser().resolve() / "lma-tools/uploads"


class ShowProgress:
    def __init__(self, identifier, files, session, directory=None):
        self.directory = directory or state_directory()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.directory / (uuid4().hex + ".json")
        self.sizes = {p.name: p.stat().st_size for p in files}
        self.flacs = {
            name for name in self.sizes if name.lower().endswith(".flac")
        }
        self.confirmed = set()
        self.active = {}
        self.partial = {}
        self.wire = 0
        self.rate = TransferRate()
        self.transfer_started = None
        self.last_transfer = None
        self.lock = RLock()
        self.stop = Event()
        self.data = {
            "identifier": identifier,
            "session": session,
            "pid": os.getpid(),
            "started": time.time(),
            "total": sum(self.sizes.values()),
            "files": len(self.flacs),
            "status": "checking",
        }
        self.previous = (time.monotonic(), 0)
        self.publish()
        self.thread = Thread(target=self._watch, daemon=True)
        self.thread.start()

    def _watch(self):
        while not self.stop.wait(1):
            self.publish()

    def publish(self):
        with self.lock:
            now = time.monotonic()
            rate = self.rate.sample(self.wire, now)
            if self.data["status"] not in (
                "checking",
                "uploading",
                "deriving",
            ):
                rate = 0
            self.previous = now, self.wire
            confirmed = sum(self.sizes[n] for n in self.confirmed)
            sent = sum(
                min(self.sizes[n], size)
                for n, size in self.active.items()
                if n not in self.confirmed
            )
            finished = confirmed + sent >= self.data["total"]
            if finished:
                duration = (
                    self.last_transfer - self.transfer_started
                    if self.last_transfer is not None
                    else 0
                )
                rate = self.wire / max(duration, 0.001)
            self.data.update(
                transfer_finished=finished,
                rate_sampled=True,
                heartbeat=time.time(),
                confirmed=confirmed,
                sent=confirmed + sent,
                completed=len(self.confirmed & self.flacs),
                rate=rate,
            )
            temp = self.path.with_suffix(".tmp")
            try:
                with temp.open("w", encoding="utf-8") as handle:
                    os.chmod(temp, 0o600)
                    json.dump(self.data, handle)
                os.replace(temp, self.path)
            except OSError:
                # Dashboard trouble must never stop an upload.
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def current_rate(self):
        with self.lock:
            return self.rate.sample(self.wire, time.monotonic())

    def begin(self, name):
        with self.lock:
            self.active[name] = 0
            if self.transfer_started is None:
                self.transfer_started = time.monotonic()
                self.rate.sample(self.wire, self.transfer_started)
            self.data["status"] = "uploading"

    def advance(self, name, size):
        with self.lock:
            self.active[name] = self.active.get(name, 0) + size
            self.wire += size
            if size > 0:
                self.last_transfer = time.monotonic()
                if self.transfer_started is None:
                    self.transfer_started = self.last_transfer

    def resume(self, name, offset):
        with self.lock:
            self.active[name] = offset
            if offset < self.sizes[name] and self.transfer_started is None:
                self.transfer_started = time.monotonic()
                self.rate.sample(self.wire, self.transfer_started)
            self.partial[name] = offset
            self.data["status"] = "uploading"

    def complete(self, name):
        with self.lock:
            self.confirmed.add(name)
            self.active.pop(name, None)
            self.partial.pop(name, None)

    def status(self, value):
        with self.lock:
            self.data["status"] = value

    def close(self, status):
        self.stop.set()
        self.thread.join()
        with self.lock:
            self.data["status"] = status
            self.active = dict(self.partial)
        self.publish()


def read_jobs(directory, now=None):
    now = time.time() if now is None else now
    jobs = []
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            numeric = (
                "heartbeat",
                "started",
                "total",
                "sent",
                "confirmed",
                "completed",
                "files",
                "rate",
            )
            if not isinstance(data, dict) or not all(
                isinstance(data.get(key), (int, float)) for key in numeric
            ):
                continue
            if not all(
                isinstance(data.get(key), str)
                for key in ("identifier", "status")
            ):
                continue
            data["_state_path"] = str(path)
            if data["status"] in {
                "verified",
                "deriving",
                "derive failed",
            } and (completion := saved_completion(data, include_failed=True)):
                data["status"] = completion["status"]
                data["heartbeat"] = max(
                    data["heartbeat"], completion["finished"]
                )
                data["_task_complete"] = completion["status"] == "verified"
            if (
                data["status"]
                not in {"assembling", "deriving", "derive failed"}
                and now - data["heartbeat"] > 86400
            ):
                path.unlink(missing_ok=True)
                path.with_suffix(".done").unlink(missing_ok=True)
                continue
            if data["status"] in ("checking", "uploading"):
                if now - data["heartbeat"] > 10:
                    data["status"] = "stale"
                    data["rate"] = 0
            jobs.append(data)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(jobs, key=lambda job: job["started"])


def terminal_dimensions(stream):
    try:
        return os.get_terminal_size(stream.fileno())
    except (OSError, ValueError):
        return shutil.get_terminal_size()


def dashboard(directory):
    bars = {}
    separator = OrderedProgress(
        total=1, position=1, leave=False, delay=1, bar_format="{desc}"
    )
    separator.delay = 0
    columns = SharedColumns()
    history = DashboardJobs()
    monitor = TaskMonitor()
    previous_dimensions = None
    if not sys.stderr.isatty():
        raise ValueError("The upload dashboard needs a terminal.")
    sys.stderr.write("\x1b[?25l")
    try:
        while True:
            jobs = history.update(monitor.update(read_jobs(directory)))
            jobs = [total_progress(jobs), *jobs]
            counter_width = max(
                len(f"{job['completed']}/{job['files']}") for job in jobs
            )
            with tqdm.get_lock():
                dimensions = terminal_dimensions(sys.stderr)
                resized = previous_dimensions not in (None, dimensions)
                previous_dimensions = dimensions
                if resized:
                    # This dedicated view owns its pane; reset reflowed rows.
                    sys.stderr.write("\x1b[2J\x1b[H")
                    sys.stderr.flush()
                    columns.terminal_width = None
                    for bar in bars.values():
                        bar.sp = bar.status_printer(bar.fp)
                        bar._rendered_width = 0
                        bar.ncols, bar.nrows = dimensions
                    separator.sp = separator.status_printer(separator.fp)
                    separator.ncols, separator.nrows = dimensions
                else:
                    for bar in bars.values():
                        bar.clear()
                    separator.sp = separator.status_printer(separator.fp)
                    separator.clear()
                present = {job["started"] for job in jobs}
                for key in list(bars):
                    if key not in present:
                        bars.pop(key).close()
                for index, job in enumerate(jobs):
                    position = index if index == 0 else index + 1
                    key = job["started"]
                    if key not in bars:
                        bars[key] = OrderedProgress(
                            total=job["total"],
                            desc=job["identifier"],
                            position=position,
                            leave=False,
                            delay=1,
                            dynamic_ncols=True,
                            unit="B",
                            miniters=1,
                            bar_format=(
                                "{desc} {percentage:3.0f}%|{bar}| "
                                "{uploaded}/{expected} "
                                "[{upload_rate}{postfix}]"
                            ),
                        )
                        bars[key].delay = 0
                    bar = bars[key]
                    bar.total = job["total"]
                    bar.pos = -position
                    bar.n = job["sent"]
                    bar._display_elapsed = (
                        job["elapsed"]
                        if "elapsed" in job
                        else elapsed_time([job])
                    )
                    bar._ema_dn = lambda value=job["rate"]: value
                    bar._ema_dt = lambda: 1
                    bar.set_postfix_str(
                        status_text(job, counter_width),
                        refresh=False,
                    )
                columns.prepare([bars[job["started"]] for job in jobs])
                separator.display(
                    msg="-" * max(1, columns.terminal_width - 1), pos=1
                )
                for job in jobs:
                    bars[job["started"]].refresh()
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        monitor.close()
        separator.close()
        for bar in bars.values():
            bar.close()
        sys.stderr.write("\x1b[?25h")
        sys.stderr.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=state_directory())
    args = parser.parse_args()
    print("Upload dashboard — Ctrl-b d detaches; Ctrl-C closes this view.")
    sys.stdout.flush()
    dashboard(args.state_dir)


if __name__ == "__main__":
    main()
