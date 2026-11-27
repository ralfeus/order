''' Deleting a purchase order removes its warehouse link through the ORM,
so the removal is audited '''
from sqlalchemy import select

from tests import BaseTestCase, db
from app.models.audit_log import AuditLog
from app.modules.warehouse.models import PurchaseOrderWarehouse, Warehouse
from app.orders.models.order import Order
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.purchase.models import PurchaseOrder, PurchaseOrderStatus
from app.purchase.signals import purchase_order_deleting


class TestPurchaseOrderWarehouseDeleteAudit(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        subcustomer = Subcustomer(name='Sub', username='sub01', password='p')
        order = Order()
        self.try_add_entities([subcustomer, order, Warehouse(id=1, name='Main')])
        suborder = Suborder(order_id=order.id, subcustomer_id=subcustomer.id)
        self.try_add_entity(suborder)
        po = PurchaseOrder(suborder=suborder, customer_id=subcustomer.id,
                           status=PurchaseOrderStatus.pending)
        self.try_add_entity(po)
        self.po_id = po.id
        self.try_add_entity(PurchaseOrderWarehouse(purchase_order_id=po.id, warehouse_id=1))

    def _delete_po(self):
        po = db.session.get(PurchaseOrder, self.po_id)
        purchase_order_deleting.send(po)
        db.session.delete(po)
        db.session.commit()

    def test_link_removed_and_audited(self):
        self._delete_po()
        self.assertIsNone(db.session.get(PurchaseOrderWarehouse, self.po_id))
        [row] = db.session.scalars(select(AuditLog).where(
            AuditLog.entity == 'purchase_order_warehouse',
            AuditLog.action == 'deleted')).all()
        self.assertEqual(row.entity_id, self.po_id)
        self.assertEqual(row.snapshot['warehouse_id'], 1)
        # related names only rows loaded in the session: the PO is, the warehouse isn't
        self.assertEqual(row.related, {'purchase_order': self.po_id})

    def test_purchase_order_without_link(self):
        db.session.delete(db.session.get(PurchaseOrderWarehouse, self.po_id))
        db.session.commit()
        self._delete_po()
        self.assertIsNone(db.session.get(PurchaseOrder, self.po_id))
