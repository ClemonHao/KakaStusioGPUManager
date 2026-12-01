"""Advisory process lock shared by Windows and POSIX launchers/configuration writes."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import time


@contextmanager
def exclusive_lock(path, timeout=15):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as stream:
        if os.name=='nt':
            import msvcrt
            if stream.seek(0,os.SEEK_END)==0:
                stream.write(b'0');stream.flush()
            deadline=time.monotonic()+timeout
            while True:
                try:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):raise
                    if time.monotonic()>=deadline:raise BlockingIOError('Another process holds this lock') from error
                    time.sleep(.1)
            try:yield
            finally:
                stream.seek(0);msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            deadline=time.monotonic()+timeout
            while True:
                try:
                    fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:raise
                    time.sleep(.1)
            try:yield
            finally:fcntl.flock(stream.fileno(),fcntl.LOCK_UN)
