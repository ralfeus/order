''' Durable copy of the application log in daily files.

With ``OM_LOG_DIR`` set, every record the root logger emits is also appended to
``app-YYYY-MM-DD.log`` (UTC day) in that directory, in the console format.

Several processes (gunicorn workers, celery) write the same file: each opens it
with O_APPEND and writes every record in a single ``os.write`` call, so lines
are never interleaved. A file is never renamed or compressed by the handler:
``maintain_log_files`` (a daily job) gzips days before yesterday and deletes
files past retention, under a lock so only one process does it.
'''
from __future__ import annotations

import fcntl
import gzip
import logging
import os
import re
import shutil
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# Logs may hold personal data: not readable by others.
_MODE = 0o640
_NAME = re.compile(r'^app-(\d{4}-\d{2}-\d{2})\.log(\.gz)?$')
_LOCK = '.maintenance.lock'


def _now() -> float:
    return time.time()


def _today() -> str:
    return datetime.fromtimestamp(_now(), timezone.utc).strftime('%Y-%m-%d')


class UtcIsoFormatter(logging.Formatter):
    ''' ``%(asctime)s`` as ISO 8601 UTC with milliseconds: 2026-11-26T14:03:11.275Z '''
    converter = time.gmtime

    def formatTime(self, record, datefmt=None):
        return time.strftime('%Y-%m-%dT%H:%M:%S', self.converter(record.created)) \
            + f'.{int(record.msecs):03d}Z'


class DailyFileHandler(logging.Handler):
    ''' Appends records to one file per UTC day.

    Raises OSError on creation if the directory cannot be written, so a
    misconfigured OM_LOG_DIR stops the application at startup. A write failing
    later (disk full) is reported on stderr and never fails the caller.
    '''

    def __init__(self, directory: str) -> None:
        super().__init__()
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._fd: Optional[int] = None
        self._day: Optional[str] = None
        self._roll(_today())

    def _roll(self, day: str) -> None:
        fd = os.open(self.directory / f'app-{day}.log',
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, _MODE)
        if self._fd is not None:
            os.close(self._fd)
        self._fd, self._day = fd, day

    def emit(self, record: logging.LogRecord) -> None:
        if self._fd is None:
            return  # closed
        try:
            day = _today()
            if day != self._day:
                self._roll(day)
            os.write(self._fd, (self.format(record) + '\n').encode('utf-8'))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self.lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
                self._day = None
        super().close()


def configure_log_file(directory: str, logger: Optional[logging.Logger] = None,
                       formatter: Optional[logging.Formatter] = None) -> None:
    ''' Write ``logger``'s records (root by default) to daily files in
    ``directory`` too; empty disables. Idempotent. '''
    logger = logger or logging.getLogger()
    for handler in list(logger.handlers):
        if isinstance(handler, DailyFileHandler):
            logger.removeHandler(handler)
            handler.close()
    if not directory:
        logger.warning('OM_LOG_DIR is empty: no durable log copy will be written')
        return
    handler = DailyFileHandler(directory)
    if formatter:
        handler.setFormatter(formatter)
    logger.addHandler(handler)


def _compress(path: Path) -> None:
    """Replace ``path`` by ``path.gz``. The archive appears atomically and the
    plain file is removed only afterwards; an archive already there means an
    earlier run was interrupted after writing it."""
    target = path.with_name(path.name + '.gz')
    tmp = path.with_name(path.name + '.gz.tmp')
    try:
        if not target.exists():
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _MODE)
            with os.fdopen(fd, 'wb') as out:
                with path.open('rb') as source, gzip.GzipFile(fileobj=out, mode='wb') as packed:
                    shutil.copyfileobj(source, packed)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, target)
        path.unlink()
    finally:
        tmp.unlink(missing_ok=True)


def maintain_log_files(directory: str, retention_days: int,
                       today: Optional[date] = None) -> None:
    """Gzip log files of days before yesterday and delete those older than
    ``retention_days``. Yesterday stays plain: a process may still write it
    around midnight. Skips if another process is already doing it."""
    logger = logging.getLogger(__name__)
    path = Path(directory)
    if not path.is_dir():
        return
    today = today or datetime.fromtimestamp(_now(), timezone.utc).date()
    expire_before = today - timedelta(days=retention_days)
    with open(path / _LOCK, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info('Log maintenance in %s is already running elsewhere', path)
            return
        for file in sorted(path.iterdir()):
            match = _NAME.match(file.name)
            if not match:
                continue
            try:
                day = date.fromisoformat(match.group(1))
            except ValueError:
                continue  # not one of ours
            try:
                if day < expire_before:
                    file.unlink()
                    logger.info('Deleted expired log file %s', file.name)
                elif not match.group(2) and day < today - timedelta(days=1):
                    _compress(file)
            except OSError:
                # The file stays as it is; the next run tries again.
                logger.exception('Could not maintain log file %s', file)
