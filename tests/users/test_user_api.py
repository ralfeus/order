from datetime import datetime
import json

from tests import BaseTestCase, db

from flask_security import current_user

from app.models import Country
from app.orders.models.order import Order
from app.settings.models import Setting
from app.users.models.role import Role
from app.users.models.user import User


class TestAdminApi(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.maxDiff = None

        db.create_all()
        admin_role = Role(id=10, name="admin")
        self.admin = User(
            id=0,
            username="root",
            email="user@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
            roles=[admin_role],
        )
        self.user = User(
            id=10,
            username="user1",
            email="user@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
        )
        self.try_add_entities(
            [
                admin_role,
                self.user,
                self.admin,
                User(
                    id=20,
                    username="user2",
                    email="user@name.com",
                    password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
                    enabled=True,
                ),
                Order(id="test-api-admin-2", user_id=20),
            ]
        )

    def tearDown(self):
        db.session.remove()
        db.drop_all()

    def test_delete_user(self):
        res = self.try_admin_operation(
            lambda: self.client.delete("/api/v1/admin/user/20")
        )
        self.assertEqual(res.status_code, 409)

    def _audit_rows(self, **filters):
        from sqlalchemy import select
        from app.models.audit_log import AuditLog
        query = select(AuditLog).order_by(AuditLog.id)
        for key, value in filters.items():
            query = query.where(getattr(AuditLog, key) == value)
        return db.session.scalars(query).all()

    def test_delete_user_is_audited(self):
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/10")
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(db.session.get(User, 10))
        [row] = self._audit_rows(entity='user', action='deleted')
        self.assertEqual(row.entity_id, 'user1')
        self.assertEqual((row.actor, row.actor_type), ('root', 'admin'))

    def test_delete_admin_without_records(self):
        ''' Role links no longer block deletion: they go with the user '''
        db.session.add(User(id=30, username='root2', password_hash='x', enabled=True,
                            roles=[db.session.get(Role, 10)]))
        db.session.commit()
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/30")
        self.assertEqual(res.status_code, 200)
        db.session.expire_all()
        self.assertIsNone(db.session.get(User, 30))
        self.assertEqual([u.username for u in db.session.get(Role, 10).users], ['root'])

    def test_cannot_delete_yourself(self):
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/10,0")
        self.assertEqual(res.status_code, 409)
        self.assertIn('yourself', res.json['error'])
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(User, 0))
        self.assertIsNotNone(db.session.get(User, 10))  # nothing deleted

    def test_cannot_delete_yourself_with_padded_id(self):
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/00")
        self.assertEqual(res.status_code, 409)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(User, 0))

    def test_invalid_ids_rejected(self):
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/10,abc")
        self.assertEqual(res.status_code, 400)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(User, 10))

    def test_blocked_user_rolls_back_whole_request(self):
        ''' user2 has an order: neither user is deleted '''
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/10,20")
        self.assertEqual(res.status_code, 409)
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(User, 10))
        self.assertIsNotNone(db.session.get(User, 20))
        self.assertEqual(self._audit_rows(action='deleted'), [])

    def test_delete_unknown_ids_is_noop(self):
        self.login('root', '1')
        res = self.client.delete("/api/v1/admin/user/999")
        self.assertEqual(res.status_code, 200)

    def test_save_user(self):
        id = int(datetime.now().timestamp())
        self.try_add_entities(
            [
                User(
                    id=id,
                    username=f"user{id}",
                    email=f"user{id}@email.com",
                    password_hash="",
                )
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.post(f"/api/v1/admin/user/{id}", json={"roles": [10]})
        )
        self.assertEqual(res.status_code, 200)
        user = db.session.get(User, id)
        self.assertTrue(user.has_role(db.session.get(Role, 10)))

    def test_get_disclaimer_consent_no_setting(self):
        res = self.try_user_operation(
            lambda: self.client.get('/api/v1/user/disclaimer_consent'),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.data)
        self.assertIsNone(data['text'])
        self.assertFalse(data['permanent_consent'])

    def test_get_disclaimer_consent_with_setting(self):
        self.try_add_entities([
            Setting(key='order.new.disclaimer', value='Test disclaimer text')
        ])
        res = self.try_user_operation(
            lambda: self.client.get('/api/v1/user/disclaimer_consent'),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.data)
        self.assertEqual(data['text'], 'Test disclaimer text')
        self.assertFalse(data['permanent_consent'])

    def test_set_disclaimer_consent(self):
        res = self.try_user_operation(
            lambda: self.client.post('/api/v1/user/disclaimer_consent'),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.data)
        self.assertTrue(data['permanent_consent'])
        user = db.session.get(User, 10)
        self.assertTrue(user.get_profile().get('disclaimer_permanent_consent'))

    def test_get_disclaimer_consent_after_set(self):
        self.try_add_entities([
            Setting(key='order.new.disclaimer', value='Terms')
        ])
        self.try_user_operation(
            lambda: self.client.post('/api/v1/user/disclaimer_consent'),
            user_name='user1'
        )
        res = self.client.get('/api/v1/user/disclaimer_consent')
        self.assertEqual(res.status_code, 200)
        data = json.loads(res.data)
        self.assertTrue(data['permanent_consent'])

    def test_set_preferences(self):
        self.try_add_entities([Country(id='de', name='Germany')])
        res = self.try_user_operation(
            lambda: self.client.post('/api/v1/user/preferences', json={
                'catalog_country': 'de', 'catalog_markup': 1.5
            }),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json, {'catalog_country': 'de', 'catalog_markup': 1.5})
        profile = db.session.get(User, 10).get_profile()
        self.assertEqual(profile['catalog_country'], 'de')
        self.assertEqual(profile['catalog_markup'], 1.5)

    def test_set_preferences_keeps_other_profile_data(self):
        self.try_add_entities([Country(id='de', name='Germany')])
        user = db.session.get(User, 10)
        user.set_profile({'disclaimer_permanent_consent': True, 'catalog_markup': 2})
        db.session.commit()
        res = self.try_user_operation(
            lambda: self.client.post('/api/v1/user/preferences',
                                     json={'catalog_country': 'de'}),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        profile = db.session.get(User, 10).get_profile()
        self.assertTrue(profile['disclaimer_permanent_consent'])
        self.assertEqual(profile['catalog_markup'], 2)
        self.assertEqual(profile['catalog_country'], 'de')

    def test_set_preferences_invalid(self):
        self.try_add_entities([Country(id='de', name='Germany')])
        self.login('user1', '1')
        for payload in [
            None,
            {},
            {'catalog_country': 'xx'},
            {'catalog_country': 5},
            {'catalog_markup': 0},
            {'catalog_markup': -1},
            {'catalog_markup': '2'},
            {'catalog_markup': True},
            {'catalog_markup': float('inf')},
            {'unknown': 1},
            # Whole payload is rejected if any field is invalid
            {'catalog_country': 'de', 'catalog_markup': 0},
        ]:
            with self.subTest(payload=payload):
                res = self.client.post('/api/v1/user/preferences', json=payload)
                self.assertEqual(res.status_code, 400)
        self.assertNotIn('catalog_country', db.session.get(User, 10).get_profile())

    def test_set_preferences_shipping(self):
        from app.shipping.models.shipping import Shipping
        self.try_add_entities([Shipping(id=5, name='Carrier', enabled=True)])
        res = self.try_user_operation(
            lambda: self.client.post('/api/v1/user/preferences',
                                     json={'catalog_shipping': 5}),
            user_name='user1'
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            db.session.get(User, 10).get_profile()['catalog_shipping'], 5)

    def test_set_preferences_shipping_invalid(self):
        from app.shipping.models.shipping import (
            NoShipping, PostponeShipping, Shipping)
        self.try_add_entities([
            Shipping(id=5, name='Disabled', enabled=False),
            NoShipping(id=6, enabled=True),
            PostponeShipping(id=7, enabled=True),
            Shipping(id=8, name='Carrier', enabled=True)
        ])
        self.login('user1', '1')
        for value in [5, 6, 7, 999, '8', True, None, 8.0]:
            with self.subTest(value=value):
                res = self.client.post('/api/v1/user/preferences',
                                       json={'catalog_shipping': value})
                self.assertEqual(res.status_code, 400)
        self.assertNotIn('catalog_shipping', db.session.get(User, 10).get_profile())

    def test_signup(self):
        with self.client:
            res = self.client.post(
                "/api/v1/user/signup",
                json={
                    "username": "user3",
                    "password": "1",
                    "confirm": "1",
                    "phone": "1",
                },
            )
            res = self.client.post(
                "/login", data={"username": "user3", "password": "1"}
            )
            self.assertEqual(res.status_code, 200)
            user3 = User.query.filter_by(username="user3").first()
            user3.enabled = True
            db.session.commit()
            res = self.client.post(
                "/login", data={"username": "user3", "password": "1"}
            )
            self.assertEqual(current_user.username, "user3")
