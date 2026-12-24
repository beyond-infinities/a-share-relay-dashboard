"""Process reservations shared by background jobs and the history connection factory."""

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import threading


_guard = threading.Lock()
_owners: dict[Path, int] = {}


def _lock(handle, *, probe=False):
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBRLCK if probe else msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        mode = fcntl.LOCK_SH if probe else fcntl.LOCK_EX
        fcntl.flock(handle, mode | fcntl.LOCK_NB)


def _release(path: Path, handle) -> None:
    with _guard:
        _owners.pop(path, None)
        handle.close()


def reserve_stores(*paths: Path | str) -> ExitStack:
    """Acquire in path order. Submission and finalization may run on different threads."""
    with ExitStack() as locks:
        for path in sorted({Path(p).resolve() for p in paths}):
            path.parent.mkdir(parents=True, exist_ok=True)
            with _guard:
                handle = path.with_name(path.name + ".sync.lock").open("a+b")
                try:
                    _lock(handle)
                except BaseException:
                    handle.close()
                    raise
                _owners[path] = os.getpid()
                locks.callback(_release, path, handle)
        return locks.pop_all()


def reserved_here(path: Path) -> bool:
    with _guard:
        return _owners.get(path.resolve()) == os.getpid()


def reserved_elsewhere(path: Path) -> bool:
    """Probe only an existing carrier. A leftover file does not imply a running job."""
    path = path.resolve()
    with _guard:
        if _owners.get(path) == os.getpid():
            return False
        try:
            handle = path.with_name(path.name + ".sync.lock").open("rb")
        except FileNotFoundError:
            return False
        with handle:
            try:
                _lock(handle, probe=True)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) == 33:
                    return True
                raise
            return False
