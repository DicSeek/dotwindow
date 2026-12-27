"""Offline feeder for the unified service: exact fake lane, no Qt/network transport."""

from pathlib import Path

from windowbridge.responses_api import start


def native_start(token, scratch):
    root = Path(scratch)
    return start(
        0,
        token,
        native=True,
        lanes=("A",),
        resource_path=str(root / "resources.db"),
        files_path=str(root / "files.db"),
        scheduler_path=str(root / "scheduler.db"),
    )


def native_one(pending, answer, dispatches):
    from windowbridge.api.bridge import complete

    job = pending.get_for({"A": "fixture-gen"})
    if job is None:
        return False
    call, lane = job
    if (
        lane != "A"
        or call.native_lease.generation != "fixture-gen"
        or not pending.dispatch(call)
    ):
        raise RuntimeError("fixture failed to acquire the exact lane")
    call.route = (lane, call.native_lease.generation, call.native_lease.mid)
    dispatches.append(call.id)
    pending.sent(call)
    if not call.finish(200, complete(call, answer)):
        raise RuntimeError("fixture response not committed")
    pending.acknowledge(call)
    return True
