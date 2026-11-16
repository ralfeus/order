'''Tests for post_purchase_orders job — duplicate username scenario'''
from unittest.mock import MagicMock, patch

from app.orders.models.order import Order
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.purchase.models import PurchaseOrder, PurchaseOrderStatus
from app.purchase.jobs import post_purchase_orders

from tests import BaseTestCase, db


def _register_sqlite_lock_functions():
    '''Register GET_LOCK / RELEASE_LOCK as Python functions on the SQLite
    connection so that advisory-lock SQL doesn't raise OperationalError in tests.
    Works because Flask-SQLAlchemy uses StaticPool for sqlite://, meaning the
    session and db.engine.connect() share the same underlying connection.'''
    with db.engine.connect() as conn:
        raw = conn.connection.dbapi_connection
        raw.create_function('GET_LOCK', 2, lambda name, timeout: 1)
        raw.create_function('RELEASE_LOCK', 1, lambda name: 1)


class TestPostPurchaseOrdersDuplicateUsername(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        _register_sqlite_lock_functions()

    @patch('app.purchase.jobs._post_claimed_pos')
    def test_duplicate_username_processes_all_pos(self, mock_post):
        '''When two subcustomers share a username, both their pending POs
        must be processed without raising MultipleResultsFound.'''
        username = 'dupuser01'

        # Create entities sequentially so auto-generated IDs never collide.
        sc1 = Subcustomer(name='Sub One', username=username, password='pass1')
        sc2 = Subcustomer(name='Sub Two', username=username, password='pass2')
        self.try_add_entities([sc1, sc2])

        order1 = Order()
        self.try_add_entity(order1)
        order2 = Order()
        self.try_add_entity(order2)

        sub1 = Suborder(order_id=order1.id, subcustomer_id=sc1.id)
        self.try_add_entity(sub1)
        sub2 = Suborder(order_id=order2.id, subcustomer_id=sc2.id)
        self.try_add_entity(sub2)

        po1 = PurchaseOrder(suborder=sub1, customer_id=sc1.id,
                            status=PurchaseOrderStatus.pending)
        self.try_add_entity(po1)
        po2 = PurchaseOrder(suborder=sub2, customer_id=sc2.id,
                            status=PurchaseOrderStatus.pending)
        self.try_add_entity(po2)

        # side_effect advances PO status to posted so the while-True loop exits.
        def fake_post(claimed_pos, uname, worker_id, logger):
            for po in claimed_pos:
                po.status = PurchaseOrderStatus.posted
            db.session.commit()  # type: ignore

        mock_post.side_effect = fake_post

        post_purchase_orders.apply()

        # _post_claimed_pos must have been called once per subcustomer
        self.assertEqual(mock_post.call_count, 2)


class TestPostPurchaseOrdersLockContention(BaseTestCase):
    """Race condition: Worker B marks a PO as 'posting' while Worker A holds
    the advisory lock.  With GET_LOCK(0) Worker B gives up immediately and the
    PO is orphaned; with GET_LOCK(timeout>0) Worker B waits, acquires the lock
    after Worker A releases it, and processes the PO itself."""

    def setUp(self):
        super().setUp()
        db.create_all()

    def _register_lock_functions(self, always_fail=False):
        """Register GET_LOCK / RELEASE_LOCK on the SQLite connection.

        When *always_fail* is True, GET_LOCK always returns 0 (simulates a
        lock permanently held — equivalent to the current timeout=0 behaviour
        where the first attempt fails and there is no retry).

        When *always_fail* is False, GET_LOCK returns 0 for timeout==0 and 1
        for any positive timeout, simulating: non-blocking call fails; a
        blocking call with a positive timeout eventually succeeds."""
        with db.engine.connect() as conn:
            raw = conn.connection.dbapi_connection
            if always_fail:
                raw.create_function('GET_LOCK', 2, lambda name, timeout: 0)
            else:
                raw.create_function('GET_LOCK', 2,
                                    lambda name, timeout: 0 if timeout == 0 else 1)
            raw.create_function('RELEASE_LOCK', 1, lambda name: 1)

    def _make_pending_po(self):
        sc = Subcustomer(name='Lock Race', username='lockrace', password='pass')
        self.try_add_entity(sc)
        order = Order()
        self.try_add_entity(order)
        sub = Suborder(order_id=order.id, subcustomer_id=sc.id)
        self.try_add_entity(sub)
        po = PurchaseOrder(suborder=sub, customer_id=sc.id,
                           status=PurchaseOrderStatus.pending)
        self.try_add_entity(po)
        return po

    @patch('app.purchase.jobs._post_claimed_pos')
    def test_po_processed_when_lock_acquired_with_timeout(self, mock_post):
        """POST succeeds when GET_LOCK uses a positive timeout (the fix)."""
        po = self._make_pending_po()

        # GET_LOCK(name, 0) → 0 (fail); GET_LOCK(name, N>0) → 1 (success after wait)
        self._register_lock_functions(always_fail=False)

        def fake_post(claimed_pos, uname, worker_id, logger):
            for p in claimed_pos:
                p.status = PurchaseOrderStatus.posted
            db.session.commit()  # type: ignore

        mock_post.side_effect = fake_post

        post_purchase_orders.apply(kwargs={'po_id': po.id})

        db.session.refresh(po)
        self.assertEqual(po.status, PurchaseOrderStatus.posted,
                         "PO must be posted when the worker waits for the lock")
