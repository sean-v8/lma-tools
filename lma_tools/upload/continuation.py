"""Finish accepted uploads after delayed assembly, without resending data."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from internetarchive import ArchiveSession

from .audit import audit_upload, inventory
from .dashboard import ShowProgress, state_directory
from .derivation import queue_final_derive
from .recovery import remote_state, retryable


class Continuation:
    def __init__(self, identifier, files, metadata, deletions, journal):
        self.files = list(files)
        self.payload = dict(
            identifier=identifier,
            files=[str(p.resolve()) for p in self.files],
            inventory=inventory(self.files),
            metadata=metadata,
            deletions=deletions,
            journal=str(journal.path) if journal.enabled else None,
        )
        self.path = None
        self.lock = None

    def ready(self):
        """Persist only after every selected upload has been accepted."""
        directory = state_directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / ("pending-" + uuid4().hex + ".pending")
        self.lock = claim(self.path)
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.payload, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def close(self, completed=False):
        if completed and self.path:
            self.path.unlink(missing_ok=True)
        if self.lock:
            self.lock.close()
            self.lock = None


def claim(path):
    lock = path.with_suffix(".lock").open("a")
    try:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        lock.close()
        raise
    return lock


def resume_pending():
    """Start isolated finishers; locks prevent concurrent finalization."""
    for path in state_directory().glob("pending-*.pending"):
        try:
            with claim(path):
                pass
        except BlockingIOError:
            continue
        subprocess.Popen(
            [sys.executable, "-B", "-m", __name__, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def finish(path):
    from .cli import Journal, show_lock
    from .remote import delete_originals

    try:
        lock = claim(path)
    except BlockingIOError:
        return
    tracker = None
    journal = None
    with lock:
        if not path.exists():
            return
        try:
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("Continuation must be a private owned file")
            payload = json.loads(path.read_text())
            files = [Path(p) for p in payload["files"]]
            with show_lock(files[0].parent), ArchiveSession() as session:
                if not session.access_key or not session.secret_key:
                    return
                identifier = payload["identifier"]
                journal = Journal(
                    Path(payload["journal"]) if payload["journal"] else None,
                    identifier,
                    enabled=bool(payload["journal"]),
                )
                tracker = ShowProgress(identifier, files, "assembly recovery")
                for file in files:
                    tracker.resume(file.name, file.stat().st_size)
                tracker.status("assembling")
                pending = dict(payload["inventory"])
                if inventory(files) != pending:
                    raise ValueError("Local files changed; review again")
                journal.append("assembly_monitor_resumed")
                while pending:
                    for name, expected in list(pending.items()):
                        try:
                            state, _ = remote_state(
                                session,
                                identifier,
                                name,
                                expected["md5"],
                                expected["size"],
                                force=True,
                            )
                        except Exception as error:
                            if not retryable(error):
                                raise
                            continue
                        if state == "match":
                            state = (
                                journal.resume_state(name)
                                if journal.enabled
                                else None
                            )
                            if state and state.get("signature") == {
                                "identifier": identifier,
                                "name": name,
                                **expected,
                            }:
                                journal.clear_resume(name, state["upload_id"])
                            del pending[name]
                            tracker.complete(name)
                    if pending:
                        time.sleep(60)
                if inventory(files) != payload["inventory"]:
                    raise ValueError("Local files changed; review again")
                if payload["deletions"]:
                    delete_originals(
                        session, identifier, payload["deletions"], journal
                    )
                result = audit_upload(
                    session,
                    identifier,
                    files,
                    payload["metadata"],
                    wait_forever=True,
                )
                journal.append("audit_ok", **result)
                queue_final_derive(session, identifier, journal)
                journal.append("run_ok")
                path.unlink(missing_ok=True)
                tracker.close("deriving")
                tracker = None
        except BlockingIOError:
            return
        except Exception as error:
            if str(error) == (
                "Another lma process has this output directory locked."
            ):
                return
            if journal:
                journal.append(
                    "assembly_monitor_failed",
                    error=type(error).__name__,
                    message=str(error)[:2000],
                )
            # Leave the request available for inspection and manual review.
            path.rename(path.with_suffix(".blocked"))
        finally:
            if tracker:
                tracker.close("audit failed")


if __name__ == "__main__":
    finish(Path(sys.argv[1]))
