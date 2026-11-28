'''
Tests of the application factory.
'''
import os
import tempfile
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import create_engine, inspect

from app import celery, create_app


class TestCreateAppSchema(TestCase):
    def test_create_app_does_not_create_tables(self):
        '''The schema belongs to migrations: `flask db upgrade` builds the app
        first, so tables created by the factory make the migration that
        creates them fail ("Table ... already exists").'''
        db_file = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        db_file.close()
        self.addCleanup(os.unlink, db_file.name)
        uri = f'sqlite:///{db_file.name}'
        # create_app() binds the global Celery tasks to the new app; restore
        # them so later tests keep running jobs against the test database
        self.addCleanup(setattr, celery, 'Task', celery.Task)

        with patch.dict(os.environ, {'SQLALCHEMY_DATABASE_URI': uri}):
            create_app('../tests/config-test.json')

        engine = create_engine(uri)
        try:
            self.assertEqual(inspect(engine).get_table_names(), [])
        finally:
            engine.dispose()
