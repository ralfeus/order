"""Startup tests for app/entrypoint.sh."""

from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase


REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = REPO_ROOT / 'app' / 'entrypoint.sh'


class EntrypointTest(TestCase):
    def test_celery_worker_starts_without_a_local_x_display(self):
        """AtomyQuick uses the shared browser service, so the worker image has
        no Xvfb and must not try to start one before running Celery."""
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            bin_dir = temp_path / 'bin'
            bin_dir.mkdir()
            args_file = temp_path / 'celery-args.txt'
            celery = bin_dir / 'celery'
            celery.write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$@" > "$TEST_CELERY_ARGS"\n')
            celery.chmod(0o755)

            environment = {
                'PATH': f'{bin_dir}:/usr/bin:/bin',
                'CELERY': '1',
                'CELERY_QUEUE': 'order',
                'CELERY_WORKERS': '1',
                'TEST_CELERY_ARGS': str(args_file),
            }

            result = subprocess.run(
                ['/bin/bash', str(ENTRYPOINT)],
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                timeout=10,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            args = args_file.read_text().splitlines()
            self.assertIn('app.worker', args)
            self.assertIn('order', args)


if __name__ == '__main__':
    TestCase.main()
