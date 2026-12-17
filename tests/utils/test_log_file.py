''' Tests of the daily application log files (app/utils/log_file.py) '''
import fcntl
import gzip
import logging
import os
import stat
import tempfile
from datetime import date
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app import init_logging
from app.utils import log_file
from app.utils.log_file import DailyFileHandler, UtcIsoFormatter, configure_log_file, \
    maintain_log_files

# 2026-11-26T23:59:59.500Z and one second later (next UTC day)
_LAST_SECOND = 1795737599.5
_NEXT_DAY = 1795737600.5


def _record(msg='hello', created=_LAST_SECOND, exc_info=None):
    record = logging.LogRecord('test', logging.INFO, __file__, 1, msg, None, exc_info)
    record.created = created
    record.msecs = (created - int(created)) * 1000
    return record


class TestUtcIsoFormatter(TestCase):
    def test_timestamp_is_utc_iso_with_millis(self):
        formatter = UtcIsoFormatter('%(asctime)s %(message)s')
        self.assertEqual(formatter.format(_record()), '2026-11-26T23:59:59.500Z hello')


class TestDailyFileHandler(TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.dir = self._dir.name
        self.now = _LAST_SECOND
        patcher = patch.object(log_file, '_now', lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._dir.cleanup)

    def _handler(self, directory=None):
        handler = DailyFileHandler(directory or self.dir)
        handler.setFormatter(logging.Formatter('%(message)s'))
        self.addCleanup(handler.close)
        return handler

    def _read(self, day):
        with open(os.path.join(self.dir, f'app-{day}.log'), encoding='utf-8') as f:
            return f.read()

    def test_appends_lines_to_file_of_utc_day(self):
        handler = self._handler()
        handler.emit(_record('one'))
        handler.emit(_record('two'))
        self.assertEqual(self._read('2026-11-26'), 'one\ntwo\n')

    def test_file_not_readable_by_others(self):
        self._handler().emit(_record())
        mode = os.stat(os.path.join(self.dir, 'app-2026-11-26.log')).st_mode
        self.assertEqual(stat.S_IMODE(mode) & 0o007, 0)

    def test_new_day_opens_new_file_and_leaves_old_one(self):
        handler = self._handler()
        handler.emit(_record('before'))
        self.now = _NEXT_DAY
        handler.emit(_record('after', created=_NEXT_DAY))
        self.assertEqual(self._read('2026-11-26'), 'before\n')
        self.assertEqual(self._read('2026-11-27'), 'after\n')

    def test_appends_to_existing_file(self):
        ''' Another process (gunicorn worker, celery) already wrote today '''
        with open(os.path.join(self.dir, 'app-2026-11-26.log'), 'w', encoding='utf-8') as f:
            f.write('other process\n')
        self._handler().emit(_record('mine'))
        self.assertEqual(self._read('2026-11-26'), 'other process\nmine\n')

    def test_two_handlers_share_one_file(self):
        first, second = self._handler(), self._handler()
        first.emit(_record('a'))
        second.emit(_record('b'))
        first.emit(_record('c'))
        self.assertEqual(self._read('2026-11-26'), 'a\nb\nc\n')

    def test_multiline_record_written_whole(self):
        try:
            raise ValueError('boom')
        except ValueError:
            import sys
            record = _record('failed', exc_info=sys.exc_info())
        self._handler().emit(record)
        content = self._read('2026-11-26')
        self.assertTrue(content.startswith('failed\nTraceback'))
        self.assertTrue(content.endswith('ValueError: boom\n'))

    def test_non_ascii_message(self):
        self._handler().emit(_record('Привіт 주문'))
        self.assertEqual(self._read('2026-11-26'), 'Привіт 주문\n')

    def test_creates_missing_directory(self):
        nested = os.path.join(self.dir, 'a', 'b')
        self._handler(nested).emit(_record())
        self.assertTrue(os.path.exists(os.path.join(nested, 'app-2026-11-26.log')))

    def test_unwritable_directory_raises_at_creation(self):
        blocker = os.path.join(self.dir, 'file')
        with open(blocker, 'w', encoding='utf-8'):
            pass
        with self.assertRaises(OSError):
            DailyFileHandler(os.path.join(blocker, 'logs'))

    def test_write_failure_does_not_raise(self):
        handler = self._handler()
        with patch.object(log_file.os, 'write', side_effect=OSError('disk full')), \
             patch.object(handler, 'handleError') as handle_error:
            handler.emit(_record())
        handle_error.assert_called_once()

    def test_closed_handler_ignores_records(self):
        handler = self._handler()
        handler.close()
        handler.emit(_record())  # must not raise
        self.assertEqual(self._read('2026-11-26'), '')


class TestConfigureLogFile(TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.logger = logging.getLogger('test_configure_log_file')
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(configure_log_file, '', self.logger)

    def _file_handlers(self):
        return [h for h in self.logger.handlers if isinstance(h, DailyFileHandler)]

    def test_idempotent(self):
        configure_log_file(self._dir.name, self.logger)
        configure_log_file(self._dir.name, self.logger)
        self.assertEqual(len(self._file_handlers()), 1)

    def test_empty_directory_removes_handler(self):
        configure_log_file(self._dir.name, self.logger)
        configure_log_file('', self.logger)
        self.assertEqual(self._file_handlers(), [])

    def test_uses_given_formatter(self):
        formatter = logging.Formatter('X %(message)s')
        configure_log_file(self._dir.name, self.logger, formatter)
        self.assertIs(self._file_handlers()[0].formatter, formatter)


class TestMaintainLogFiles(TestCase):
    ''' Earlier days are gzipped, files past retention deleted '''
    TODAY = date(2026, 11, 27)

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.dir = self._dir.name
        self.addCleanup(self._dir.cleanup)

    def _write(self, name, content='line\n'):
        with open(os.path.join(self.dir, name), 'w', encoding='utf-8') as f:
            f.write(content)

    def _names(self):
        return sorted(n for n in os.listdir(self.dir) if n != '.maintenance.lock')

    def _maintain(self, retention_days=365):
        maintain_log_files(self.dir, retention_days, today=self.TODAY)

    def test_compresses_days_before_yesterday(self):
        self._write('app-2026-11-25.log', 'old\n')
        self._maintain()
        self.assertEqual(self._names(), ['app-2026-11-25.log.gz'])
        with gzip.open(os.path.join(self.dir, 'app-2026-11-25.log.gz'), 'rt',
                       encoding='utf-8') as f:
            self.assertEqual(f.read(), 'old\n')

    def test_today_and_yesterday_stay_plain(self):
        ''' A process may still hold yesterday's file open around midnight '''
        self._write('app-2026-11-27.log')
        self._write('app-2026-11-26.log')
        self._maintain()
        self.assertEqual(self._names(),
                         ['app-2026-11-26.log', 'app-2026-11-27.log'])

    def test_archive_not_readable_by_others(self):
        self._write('app-2026-11-01.log')
        self._maintain()
        mode = os.stat(os.path.join(self.dir, 'app-2026-11-01.log.gz')).st_mode
        self.assertEqual(stat.S_IMODE(mode) & 0o007, 0)

    def test_deletes_files_past_retention(self):
        self._write('app-2025-11-26.log.gz')   # 366 days old
        self._write('app-2025-11-25.log')      # older, never compressed
        self._write('app-2025-11-27.log.gz')   # exactly 365 days: kept
        self._maintain()
        self.assertEqual(self._names(), ['app-2025-11-27.log.gz'])

    def test_leaves_unrelated_files(self):
        for name in ('notes.txt', 'app-latest.log', 'audit-2020-01-01.log'):
            self._write(name)
        self._maintain()
        self.assertEqual(self._names(), ['app-latest.log', 'audit-2020-01-01.log', 'notes.txt'])

    def test_invalid_date_in_name_is_skipped(self):
        self._write('app-2026-13-45.log')
        self._write('app-2026-11-01.log')
        self._maintain()
        self.assertEqual(self._names(), ['app-2026-11-01.log.gz', 'app-2026-13-45.log'])

    def test_completes_interrupted_compression(self):
        ''' Crash after the archive was written, before the plain file was removed '''
        self._write('app-2026-11-20.log', 'x\n')
        with gzip.open(os.path.join(self.dir, 'app-2026-11-20.log.gz'), 'wt',
                       encoding='utf-8') as f:
            f.write('x\n')
        self._write('app-2026-11-20.log.gz.tmp', 'partial')
        self._maintain()
        self.assertEqual(self._names(), ['app-2026-11-20.log.gz'])
        with gzip.open(os.path.join(self.dir, 'app-2026-11-20.log.gz'), 'rt',
                       encoding='utf-8') as f:
            self.assertEqual(f.read(), 'x\n')

    def test_failed_compression_keeps_plain_file(self):
        self._write('app-2026-11-20.log', 'keep\n')
        with patch.object(log_file.os, 'replace', side_effect=OSError('disk full')):
            self._maintain()
        self.assertEqual(self._names(), ['app-2026-11-20.log'])

    def test_one_failure_does_not_stop_others(self):
        self._write('app-2026-11-20.log')
        self._write('app-2026-11-21.log')
        real = log_file._compress
        calls = []

        def flaky(path):
            calls.append(path.name)
            if len(calls) == 1:
                raise OSError('boom')
            real(path)
        with patch.object(log_file, '_compress', flaky):
            self._maintain()
        self.assertEqual(self._names(),
                         ['app-2026-11-20.log', 'app-2026-11-21.log.gz'])

    def test_skips_when_another_process_holds_lock(self):
        self._write('app-2026-11-20.log')
        with open(os.path.join(self.dir, '.maintenance.lock'), 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._maintain()
        self.assertEqual(self._names(), ['app-2026-11-20.log'])

    def test_missing_directory_is_noop(self):
        maintain_log_files(os.path.join(self.dir, 'absent'), 365, today=self.TODAY)
        self.assertEqual(os.listdir(self.dir), [])


class TestMaintainLogFilesJob(TestCase):
    def setUp(self):
        from tests import app  # the tests package creates the app
        self.config = app.config
        self._saved = {k: self.config.get(k) for k in ('OM_LOG_DIR', 'LOG_RETENTION_DAYS')}
        self.addCleanup(self.config.update, self._saved)

    def test_uses_configured_directory_and_retention(self):
        import app.jobs as jobs
        self.config.update(OM_LOG_DIR='/logs', LOG_RETENTION_DAYS='30')
        with patch('app.jobs.maintain_log_files') as maintain:
            jobs.maintain_log_files_job()
        maintain.assert_called_once_with('/logs', 30)

    def test_default_retention_is_365_days(self):
        import app.jobs as jobs
        self.config.update(OM_LOG_DIR='/logs', LOG_RETENTION_DAYS=None)
        with patch('app.jobs.maintain_log_files') as maintain:
            jobs.maintain_log_files_job()
        maintain.assert_called_once_with('/logs', 365)

    def test_no_log_dir_does_nothing(self):
        import app.jobs as jobs
        self.config.update(OM_LOG_DIR='')
        with patch('app.jobs.maintain_log_files') as maintain:
            jobs.maintain_log_files_job()
        maintain.assert_not_called()


class TestInitLogging(TestCase):
    ''' The file gets exactly what the console gets '''
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        root = logging.getLogger()
        self._saved = (root.level, list(root.handlers))
        self.addCleanup(self._restore)
        self.addCleanup(self._dir.cleanup)

    def _restore(self):
        root = logging.getLogger()
        for handler in root.handlers:
            if handler not in self._saved[1]:
                handler.close()
        root.handlers[:] = self._saved[1]
        root.setLevel(self._saved[0])

    def _app(self, **config):
        return SimpleNamespace(name='test', logger=logging.getLogger('test_app'),
                               config={'LOG_LEVEL': 'INFO', **config})

    def test_log_dir_writes_same_format_as_console(self):
        init_logging(self._app(OM_LOG_DIR=self._dir.name))
        root = logging.getLogger()
        [file_handler] = [h for h in root.handlers if isinstance(h, DailyFileHandler)]
        console = [h for h in root.handlers
                   if type(h) is logging.StreamHandler and h not in self._saved[1]][-1]
        self.assertIs(file_handler.formatter, console.formatter)
        self.assertIsInstance(console.formatter, UtcIsoFormatter)
        [name] = os.listdir(self._dir.name)
        with open(os.path.join(self._dir.name, name), encoding='utf-8') as f:
            content = f.read()
        self.assertRegex(content, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\tINFO\t')
        self.assertIn('Starting test', content)

    def test_no_log_dir_console_only(self):
        init_logging(self._app())
        self.assertFalse(any(isinstance(h, DailyFileHandler)
                             for h in logging.getLogger().handlers))


class TestLogDirDefault(TestCase):
    ''' create_app defaults OM_LOG_DIR to /app/logs; env and config override it '''
    class _Stop(Exception):
        pass

    def _log_dir(self, config_file='../tests/config-test.json', env=None):
        import app as app_module
        seen = {}

        def capture(flask_app):
            seen['dir'] = flask_app.config.get('OM_LOG_DIR')
            raise self._Stop()

        environ = {k: v for k, v in os.environ.items() if k != 'OM_LOG_DIR'}
        environ.update(env or {})
        with patch.dict(os.environ, environ, clear=True), \
                patch.object(app_module, 'init_logging', capture), \
                self.assertRaises(self._Stop):
            app_module.create_app(config_file)
        return seen['dir']

    def _config_without_log_dir(self):
        import json
        path = os.path.join(os.path.dirname(__file__), '..', 'config-test.json')
        with open(path, encoding='utf-8') as f:
            config = json.load(f)
        config.pop('OM_LOG_DIR', None)
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        self.addCleanup(os.unlink, tmp.name)
        with tmp:
            json.dump(config, tmp)
        return tmp.name

    def test_defaults_to_app_logs(self):
        self.assertEqual(self._log_dir(self._config_without_log_dir()), '/app/logs')

    def test_env_overrides_default(self):
        self.assertEqual(self._log_dir(self._config_without_log_dir(),
                                       env={'OM_LOG_DIR': '/elsewhere'}), '/elsewhere')

    def test_config_empty_string_disables(self):
        self.assertEqual(self._log_dir(), '')
