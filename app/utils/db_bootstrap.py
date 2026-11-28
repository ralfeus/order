'''
`flask bootstrap-db`: gives an empty database the schema of the models.

The migration history doesn't start from an empty database, so a new tenant's
schema is created from the models and stamped with the head revision; from
then on `flask db upgrade` keeps it current. A database that is already
under migrations is left alone.
'''
import logging

import click
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from flask.cli import with_appcontext
from sqlalchemy import inspect

logger = logging.getLogger(__name__)

VERSION_TABLE = 'alembic_version'


@click.command('bootstrap-db')
@with_appcontext
def bootstrap_db_command():
    '''Create the schema and stamp it as migrated if the database is empty.'''
    from app import db, migrate  # pylint: disable=import-outside-toplevel

    tables = inspect(db.engine).get_table_names()
    if VERSION_TABLE in tables:
        click.echo('Database is under migrations, nothing to bootstrap')
        return
    if tables:
        raise click.ClickException(
            f'Database has tables but no {VERSION_TABLE}: it is not managed '
            'by migrations. Stamp it with `flask db stamp <revision>` after '
            'checking which revision its schema matches.')

    script = ScriptDirectory.from_config(migrate.get_config())
    head = script.get_current_head()
    with db.engine.begin() as conn:
        db.metadata.create_all(conn)
        MigrationContext.configure(conn).stamp(script, 'head')
    logger.info('Empty database bootstrapped and stamped with revision %s', head)
    click.echo(f'Database bootstrapped at revision {head}')
