"""Read-only transfer summaries and post-upload checksum verification."""

import html
import time
from itertools import count

from .recovery import RemoteConflict, remote_state


def inventory(files):
    from .cli import file_md5

    return {
        path.name: {"md5": digest, "size": size}
        for path in files
        for digest, size, _ in [file_md5(path)]
    }


def transfer_summary(item, files, force=False):
    """Describe known metadata evidence without authorizing replacement."""
    remote = {entry["name"]: entry for entry in item.files}
    groups = {name: [] for name in ("upload", "skip", "replace", "check")}
    for name, local in inventory(files).items():
        entry = remote.get(name)
        if entry is None:
            action = "upload"
        elif not entry.get("md5") or entry.get("size") is None:
            action = "check"
        elif (
            str(entry["md5"]).lower() == local["md5"]
            and str(entry["size"]) == str(local["size"])
            and not force
        ):
            action = "skip"
        else:
            action = "replace"
        groups[action].append(name)
    for action, names in groups.items():
        print(f"  {action}: {len(names)}")
        if action != "skip":
            for name in names:
                print(f"    {name}")
    return groups


def equivalent(key, expected, actual):
    values = actual if isinstance(actual, list) else [actual]
    if key == "collection":
        required = expected if isinstance(expected, list) else [expected]
        return all(value in values for value in required)
    if key == "description":
        return any(
            isinstance(value, str)
            and html.unescape(value).replace("\r\n", "\n") == expected
            for value in values
        )
    if key == "date":
        return any(str(value).split("T")[0] == expected for value in values)
    return expected in values


def audit_upload(
    session, identifier, files, metadata, attempts=8, *, wait_forever=False
):
    """Never equate HTTP acceptance or a task submission with verification."""
    expected = inventory(files)
    pending = dict(expected)
    fields = dict(metadata)
    deadline = time.monotonic() + 120
    announced = False
    errors = []
    stamps = {
        path: (path.stat().st_size, path.stat().st_mtime_ns) for path in files
    }
    for attempt in count():
        if wait_forever:
            for path, stamp in stamps.items():
                if (path.stat().st_size, path.stat().st_mtime_ns) != stamp:
                    raise ValueError("Local files changed during audit.")
        errors = []
        data = session.get_metadata(
            identifier, request_kwargs={"timeout": (15, 30)}
        )
        remote = data.get("metadata", {})
        for key, value in list(fields.items()):
            if not equivalent(key, value, remote.get(key)):
                errors.append(f"metadata: {key}")
            else:
                del fields[key]
        entries = {e["name"]: e for e in data.get("files", [])}
        for name, local in list(pending.items()):
            try:
                state, _ = remote_state(
                    session, identifier, name, local["md5"], local["size"]
                )
            except RemoteConflict:
                # Accepted replacements may still expose the old checksum.
                state = "different"
            if state != "match":
                entry = entries.get(name, {})
                errors.append(
                    f"file: {name} ({state}); "
                    f"expected MD5 {local['md5']}, "
                    f"size {local['size']}; "
                    f"remote metadata MD5 {entry.get('md5', 'unknown')}, "
                    f"size {entry.get('size', 'unknown')}"
                )
            else:
                del pending[name]
        if not errors:
            return {"files": len(expected), "fields": len(metadata)}
        remaining = deadline - time.monotonic()
        if not wait_forever and (attempt + 1 >= attempts or remaining <= 0):
            break
        if not announced:
            print("Waiting for remote checksums...", flush=True)
            announced = True
        delay = min(2 * 2 ** min(attempt, 5), 60)
        time.sleep(delay if wait_forever else min(delay, 30, remaining))
    raise ValueError("Post-upload audit not verified: " + "; ".join(errors))


def task_status(session, identifier):
    """Query active derive tasks; completed transfers remain verified."""
    summary = session.get_tasks_summary(
        identifier,
        params={"cmd": "derive.php"},
        request_kwargs={"timeout": (5, 10)},
    )
    if not isinstance(summary, dict) or (
        summary.get("success") is False
        or isinstance(summary.get("error"), str)
    ):
        raise ValueError("Archive task status unavailable")
    if any(summary.get(key, 0) for key in ("error", "paused")):
        return "derive failed"
    if any(summary.get(key, 0) for key in ("queued", "running")):
        return "deriving"
    return "verified"
