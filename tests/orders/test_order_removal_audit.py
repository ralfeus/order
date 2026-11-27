''' Removing an order or its products goes through the ORM, so every removed
row (order params, order products, their status history) is audited '''
from datetime import datetime

from sqlalchemy import select

from tests import BaseTestCase, db
from app.currencies.models import Currency
from app.models import Country
from app.models.audit_log import AuditLog
from app.orders.models.order import Order, OrderParam
from app.orders.models.order_product import (
    OrderProduct, OrderProductStatus, OrderProductStatusEntry)
from app.orders.models.suborder import Suborder
from app.products.models import Product
from app.shipping.models.shipping import NoShipping, Shipping, ShippingRate
from app.users.models.role import Role
from app.users.models.user import User

_PASSWORD_HASH = 'pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576'


class TestOrderRemovalAudit(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        self.admin = User(username='root_removal', password_hash=_PASSWORD_HASH,
                          enabled=True, roles=[Role(name='admin')])
        self.try_add_entities([
            self.admin,
            Currency(code='USD', rate=0.5), Currency(code='EUR', rate=0.5),
            Currency(code='CZK', rate=1),
            Country(id='c1', name='country1'),
            Product(id='0001', name='Product 1', price=10, weight=10, points=10),
            Shipping(id=1, name='Shipping1'),
            ShippingRate(shipping_method_id=1, destination='c1', weight=1000, rate=100),
            NoShipping(id=999),
        ])
        self.login('root_removal', '1')

    def _deleted(self, entity):
        return db.session.scalars(
            select(AuditLog).where(AuditLog.entity == entity,
                                   AuditLog.action == 'deleted')
        ).all()

    def test_order_params_deleted_with_order(self):
        order = Order(id='ORD-PARAMS', user=self.admin)
        order.params['shipping.phone'] = '123'  # type: ignore
        order.params['shipping.name'] = 'Jane'  # type: ignore
        self.try_add_entity(order)
        # Order.delete() is what submitting a draft uses
        db.session.get(Order, 'ORD-PARAMS').delete()
        db.session.commit()
        self.assertEqual(db.session.scalars(select(OrderParam)).all(), [])
        self.assertEqual(sorted(r.snapshot['name'] for r in self._deleted('order_param')),
                         ['shipping.name', 'shipping.phone'])
        self.assertEqual([r.entity_id for r in self._deleted('order')], ['ORD-PARAMS'])

    def test_removed_order_product_and_history_are_audited(self):
        order_id = f'ORD-{int(datetime.now().timestamp())}'
        self.try_add_entity(Order(id=order_id, country_id='c1', shipping_method_id=1,
                                  user=self.admin))
        kept = OrderProduct(suborder_id=order_id, product_id='0001', quantity=1,
                            status=OrderProductStatus.pending)
        removed = OrderProduct(suborder_id=order_id + '2', product_id='0001', quantity=1,
                               status=OrderProductStatus.pending)
        self.try_add_entities([
            Suborder(id=order_id, order_id=order_id), kept,
            Suborder(id=order_id + '2', order_id=order_id), removed,
        ])
        self.try_add_entity(OrderProductStatusEntry(
            order_product_id=removed.id, status=OrderProductStatus.pending,
            when_created=datetime(2026, 11, 1)))
        kept_id, removed_id = kept.id, removed.id

        res = self.client.post(f'/api/v1/order/{order_id}', json={
            'suborders': [{
                'subcustomer': 'A001, Subcustomer1, P@ssw0rd',
                'items': [{'item_code': '0001', 'quantity': 1}],
            }]
        })
        self.assertEqual(res.status_code, 200)
        db.session.expire_all()
        self.assertIsNone(db.session.get(OrderProduct, removed_id))
        self.assertEqual(len(db.session.get(Order, order_id).suborders), 1)
        # Every original product that is gone has its audit row
        gone = {str(op_id) for op_id in (kept_id, removed_id)
                if db.session.get(OrderProduct, op_id) is None}
        self.assertIn(str(removed_id), gone)
        self.assertEqual({r.entity_id for r in self._deleted('order_product')}, gone)
        [history] = self._deleted('order_product_status_entry')
        self.assertEqual(history.snapshot['order_product_id'], removed_id)
        gone_suborders = {s_id for s_id in (order_id, order_id + '2')
                          if db.session.get(Suborder, s_id) is None}
        self.assertTrue(gone_suborders)
        self.assertEqual({r.entity_id for r in self._deleted('suborder')}, gone_suborders)
