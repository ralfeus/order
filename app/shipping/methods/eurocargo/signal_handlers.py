'''Signal handlers for EurocargoShipping.

Handlers only decide *whether* to act on a signal; the shipment operations
themselves live in ``EurocargoShipping``.
'''
import logging

from app.orders.models.order_status import OrderStatus

from .models.eurocargo_shipping import EurocargoShipping

logger = logging.getLogger(__name__)


def on_sale_order_packed(order, old_status=None, new_status=None, **_extra):
    '''When a EurocargoShipping order is packed or ready to ship or shipped,
    create one shipment per physical box in eurocargo_management unless it's
    already created.  No carrier or cost is set at this point: the customer
    chooses a carrier on the Eurocargo payment page, and Eurocargo prices both
    legs itself.

    For ready_to_ship / shipped transitions the shipment is created only when
    the order skipped the packed step entirely (old_status < packed).  If the
    order already passed through packed the packed handler was (or should have
    been) responsible.
    '''
    if not isinstance(order.shipping, EurocargoShipping):
        return
    if EurocargoShipping.has_shipment(order):
        logger.info('Eurocargo shipment for order %s already exists, not creating',
                    order.id)
        return
    if new_status in (OrderStatus.ready_to_ship, OrderStatus.shipped):
        if old_status is not None and old_status.value >= OrderStatus.packed.value:
            logger.info('Order %s already reached packed, skipping shipment creation on %s',
                        order.id, new_status)
            return
    order.shipping.consign(order)


def on_sale_order_boxes_changed(order, **_extra):
    '''Create a Eurocargo shipment when boxes are configured on an order that is
    already packed (or further along) but has no shipment yet.

    This covers the common case where the operator sets the status to packed
    first and configures boxes afterwards.
    '''
    if not isinstance(order.shipping, EurocargoShipping):
        return
    if EurocargoShipping.has_shipment(order):
        return
    if order.status is None or order.status.value < OrderStatus.packed.value:
        return
    order.shipping.consign(order)


def on_sale_order_shipping_changed(order, old_shipping=None, **_extra):
    '''Keep Eurocargo in line with the order's new shipping method.

    * Not Eurocargo any more: every existing shipment is deleted.  The
      shipping method can't change once the order is handed over for
      shipping, so a paid or received shipment never gets here.
    * Changed to Eurocargo on a packed order without a shipment: shipments
      are created, as if the order was packed now.
    '''
    if not isinstance(order.shipping, EurocargoShipping):
        if EurocargoShipping.has_shipment(order):
            EurocargoShipping.delete_shipments(order)
        return
    if order.status == OrderStatus.packed and not EurocargoShipping.has_shipment(order):
        order.shipping.consign(order)
