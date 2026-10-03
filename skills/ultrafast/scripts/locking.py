"""Small cross-platform advisory process lock for a session state file."""

from __future__ import annotations

import os


class LockUnavailable(RuntimeError):
    pass


class FileLock:
    """An OS-owned one-byte lock. Presence of its file is never ownership."""

    def __init__(self, path):
        self.path = os.fspath(path)
        self.stream = None

    def acquire(self, blocking=False):
        self.stream = open(self.path, "a+b")
        self.stream.seek(0)
        self.stream.write(b"\0")
        self.stream.flush()
        try:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except (OSError, BlockingIOError):
            self.stream.close()
            self.stream = None
            raise LockUnavailable("lock is owned by another process") from None
        return self

    def release(self):
        if self.stream is None:
            return
        try:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()
