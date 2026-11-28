'''
Tests of the `flask bootstrap-db` command: an empty database gets the schema
of the models and is stamped as migrated; other databases are left alone.
'''
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from app import db, migrate
from tests import BaseTestCase


class TestBootstrapDb(BaseTestCase):
    def setUp(self):
        super().setUp()
        self._drop_everything()
        self.addCleanup(self._drop_everything)

    @staticmethod
    def _drop_everything():
        db.drop_all()
        with db.engine.begin() as conn:
            conn.execute(text('DROP TABLE IF EXISTS alembic_version'))

    def _bootstrap(self):
        return self.app.test_cli_runner().invoke(args=['bootstrap-db'])

    @staticmethod
    def _tables():
        return set(inspect(db.engine).get_table_names())

    @staticmethod
    def _revision():
        with db.engine.connect() as conn:
            return conn.execute(text('SELECT version_num FROM alembic_version')).scalar()

    def test_empty_database_gets_schema_and_head_stamp(self):
        result = self._bootstrap()

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertTrue(set(db.metadata.tables) <= self._tables())
        head = ScriptDirectory.from_config(migrate.get_config()).get_current_head()
        self.assertEqual(self._revision(), head)

    def test_migrated_database_is_left_alone(self):
        with db.engine.begin() as conn:
            conn.execute(text('CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)'))
            conn.execute(text("INSERT INTO alembic_version VALUES ('a3b4c5d6e7f8')"))

        result = self._bootstrap()

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self._tables(), {'alembic_version'})
        self.assertEqual(self._revision(), 'a3b4c5d6e7f8')

    def test_unmanaged_database_is_refused(self):
        with db.engine.begin() as conn:
            conn.execute(text('CREATE TABLE orders (id VARCHAR(16) PRIMARY KEY)'))

        result = self._bootstrap()

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn('alembic_version', result.output)
        self.assertEqual(self._tables(), {'orders'})
