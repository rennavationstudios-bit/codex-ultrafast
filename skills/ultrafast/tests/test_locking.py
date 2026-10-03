import multiprocessing
import os
import pathlib
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
from locking import FileLock, LockUnavailable


def hold(path, ready):
    lock = FileLock(path).acquire()
    ready.set()
    time.sleep(30)
    lock.release()


class LockingTests(unittest.TestCase):
    def test_orphan_lockfile_does_not_block_and_process_exit_releases_byte_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(pathlib.Path(directory) / 'state.lock')
            pathlib.Path(path).write_bytes(b'\0')  # an orphan filename is harmless
            lock = FileLock(path).acquire(); lock.release()
            ready = multiprocessing.Event()
            proc = multiprocessing.Process(target=hold, args=(path, ready)); proc.start()
            self.assertTrue(ready.wait(5))
            with self.assertRaises(LockUnavailable): FileLock(path).acquire()
            proc.terminate(); proc.join(10)
            self.assertFalse(proc.is_alive())
            lock = FileLock(path).acquire(); lock.release()


if __name__ == '__main__':
    unittest.main()
