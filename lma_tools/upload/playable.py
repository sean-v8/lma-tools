"""Observe streaming results without treating old replacements as fresh."""

import time

from internetarchive import ArchiveSession
from requests import RequestException

from .audit import task_status


def signature(entry):
    return tuple(str(entry.get(key, "")) for key in ("md5", "size", "mtime"))


def streaming_plan(files, entries, expected):
    remote = {entry["name"]: entry for entry in entries}
    plan = {}
    for path in files:
        if path.suffix.lower() != ".flac":
            continue
        name = path.with_suffix(".mp3").name
        source = remote.get(path.name, {})
        local = expected[path.name]
        changed = str(source.get("md5", "")).lower() != local["md5"] or str(
            source.get("size")
        ) != str(local["size"])
        plan[name] = dict(
            changed=changed,
            before=signature(remote[name]) if name in remote else None,
        )
    return plan


def streaming_states(plan, entries):
    remote = {entry["name"]: entry for entry in entries}
    states = {}
    for name, previous in plan.items():
        entry = remote.get(name, {})
        try:
            complete = int(entry.get("size", 0)) > 0 and bool(entry.get("md5"))
        except (ValueError, TypeError):
            complete = False
        if not complete:
            state = "deriving"
        elif (
            previous["changed"]
            and previous["before"] is not None
            and signature(entry) == previous["before"]
        ):
            state = "awaiting refresh"
        else:
            state = "playable"
        states[name] = state
    return states


def watch_streaming(identifier, plan, *, interval=60):
    """Print transitions only; closing the view never affects server work."""
    if not plan:
        return
    print(
        "Monitoring streaming derivatives (Ctrl-C closes this view).",
        flush=True,
    )
    previous = {}
    previous_task = None
    observed_running = False
    idle_polls = 0
    try:
        with ArchiveSession() as session:
            while True:
                try:
                    data = session.get_metadata(
                        identifier, request_kwargs={"timeout": (15, 30)}
                    )
                    entries = data.get("files")
                    if not isinstance(entries, list):
                        raise ValueError("File inventory unavailable")
                    states = streaming_states(plan, entries)
                    task = task_status(session, identifier)
                except (RequestException, ValueError, KeyError, TypeError):
                    if previous_task != "unavailable":
                        print(
                            "Derive status unavailable; retrying.", flush=True
                        )
                    previous_task = "unavailable"
                    time.sleep(interval)
                    continue
                for name, state in states.items():
                    if previous.get(name) != state:
                        print(f"{name}: {state}", flush=True)
                count = sum(state == "playable" for state in states.values())
                if states != previous or task != previous_task:
                    print(f"{count}/{len(plan)} playable; {task}.", flush=True)
                previous = states
                previous_task = task
                observed_running |= task == "deriving"
                idle_polls = idle_polls + 1 if task == "verified" else 0
                if task == "verified" and (
                    observed_running or idle_polls >= 3
                ):
                    if count != len(plan):
                        print(
                            "Derive finished; some streaming results remain "
                            "unconfirmed. Inspect the item.",
                            flush=True,
                        )
                    return
                time.sleep(interval)
    except KeyboardInterrupt:
        print("Stopped monitoring; Archive derivation continues.", flush=True)


if __name__ == "__main__":
    raise SystemExit("Streaming monitoring is started by the upload worker.")
