''' Explicit audit rows for writes that bypass the ORM (audit_bulk), and their use
for the purchase-order claim (pending -> posting) in app/purchase/jobs.py '''
from unittest.mock import patch

from sqlalchemy import select

from tests import BaseTestCase, db
from app.models.audit_log import AuditLog
from app.orders.models.order import Order
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.purchase.jobs import post_purchase_orders
from app.purchase.models import PurchaseOrder, PurchaseOrderStatus
from app.utils.audit_orm import audit_bulk


def _rows(**filters):
    query = select(AuditLog).order_by(AuditLog.id)
    for key, value in filters.items():
        query = query.where(getattr(AuditLog, key) == value)
    return db.session.scalars(query).all()


class TestAuditBulk(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

    def test_row_written_with_commit(self):
        audit_bulk(db.session, 'purchase_order', rows=3, entity_id='PO-1',
                   changes={'status': [PurchaseOrderStatus.pending, 'posting']},
                   related={'subcustomer': 5})
        db.session.commit()
        [row] = _rows()
        self.assertEqual((row.entity, row.entity_id, row.action),
                         ('purchase_order', 'PO-1', 'bulk_updated'))
        self.assertEqual(row.changes, {'status': ['pending', 'posting']})
        self.assertEqual(row.snapshot, {'rows': 3})
        self.assertEqual(row.related, {'subcustomer': 5})

    def test_nothing_changed_writes_nothing(self):
        audit_bulk(db.session, 'purchase_order', rows=0, changes={'status': ['a', 'b']})
        db.session.commit()
        self.assertEqual(_rows(), [])

    def test_rolled_back_with_the_statement(self):
        audit_bulk(db.session, 'purchase_order', rows=1, changes={'status': ['a', 'b']})
        db.session.rollback()
        db.session.commit()
        self.assertEqual(_rows(), [])

    def test_actor_from_context(self):
        audit_bulk(db.session, 'purchase_order', rows=1, changes={})
        db.session.commit()
        [row] = _rows()
        self.assertEqual(row.actor_type, 'anonymous')  # BaseTestCase request context


def _register_sqlite_lock_functions():
    with db.engine.connect() as conn:
        raw = conn.connection.dbapi_connection
        raw.create_function('GET_LOCK', 2, lambda name, timeout: 1)
        raw.create_function('RELEASE_LOCK', 1, lambda name: 1)


def _fake_post(claimed_pos, username, worker_id, logger):
    for po in claimed_pos:
        po.status = PurchaseOrderStatus.posted
    db.session.commit()


@patch('app.purchase.jobs._post_claimed_pos', side_effect=_fake_post)
class TestPurchaseOrderClaimAudit(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        _register_sqlite_lock_functions()
        self.subcustomer = Subcustomer(name='Sub', username='sub01', password='p')
        self.try_add_entity(self.subcustomer)
        self.pos = []
        for _ in range(2):
            order = Order()
            self.try_add_entity(order)
            suborder = Suborder(order_id=order.id, subcustomer_id=self.subcustomer.id)
            self.try_add_entity(suborder)
            po = PurchaseOrder(suborder=suborder, customer_id=self.subcustomer.id,
                               status=PurchaseOrderStatus.pending)
            self.try_add_entity(po)
            self.pos.append(po.id)

    def test_single_po_claim(self, _post):
        post_purchase_orders.apply(args=(self.pos[0],))
        [claim] = _rows(action='bulk_updated')
        self.assertEqual(claim.entity, 'purchase_order')
        self.assertEqual(claim.entity_id, self.pos[0])
        self.assertEqual(claim.changes, {'status': ['pending', 'posting']})
        self.assertEqual(claim.snapshot, {'rows': 1})
        # Later transitions are audited by the ORM hook as usual
        posted = [r for r in _rows(entity='purchase_order', action='updated')
                  if r.entity_id == self.pos[0]]
        self.assertEqual(posted[-1].changes['status'], ['posting', 'posted'])

    def test_single_po_not_pending_writes_nothing(self, _post):
        po = db.session.get(PurchaseOrder, self.pos[0])
        po.status = PurchaseOrderStatus.posted
        db.session.commit()
        post_purchase_orders.apply(args=(self.pos[0],))
        self.assertEqual(_rows(action='bulk_updated'), [])

    def test_batch_claim(self, _post):
        post_purchase_orders.apply()
        [claim] = _rows(action='bulk_updated')
        self.assertIsNone(claim.entity_id)
        self.assertEqual(claim.changes, {'status': ['pending', 'posting']})
        self.assertEqual(claim.snapshot, {'rows': 2})
        self.assertEqual(claim.related, {'subcustomer': self.subcustomer.id})
