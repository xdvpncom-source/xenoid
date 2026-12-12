from __future__ import annotations

import fcntl
import os
import stat
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, Optional

from .config import InstanceError


EXPECTED_INSTANCE_ID_ENV = "XENOID_EXPECT_INSTANCE_ID"
OPERATION_LOCK_TIMEOUT_ENV = "XENOID_OPERATION_LOCK_TIMEOUT"

_HELD_INSTANCE_IDS: ContextVar[frozenset[str]] = ContextVar(
    "xenoid_held_instance_ids",
    default=frozenset(),
)


@contextmanager
def instance_operation_lock(
    state_root: Path,
    *,
    timeout_seconds: Optional[float] = None,
) -> Iterator[None]:
    """Serialize lifecycle/state mutation for one immutable instance.

    A `None` timeout is the trusted-local blocking behavior. Network workers use
    zero so a busy instance cannot consume a global request slot while queued.
    """

    root = Path(state_root)
    instance_id = root.name
    if instance_id in _HELD_INSTANCE_IDS.get():
        yield
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "operation.lock"
    flags = os.O_CREAT | os.O_RDWR
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise InstanceError("instance_busy", "instance operation lock unavailable") from exc
    locked = False
    held_token = None
    descriptor_token = None
    operation_lease = None
    try:
        os.fchmod(descriptor, 0o600)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise InstanceError("instance_busy", "instance operation lock invalid")
        if timeout_seconds is None:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            locked = True
        else:
            deadline = time.monotonic() + max(0.0, timeout_seconds)
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise InstanceError("instance_busy", "instance operation in progress") from exc
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        held = _HELD_INSTANCE_IDS.get()
        held_token = _HELD_INSTANCE_IDS.set(held | {instance_id})
        operation_lease = {"descriptor": descriptor, "path": path.absolute(), "active": True,
                           "owner_pid": os.getpid(),
                           "identity": (info.st_dev, info.st_ino, info.st_mode, info.st_uid,
                                        info.st_gid, info.st_nlink)}
        descriptor_token = _HELD_OPERATION_DESCRIPTORS.set(
            {**_HELD_OPERATION_DESCRIPTORS.get(), instance_id: operation_lease}
        )
        yield
    finally:
        if operation_lease is not None:
            operation_lease["active"] = False
        if descriptor_token is not None:
            _HELD_OPERATION_DESCRIPTORS.reset(descriptor_token)
        if held_token is not None:
            _HELD_INSTANCE_IDS.reset(held_token)
        if locked:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def operation_lock_is_held(instance_id: str) -> bool:
    return (
        isinstance(instance_id, str)
        and bool(instance_id)
        and instance_id in _HELD_INSTANCE_IDS.get()
    )


# Context copies share each small active lease record, so a stale copied context
# cannot export a closed descriptor after the owning context has exited.
_HELD_OPERATION_DESCRIPTORS: ContextVar[dict] = ContextVar(
    "xenoid_held_operation_descriptors", default={}
)


def export_operation_lock(instance_id: str) -> tuple[int, dict]:
    """Duplicate the actually held original EX; caller owns and must close dup.

    pass_fds transfers the same open-file description. Abrupt parent death
    closes its copy and the child retains EX. Normal original LOCK_UN still
    unlocks every duplicate: callers must reap children before leaving scope.
    No reacquisition, scan or change to original lock/reentrancy is performed.
    """
    if not operation_lock_is_held(instance_id):
        raise InstanceError("instance_busy", "instance operation lock is not held")
    lease = _HELD_OPERATION_DESCRIPTORS.get().get(instance_id)
    if (not isinstance(lease, dict) or lease.get("active") is not True
            or lease.get("owner_pid") != os.getpid()):
        raise InstanceError("instance_busy", "instance operation descriptor unavailable")
    descriptor = lease["descriptor"]
    path = lease["path"]
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid,
                info.st_gid, info.st_nlink)
    def full(info):
        return identity(info) + (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    before = os.fstat(descriptor)
    if (path.resolve(strict=True) != path or identity(before) != lease["identity"]
            or not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
            or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1
            or not 0 <= before.st_size <= 1024 or full(path.lstat()) != full(before)):
        raise InstanceError("instance_busy", "instance operation descriptor invalid")
    duplicate = os.dup(descriptor)
    try:
        if (lease.get("active") is not True or full(os.fstat(duplicate)) != full(before)
                or full(os.fstat(descriptor)) != full(before)
                or full(path.lstat()) != full(before)):
            raise InstanceError("instance_busy", "instance operation descriptor changed")
        return duplicate, {"path": str(path), "device": before.st_dev,
                           "inode": before.st_ino, "mode": before.st_mode,
                           "uid": before.st_uid, "gid": before.st_gid,
                           "nlink": before.st_nlink, "size": before.st_size,
                           "mtime_ns": before.st_mtime_ns, "ctime_ns": before.st_ctime_ns}
    except BaseException:
        os.close(duplicate)
        raise
