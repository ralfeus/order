''' Tests of the ORM hook that writes audit_log rows (app/utils/audit_orm.py) '''
from datetime import datetime
from decimal import Decimal

from flask_security import login_user, logout_user
from sqlalchemy import select

from tests import BaseTestCase, db
from app.currencies.models.currency import Currency
from app.models.audit_log import AuditLog
from app.models.country import Country
from app.users.models.role import Role
from app.users.models.user import User


class AuditOrmTestCase(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

    def rows(self, **filters):
        query = select(AuditLog).order_by(AuditLog.id)
        for key, value in filters.items():
            query = query.where(getattr(AuditLog, key) == value)
        return db.session.scalars(query).all()

    def commit(self, *entities):
        db.session.add_all(entities)
        db.session.commit()


class TestCreated(AuditOrmTestCase):
    def test_created_row_with_snapshot(self):
        self.commit(Country(id='CZ', name='Czechia', sort_order=1))
        [row] = self.rows()
        self.assertEqual((row.entity, row.entity_id, row.action),
                         ('country', 'CZ', 'created'))
        self.assertEqual(row.snapshot['name'], 'Czechia')
        self.assertEqual(row.snapshot['sort_order'], 1)
        self.assertIsNone(row.changes)

    def test_user_identified_by_username_credentials_masked(self):
        self.commit(User(username='jane', email='j@x.cz', password_hash='secret-hash',
                         enabled=True))
        [row] = self.rows(entity='user')
        self.assertEqual(row.entity_id, 'jane')
        self.assertEqual(row.snapshot['password_hash'], '***')
        self.assertEqual(row.snapshot['fs_uniquifier'], '***')
        self.assertEqual(row.snapshot['email'], 'j@x.cz')

    def test_decimal_and_datetime_are_json_safe(self):
        self.commit(Currency(code='USD', name='Dollar', rate=Decimal('1.5'), enabled=True),
                    User(username='jane', password_hash='x', enabled=True))
        [currency] = self.rows(entity='currency')
        self.assertEqual(currency.snapshot['rate'], '1.5000000000')
        user = db.session.get(User, 1)
        user.when_created = datetime(2026, 11, 27, 10, 0)
        db.session.commit()
        [update] = self.rows(entity='user', action='updated')
        self.assertEqual(update.changes['when_created'], [None, '2026-11-27T10:00:00'])

    def test_created_then_updated_in_one_transaction(self):
        country = Country(id='CZ', name='Czechia')
        db.session.add(country)
        db.session.flush()
        country.name = 'Czech Republic'
        db.session.commit()
        [row] = self.rows()
        self.assertEqual(row.action, 'created')
        self.assertEqual(row.snapshot['name'], 'Czech Republic')

    def test_created_then_deleted_in_one_transaction_leaves_nothing(self):
        country = Country(id='CZ', name='Czechia')
        db.session.add(country)
        db.session.flush()
        db.session.delete(country)
        db.session.commit()
        self.assertEqual(self.rows(), [])


class TestUpdated(AuditOrmTestCase):
    def setUp(self):
        super().setUp()
        self.commit(Country(id='CZ', name='Czechia', capital='Prague'))
        self.country = db.session.get(Country, 'CZ')

    def test_only_changed_columns(self):
        self.country.name = 'Czech Republic'
        db.session.commit()
        [row] = self.rows(action='updated')
        self.assertEqual(row.changes, {'name': ['Czechia', 'Czech Republic']})
        self.assertIsNone(row.snapshot)

    def test_old_value_of_expired_attribute(self):
        ''' After a commit attributes are expired; the old value is still known '''
        db.session.commit()
        self.country.capital = 'Praha'
        db.session.commit()
        [row] = self.rows(action='updated')
        self.assertEqual(row.changes, {'capital': ['Prague', 'Praha']})

    def test_net_change_over_several_flushes(self):
        self.country.name = 'A'
        db.session.flush()
        self.country.name = 'B'
        db.session.commit()
        [row] = self.rows(action='updated')
        self.assertEqual(row.changes, {'name': ['Czechia', 'B']})

    def test_change_reverted_within_transaction_leaves_nothing(self):
        self.country.name = 'A'
        db.session.flush()
        self.country.name = 'Czechia'
        db.session.commit()
        self.assertEqual(self.rows(action='updated'), [])

    def test_same_value_leaves_nothing(self):
        self.country.name = 'Czechia'
        db.session.commit()
        self.assertEqual(self.rows(action='updated'), [])

    def test_when_changed_alone_is_not_a_change(self):
        role = Role(name='admin')
        self.commit(role)
        role.when_changed = datetime(2026, 1, 1)
        db.session.commit()
        self.assertEqual(self.rows(entity='role', action='updated'), [])

    def test_separate_commits_separate_rows(self):
        self.country.name = 'A'
        db.session.commit()
        self.country.name = 'B'
        db.session.commit()
        self.assertEqual([r.changes['name'] for r in self.rows(action='updated')],
                         [['Czechia', 'A'], ['A', 'B']])


class TestDeleted(AuditOrmTestCase):
    def test_deleted_row_with_snapshot(self):
        self.commit(Country(id='CZ', name='Czechia'))
        db.session.delete(db.session.get(Country, 'CZ'))
        db.session.commit()
        [row] = self.rows(action='deleted')
        self.assertEqual(row.entity_id, 'CZ')
        self.assertEqual(row.snapshot['name'], 'Czechia')


class TestTransaction(AuditOrmTestCase):
    def test_rollback_writes_nothing(self):
        db.session.add(Country(id='CZ', name='Czechia'))
        db.session.flush()
        db.session.rollback()
        db.session.add(Country(id='SK', name='Slovakia'))
        db.session.commit()
        self.assertEqual([r.entity_id for r in self.rows()], ['SK'])

    def test_audit_rows_are_not_audited(self):
        self.commit(Country(id='CZ', name='Czechia'))
        self.commit(Country(id='SK', name='Slovakia'))
        self.assertEqual([r.entity for r in self.rows()], ['country', 'country'])

    def test_commit_without_changes_writes_nothing(self):
        db.session.commit()
        self.assertEqual(self.rows(), [])

    def test_opt_out_model(self):
        Country.__audit__ = False
        try:
            self.commit(Country(id='CZ', name='Czechia'))
        finally:
            del Country.__audit__
        self.assertEqual(self.rows(), [])


class TestRelations(AuditOrmTestCase):
    def test_related_business_ids_of_loaded_rows(self):
        self.commit(Currency(code='EUR', name='Euro', enabled=True))
        currency = db.session.get(Currency, 'EUR')
        self.commit(User(username='jane', password_hash='x', enabled=True,
                         currency_code='EUR', currency=currency))
        [row] = self.rows(entity='user')
        self.assertEqual(row.related, {'currency': 'EUR'})

    def test_role_grant_recorded_on_user(self):
        ''' Many-to-many rows are not entities: the change shows on the user '''
        admin = Role(name='admin')
        user = User(username='jane', password_hash='x', enabled=True)
        self.commit(admin, user)
        user.roles.append(admin)
        db.session.commit()
        [row] = self.rows(entity='user', action='updated')
        self.assertEqual(row.changes, {'roles': {'added': ['admin'], 'removed': []}})
        user.roles.remove(admin)
        db.session.commit()
        self.assertEqual(self.rows(entity='user', action='updated')[-1].changes,
                         {'roles': {'added': [], 'removed': ['admin']}})


class TestActor(AuditOrmTestCase):
    def test_actor_and_request_of_current_request(self):
        user = User(username='jane', password_hash='x', enabled=True)
        self.commit(user)
        with self.app.test_request_context('/'):
            self.app.preprocess_request()
            login_user(user)
            self.commit(Country(id='CZ', name='Czechia'))
            from flask import g
            request_id = g.audit_request_id
            logout_user()
        [row] = self.rows(entity='country')
        self.assertEqual((row.actor, row.actor_type, row.request_id),
                         ('jane', 'user', request_id))
