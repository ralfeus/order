''' Order model '''
from __future__ import annotations
from datetime import datetime
from decimal import Decimal
import logging
from functools import reduce
import os.path
from tempfile import _TemporaryFileWrapper, NamedTemporaryFile
from typing import Optional
import openpyxl
from openpyxl.styles import PatternFill

from sqlalchemy import Boolean, Column, Enum, DateTime, Numeric, ForeignKey, Integer, \
    String, func, or_, select
from sqlalchemy.ext.associationproxy import association_proxy
from sqlalchemy.orm import backref, relationship
from sqlalchemy.orm.attributes import InstrumentedAttribute
from sqlalchemy.orm import attribute_keyed_dict

from app import db
from app.currencies.models.currency import Currency
import app.invoices.models as i
import app.orders.models.suborder as so
import app.payments.models.payment_method as pm
from app.models.base import BaseModel
from app.models.country import Country
from app.orders.signals import sale_order_model_preparing
import app.purchase.models as p
from app.settings.models.setting import Setting
from app.shipping.models.shipping import Shipping
from app.users.models.user import User
from common.exceptions import OrderError, ShipmentNotReadyError, \
    UnfinishedOrderError

from .order_product import OrderProduct
from .order_status import OrderStatus

ORDER_ID = 'orders.id'
# Once the order is handed over for shipping its shipping method is fixed
SHIPPING_LOCKED_STATUSES = (OrderStatus.ready_to_ship, OrderStatus.shipped,
                            OrderStatus.at_warehouse, OrderStatus.shipment_is_paid)
# Statuses an order is handed over for shipping with; entering them requires
# the shipping method's is_ready_to_ship() consent
HANDOVER_STATUSES = (OrderStatus.ready_to_ship, OrderStatus.shipped)

class OrderBox(db.Model, BaseModel): # type: ignore
    ''' Specific box used in order '''
    __tablename__ = 'order_boxes'

    order_id: str = Column(String(16), ForeignKey(ORDER_ID))
    length: int = Column(Integer)
    width: int = Column(Integer)
    height: int = Column(Integer)
    weight: int = Column(Integer)
    quantity: int = Column(Integer)

    def to_dict(self):
        return {
            'length': self.length,
            'width': self.width,
            'height': self.height,
            'weight': self.weight,
            'quantity': self.quantity
        }

class Order(db.Model, BaseModel): # type: ignore
    ''' Sale order '''
    __tablename__ = 'orders'
    __id_pattern = 'ORD-{year}-{month:02d}-'
    service_fee = 0

    id = Column(String(16), primary_key=True, nullable=False)
    seq_num = Column(Integer)
    user_id = Column(Integer, ForeignKey('users.id'))
    user = relationship(User, foreign_keys=[user_id])
    invoice_id = Column(String(16), ForeignKey('invoices.id'))
    invoice: i.Invoice = relationship('Invoice', foreign_keys=[invoice_id], back_populates='orders') # type: ignore
    customer_name = Column(String(64))
    address = Column(String(256))
    city_eng: str = Column(String(128)) # type: ignore
    country_id: str = Column(String(2), ForeignKey('countries.id')) # type: ignore
    country: Country = relationship(Country, foreign_keys=[country_id]) # type: ignore
    zip = Column(String(15))
    phone = Column(String(64))
    email = Column(String(64))
    comment = Column(String(65536))
    boxes = relationship('OrderBox', lazy='select', cascade="all, delete-orphan")
    shipping_box_weight = Column(Integer())
    total_weight = Column(Integer(), default=0)
    total_weight_set_manually = Column(Boolean, default=False)
    shipping_method_id = Column(Integer, ForeignKey('shipping.id'))
    shipping: Shipping = relationship('Shipping', foreign_keys=[shipping_method_id]) # type: ignore
    subtotal_base_currency = Column(Integer(), default=0)
    subtotal_user_currency = Column(Numeric(10, 2), default=0)
    shipping_base_currency = Column(Integer(), default=0)
    shipping_user_currency = Column(Numeric(10, 2), default=0)
    total_base_currency = Column(Integer(), default=0)
    total_user_currency = Column(Numeric(10, 2), default=0)
    user_currency_code = Column(String(3), ForeignKey('currencies.code'), nullable=True)
    user_currency: Currency = relationship(Currency, foreign_keys=[user_currency_code])
    status = Column(Enum(OrderStatus), default='pending')
    tracking_id = Column(String(64))
    tracking_url:str = Column(String(256)) # type: ignore
    when_created = Column(DateTime)
    when_changed = Column(DateTime)
    purchase_date = Column(DateTime)
    purchase_date_sort = Column(DateTime, index=True,
        nullable=False, default=datetime(9999, 12, 31))
    suborders = relationship('Suborder', lazy='select', cascade='all, delete-orphan', back_populates='order')
    __order_products = relationship('OrderProduct', lazy='select')
    attached_order_id = Column(String(16), ForeignKey(ORDER_ID))
    attached_order = relationship('Order', remote_side=[id], back_populates='attached_orders')
    attached_orders = relationship('Order',
        foreign_keys=[attached_order_id], lazy='select', back_populates='attached_order')
    payment_method_id = Column(Integer(), ForeignKey('payment_methods.id'))
    payment_method: pm.PaymentMethod = relationship('PaymentMethod', foreign_keys=[payment_method_id]) # type: ignore
    transaction_id = Column(Integer(), ForeignKey('transactions.id'))
    transaction = relationship('Transaction', foreign_keys=[transaction_id], back_populates='order')
    params:dict[str, str] = association_proxy('order_params', 'value',
        creator=lambda k, v: OrderParam(name=k, value=v,
                                        when_created=datetime.now(),
                                        when_changed=datetime.now())
    )

    @property
    def order_products(self) -> list[OrderProduct]:
        ''' Returns aggregated list of order products for all suborders '''
        if len(self.suborders) > 0:
            return [order_product for suborder in self.suborders
                                  for order_product in suborder.order_products]
        return list(self.__order_products)

    @property
    def purchase_orders(self):
        ''' Returns list of purchase orders for all suborders '''
        from app.purchase.models.purchase_order import PurchaseOrder
        return PurchaseOrder.query.filter(
            PurchaseOrder.suborder_id.in_([suborder.id for suborder in self.suborders]))

    def set_purchase_date(self, value):
        self.purchase_date = value
        self.purchase_date_sort = value

    def set_status(self, value, actor):
        ''' Sets status of the order '''
        logger = logging.getLogger(f'set_status():{self.id}')
        if isinstance(value, str):
            value = OrderStatus[value.lower()]
        elif isinstance(value, int):
            value = OrderStatus(value)

        self._check_ready_to_ship(value)
        if value not in [OrderStatus.pending, OrderStatus.can_be_paid]:
            self.purchase_date_sort = datetime(9999, 12, 31)
        if value == OrderStatus.shipped:
            # Deduct points from user balance and mark order products as purchased
            from app.orders.models.order_product import OrderProductStatus
            unfinished_ops = []
            for suborder in self.suborders:
                for order_product in suborder.order_products:
                    if order_product.status not in [OrderProductStatus.unavailable,
                                                    OrderProductStatus.purchased]:
                        unfinished_ops.append("{} - {}: {}".format(
                            suborder.id, order_product.product_id, order_product.status
                        ))
            if len(unfinished_ops) > 0:
                raise UnfinishedOrderError(unfinished_ops)
            for ao in self.attached_orders:
                ao.set_status(value, actor)
            self.__pay(actor)
        old_status = self.status
        self.status = value
        if old_status == value:
            return
        from app.orders.signals import sale_order_status_changed
        sale_order_status_changed.send(self, old_status=old_status, new_status=value)

    def _check_ready_to_ship(self, new_status: OrderStatus):
        '''Raises ShipmentNotReadyError when the order is being handed over
        for shipping (moved to ready_to_ship or shipped from a status before
        that) and its shipping method says it isn't ready.
        Attached orders follow to shipped, so they are checked upfront too,
        before any of them is changed and paid.'''
        if new_status == OrderStatus.shipped:
            for ao in self.attached_orders:
                ao._check_ready_to_ship(new_status)
        if new_status not in HANDOVER_STATUSES \
                or self.status in SHIPPING_LOCKED_STATUSES \
                or self.shipping is None:
            return
        ready, reason = self.shipping.is_ready_to_ship(self)
        if not ready:
            raise ShipmentNotReadyError(
                f"Order {self.id} can't be set to {new_status.name}: {reason}")

    def set_shipping(self, shipping_method_id):
        '''Changes the order's shipping method.

        Raises OrderError when the order is already handed over for shipping
        (see SHIPPING_LOCKED_STATUSES) or when the shipping method doesn't
        exist.  Sends
        ``sale_order_shipping_changed`` only when the method actually changes.
        '''
        shipping_method_id = int(shipping_method_id)
        if self.shipping_method_id == shipping_method_id:
            return
        if self.status in SHIPPING_LOCKED_STATUSES:
            raise OrderError(
                f"Shipping method of the order {self.id} can't be changed "
                f"in status {self.status.name}")
        shipping = db.session.get(Shipping, shipping_method_id)
        if shipping is None:
            raise OrderError(f'No shipping method {shipping_method_id} was found')
        old_shipping = self.shipping
        self.shipping = shipping
        self.shipping_method_id = shipping_method_id
        from app.orders.signals import sale_order_shipping_changed
        sale_order_shipping_changed.send(self, old_shipping=old_shipping)

    @staticmethod
    def get_new_id():
        ''' Generates new seq_num and ID for the order '''
        today = datetime.now()
        today_prefix = Order.__id_pattern.format(year=today.year, month=today.month)
        last_order = db.session.query(Order.seq_num). \
            filter(Order.id.like(today_prefix + '%')). \
            order_by(Order.seq_num.desc()). \
            first()
        seq_num = last_order[0] + 1 if last_order else 1
        id = today_prefix + '{:04d}'.format(seq_num)
        return seq_num, id

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seq_num, self.id = self.get_new_id()

        self.total_weight = 0
        self.total_base_currency = 0
        self.when_created = datetime.now()

        attributes = [a[0] for a in type(self).__dict__.items()
                           if isinstance(a[1], InstrumentedAttribute)]
        for arg in kwargs:
            if arg in attributes:
                setattr(self, arg, kwargs[arg])
        # Here properties are set (attributes start with '__')
        if kwargs.get('shipping'):
            self.shipping = kwargs['shipping']
        if kwargs.get('status'):
            self.status = kwargs['status']
        self.service_fee = kwargs.get('service_fee', 0)

    def __repr__(self):
        return f"<Order: {self.id}>"

    def attach_orders(self, orders):
        if isinstance(orders, list) and len(orders) > 0:
            if isinstance(orders[0], Order):
                self.attached_orders = orders
            else:
                self.attached_orders = db.session.execute(
                    select(Order).where(Order.id.in_(orders))
                ).scalars().all()
        else:
            self.attached_orders = []

    def __pay(self, actor):
        logger = logging.getLogger('Order.__pay')
        from app.payments.models.transaction import Transaction
        #TODO: wrong approach
        if not self.total_base_currency:
            logger.debug("%s totals are undefined. Updating...", self.id)
            self.update_total()
        transaction = Transaction(
            amount=-self.total_base_currency,
            customer=self.user,
            user=actor,
            comment=f'Deduction for order {self.id}'
        )
        self.transaction = transaction
        db.session.add(transaction)

    def delete(self):
        for suborder in self.suborders:
            suborder.delete()
        # order_params go with the order (cascade delete-orphan), audited
        super().delete()

    @classmethod
    def get_filter(cls, base_filter, column = None, filter_value = None):
        if filter_value is None:
            return base_filter
        from .suborder import Suborder
        from app.invoices.models.invoice import Invoice
        from app.purchase.models.purchase_order import PurchaseOrder
        from app.users.models.user import User
        part_filter = f'%{filter_value}%'
        filter_values = filter_value.split(',')
        if column is None:
            return \
                base_filter.filter(or_(
                    cls.id.like(part_filter),
                    cls.customer_name.like(part_filter),
                    cls.user.has(User.username.like(part_filter)),
                    cls.comment.like(part_filter),
                    cls.status.like(part_filter),
                    cls.tracking_id.like(part_filter)
                ))
        if isinstance(column, str):
            if column == 'when_po_posted':
                return base_filter.filter(
                    PurchaseOrder.query.filter(
                        PurchaseOrder.suborder_id == Suborder.id,
                        func.date(PurchaseOrder.when_posted) == filter_value,
                        Suborder.order_id == Order.id).exists())
            elif column == 'invoice_export_id':
                if filter_value == 'NULL':
                    return base_filter.filter(Order.invoice == None)
                else:
                    return base_filter.filter(
                        Order.invoice.has(Invoice.export_id.like(part_filter)))
            else:
                return base_filter
        return \
            base_filter.filter(cls.country_id.in_(filter_values)) \
                if column.key == 'country' else \
            base_filter.filter(Order.payment_method_id.in_(filter_values)) \
                if column.key == 'payment_method' else \
            base_filter.filter(Order.shipping_method_id.in_(filter_values)) \
                if column.key == 'shipping' else \
            base_filter.filter(column.has(User.username.like(part_filter))) \
                if column.key == 'user' else \
            base_filter.filter(column.in_([OrderStatus[status]
                               for status in filter_values])) \
                if column.key == 'status' \
            else base_filter.filter(column.like(part_filter))

    def get_boxes_weight(self):
        return reduce(lambda acc, b: acc + b.weight * b.quantity, self.boxes, 0)

    def get_payee(self) -> Optional[p.Company]:
        return self.payment_method.payee if self.payment_method \
            else None
    
    def get_service_fee(self, currency: Optional[Currency]=None):
        return (self.service_fee * currency.rate) if currency else self.service_fee
    
    def _get_in_currency(self, base_amount, user_amount, currency: Optional[Currency]):
        '''Returns amount in the requested currency.
        Uses pre-computed user_amount if the currency matches order.user_currency_code,
        otherwise converts from base (KRW) on the fly.'''
        if not currency or currency.base:
            return base_amount
        if currency.code == self.user_currency_code and user_amount:
            return user_amount
        return round(base_amount * float(currency.rate), currency.decimal_places or 0)

    def get_shipping(self, currency: Optional[Currency]=None):
        ''' Returns shipping cost in currency provided '''
        return self._get_in_currency(self.shipping_base_currency, self.shipping_user_currency, currency)

    def get_subtotal(self, currency: Optional[Currency]=None):
        '''Returns subtotal of the order - sum of cost of all order products'''
        return self._get_in_currency(self.subtotal_base_currency, self.subtotal_user_currency, currency)

    def get_total(self, currency: Optional[Currency]=None):
        '''Returns total of the order - subtotal plus shipping costs plus service fee'''
        return self._get_in_currency(self.total_base_currency, self.total_user_currency, currency)

    def get_total_points(self):
        return reduce(
            lambda acc, sub: acc + sub.get_total_points(),
            self.suborders, 0)

    def is_editable(self):
        return self.status in [OrderStatus.draft]

    def need_to_update_total(self, payload):
        return len({'subtotal_base_currency', 'total_weight', 'shipping_base_currency', 'country', 'suborders'} &
                   set(payload.keys())) > 0

    def to_dict(self, details=False, partial=None):
        ''' Returns dictionary representation of the object ready to be JSONified '''
        def list_to_dict(key_list, value):
            if len(key_list) == 0:
                return value
            return {key_list[0]: list_to_dict(key_list[1:], value)}
        def merge(a, b, path=None):
            "merges b into a"
            if path is None: path = []
            for key in b:
                if key in a:
                    if isinstance(a[key], dict) and isinstance(b[key], dict):
                        merge(a[key], b[key], path + [str(key)])
                    elif a[key] == b[key]:
                        pass # same leaf value
                    else:
                        raise Exception('Conflict at %s' % '.'.join(path + [str(key)]))
                else:
                    a[key] = b[key]
            return a
        logger = logging.getLogger('Order.to_dict')
        from app.payments.models.payment import PaymentStatus
        from app.purchase.models.purchase_order import PurchaseOrder
        from .suborder import Suborder
        is_order_updated = False
        if not self.total_base_currency:
            logger.debug("%s totals are undefined. Updating...", self.id)
            self.update_total()
            is_order_updated = True
        if not self.total_user_currency and self.user_currency_code:
            logger.debug("%s total in user currency (%s) is undefined. Updating...",
                         self.id, self.user_currency_code)
            user_currency = db.session.get(Currency, self.user_currency_code)
            if user_currency and not user_currency.base:
                self.total_user_currency = self.total_base_currency * user_currency.rate
                is_order_updated = True
        if is_order_updated:
            db.session.commit()
        check_outsiders_setting = db.session.get(Setting, 'check_outsiders')
        need_to_check_outsiders = check_outsiders_setting.value == '1' \
            if check_outsiders_setting is not None else False
        posted_pos = (
            PurchaseOrder.query.join(Suborder)
                .filter(Suborder.order_id == self.id)
                .filter(PurchaseOrder.when_posted != None)
        )
        when_po_posted = db.session.execute(
            select(func.max(PurchaseOrder.when_posted)).select_from(posted_pos.subquery())
        ).scalar() \
            if posted_pos.count() == len(self.suborders) \
            else None

        # Issuing a signal to get module specific part of the order
        res = sale_order_model_preparing.send(self, details=details)
        ext_model = reduce(lambda acc, i: {**acc, **i}, [i[1] for i in res], {})

        result = {
            'id': self.id,
            'user': self.user.username if self.user else None,
            'customer_name': self.customer_name,
            'address': self.address,
            'city_eng': self.city_eng,
            'country': self.country.to_dict() if self.country else None,
            'zip': self.zip,
            'phone': self.phone,
            'email': self.email,
            'comment': self.comment,
            'invoice_id': self.invoice_id,
            'invoice': self.invoice.to_dict() if self.invoice is not None else None,
            'subtotal_base_currency': self.subtotal_base_currency,
            'subtotal_krw': self.subtotal_base_currency,
            'total_weight': self.total_weight,
            'shipping_box_weight': self.shipping_box_weight,
            'shipping_base_currency': self.shipping_base_currency,
            'shipping_krw': self.shipping_base_currency,
            'total': self.total_base_currency,
            'total_base_currency': self.total_base_currency,
            'total_krw': self.total_base_currency,
            'total_user_currency': float(self.total_user_currency) if self.total_user_currency else None,
            'total_cur1': float(self.total_user_currency) if self.total_user_currency else None,
            'total_cur2': float(self.total_user_currency) if self.total_user_currency else None,
            'user_currency_code': self.user_currency_code,
            'shipping': self.shipping.to_dict() if self.shipping else None,
            'boxes': [box.to_dict() for box in self.boxes],
            'status': self.status.name if self.status else None,
            'payment_method': self.payment_method.name \
                if self.payment_method else None,
            'payment_pending': self.status == OrderStatus.pending \
                and len([p for p in self.payments if p.status == PaymentStatus.pending]) > 0,
            'tracking_id': self.tracking_id if self.tracking_id else None,
            'tracking_url': self.tracking_url if self.tracking_url else None,
            'outsiders': [so.subcustomer.username + ":" + so.subcustomer.name
                          for so in self.suborders
                          if not so.is_for_internal()] \
                         if need_to_check_outsiders \
                         else [],
            'params': reduce(
                lambda acc, pair: 
                    merge(acc, list_to_dict(pair[0].split('.'), pair[1])),
                self.params.items(), {}),
            'purchase_date': self.purchase_date.strftime('%Y-%m-%d %H:%M:%S') \
                if self.purchase_date else None,
            'when_po_posted': when_po_posted.strftime('%Y-%m-%d %H:%M:%S') \
                if when_po_posted else None,
            'when_created': self.when_created.strftime('%Y-%m-%d %H:%M:%S') \
                if self.when_created else None,
            'when_changed': self.when_changed.strftime('%Y-%m-%d %H:%M:%S') \
                if self.when_changed else None,
            **ext_model
        }
        if details:
            result = {**result,
                'suborders': [so.to_dict() for so in self.suborders],
                'order_products': [op.to_dict() for op in self.order_products],
                'attached_orders': [o.to_dict() for o in self.attached_orders],
                'purchase_orders': [po.to_dict() for po in self.purchase_orders]
            }
        if (partial is not None):
            result = {k: result.get(k) for k in partial}
        return result

    def update_total(self):
        ''' Updates totals of the order '''
        from app.shipping.models.shipping import PostponeShipping, Shipping, NoShipping
        logger = logging.getLogger(self.id)
        logger.debug("Updating total")
        logger.debug("There are %s suborders", len(self.suborders))
        for suborder in self.suborders:
            suborder.update_total()
            logger.debug("The suborder %s:", suborder.id)
            logger.debug("\tLocal shipping (base): %s", suborder.local_shipping)
            logger.debug("\tSubtotal (base): %s", suborder.get_subtotal())
            logger.debug("\tTotal weight: %s", suborder.get_total_weight())

        order_weight = reduce(lambda acc, sub: acc + sub.get_total_weight(),
                              self.suborders, 0)
        logger.debug("Total order weight: %s", order_weight)
        attached_orders_weight = reduce(lambda acc, ao: acc + ao.total_weight,
                                        self.attached_orders, 0)
        logger.debug("Attached orders weight: %s", attached_orders_weight)
        if self.shipping is None:
            if self.shipping_method_id is not None:
                self.shipping = db.session.get(Shipping, self.shipping_method_id)
            else:
                self.shipping = NoShipping.query.first()
                if self.shipping is None:
                    self.shipping = NoShipping()
        logger.debug("Shipping: %s", self.shipping)
        if not self.total_weight_set_manually:
            self.total_weight = order_weight + attached_orders_weight
            self.shipping_box_weight = reduce(lambda acc, b: acc + b.weight,
                                            self.boxes, 0) \
                if len(self.boxes) > 0 \
                else self.shipping.get_box_weight(self.total_weight) \
                    if not isinstance(self.shipping, (NoShipping, PostponeShipping)) \
                    else 0
            logger.debug("Total weight (calculated): %s", self.total_weight)
            logger.debug("Box weight: %s", self.shipping_box_weight)
            logger.debug("Total weight (calculated) with box: %s",
                         self.total_weight + self.shipping_box_weight)
        else:
            self.shipping_box_weight = 0
            logger.debug("Total weight (set manually): %s", self.total_weight)
        # self.subtotal_krw = reduce(lambda acc, op: acc + op.price * op.quantity,
        #                            self.order_products, 0)
        self.subtotal_base_currency = reduce(
            lambda acc, sub: acc + sub.get_subtotal() + sub.local_shipping, self.suborders, 0)
        logger.debug("Subtotal: %s", self.subtotal_base_currency)

        user_currency = db.session.get(Currency, self.user_currency_code) if self.user_currency_code else None
        user_rate = float(user_currency.rate) if user_currency and not user_currency.base else None

        self.subtotal_user_currency = self.subtotal_base_currency * user_rate if user_rate is not None else 0

        self.shipping_base_currency = int(Decimal(self.shipping.get_shipping_cost(
            self.country.id if self.country else None,
            self.total_weight + self.shipping_box_weight)))
        logger.debug("Shipping (base): %s", self.shipping_base_currency)
        self.shipping_user_currency = self.shipping_base_currency * user_rate if user_rate is not None else 0
        logger.debug("Service fee: %s", self.service_fee)
        self.total_base_currency = self.subtotal_base_currency + self.shipping_base_currency + self.service_fee
        logger.debug("Total (base): %s", self.total_base_currency)
        self.total_user_currency = self.subtotal_user_currency + self.shipping_user_currency


    def get_order_excel(self) -> _TemporaryFileWrapper:
        '''Generates an invoice in excel format. Returns a temporary file object'''
        logger = logging.getLogger('Order.get_order_excel')
        if len(self.order_products) == 0:
            raise OrderError("The order has no products")
        if not self.total_base_currency:
            logger.debug("%s totals are undefined. Updating...", self.id)
            self.update_total()
        package_path = os.path.dirname(__file__) + '/..'
        suborder_fill = PatternFill(
            start_color='00FFFF00', end_color='00FFFF00', fill_type='solid')
        order_wb = openpyxl.open(f'{package_path}/templates/order_template.xlsx')
        ws = order_wb.worksheets[0]

        # Set order header
        ws.cell(2, 2, "\n".join([self.id] + [ao.id for ao in self.attached_orders]))
        ws.cell(2, 3, self.when_created.strftime('%Y-%m-%d'))
        ws.cell(4, 2, self.customer_name)
        ws.cell(5, 2, str(self.address) + '\n' + str(self.city_eng) + '\n' + str(self.zip))
        ws.cell(6, 2, self.phone)
        # Set currency rates
        ws.cell(8, 5, float(1 / db.session.get(Currency, 'EUR').rate))
        ws.cell(9, 5, float(1 / db.session.get(Currency, 'USD').rate))

        ws.cell(6, 6, self.subtotal_base_currency)
        ws.cell(6, 7, self.total_weight + self.shipping_box_weight)
        ws.cell(6, 8, self.shipping_base_currency)
        ws.cell(6, 9, self.total_base_currency)
        ws.cell(6, 13, reduce(lambda acc, op: acc + op.product.points,
                              self.order_products, 0))
        # Set shipping
        ws.cell(1, 6, self.shipping.name)
        ws.cell(1, 7, self.tracking_id)
        ws.cell(2, 6, self.country.name)
        # Set packaging
        ws.cell(11, 7, self.shipping_box_weight)

        # Set order product lines
        op_shipping = {}
        row = 11
        for suborder in self.suborders:
            if len(suborder.get_order_products()) == 0:
                continue
            row += 1
            suborder_row = row
            ws.merge_cells(f"B{row}:C{row}")
            for cell in ws[f'A{row}:M{row}'][0]:
                cell.fill = suborder_fill
            ws.cell(row, 2, f'{suborder.subcustomer.username}: {suborder.subcustomer.name}')
            ws.cell(row, 6, suborder.get_subtotal())
            ws.cell(row, 7, suborder.get_total_weight())
            # ws.cell(row, 8, suborder_shipping)
            ws.cell(row, 9, f'=F{row} + H{row}')
            ws.cell(row, 10, f'=I{row} / $E$8')
            ws.cell(row, 11, f'=I{row} / $E$9')
            ws.cell(row, 13, suborder.get_total_points())
            for op in suborder.get_order_products():
                row += 1
                op_shipping[row] = self._get_shipping_per_product(op)
                ws.cell(row, 1, op.product_id)
                ws.cell(row, 2, op.product.name_english)
                ws.cell(row, 3, op.product.name_russian)
                ws.cell(row, 4, op.quantity)
                ws.cell(row, 5, op.price)
                ws.cell(row, 6, op.price * op.quantity)
                ws.cell(row, 7, op.product.weight * op.quantity)
                ws.cell(row, 8, op_shipping[row])
                ws.cell(row, 9, ws.cell(row, 6).value + ws.cell(row, 8).value) # type: ignore
                ws.cell(row, 10, f'=I{row} / $E$8')
                ws.cell(row, 11, f'=I{row} / $E$9')
                ws.cell(row, 12, op.product.points)
                ws.cell(row, 13, op.product.points * op.quantity)
            if suborder.local_shipping != 0:
                row += 1
                ws.cell(row, 2, "Local shipping")
                ws.cell(row, 4, 1)
                ws.cell(row, 5, 2500)
                ws.cell(row, 6, 2500)
            ws.cell(suborder_row, 8, f'=SUM(H{suborder_row + 1}:H{row})')
        #TODO: Modify compensation to take into account attached orders
        # # Compensate rounding error
        if len(op_shipping) > 0 \
            and self.attached_order is None and len(self.attached_orders) == 0:
            diff = self.shipping_base_currency - \
                reduce(lambda acc, op_ship: acc + op_ship[1], op_shipping.items(), 0)
            if op_shipping.get(row) is None:
                row -= 1
            ws.cell(row, 8).value += diff
            ws.cell(row, 9).value += diff
        
        file = NamedTemporaryFile()
        order_wb.save(file.name)
        file.seek(0)
        return file

    def get_customs_label(self) -> tuple[_TemporaryFileWrapper, str]:
        '''Generates a customs label. Returns a temporary file object
        
        :returns tuple[_TemporaryFileWrapper, str]: tuple of label file 
            and file extension'''
        return self.shipping.get_customs_label(self)

    def _get_shipping_per_product(self, op):
        from app.shipping.models.shipping import PostponeShipping
        if isinstance(self.shipping, PostponeShipping):
            return self.attached_order._get_shipping_per_product(op)

        return round(self.shipping_base_currency / self.total_weight *
            op.product.weight * op.quantity) \
                if self.total_weight > 0 else \
                    round(self.shipping_base_currency / self.total_base_currency *
                        op.price * op.quantity)

class OrderParam(db.Model, BaseModel): # type: ignore
    '''Additional Order parameter'''
    __tablename__ = 'order_params'

    order_id = Column(String(16), ForeignKey(ORDER_ID))
    order = relationship('Order',
        backref=backref('order_params',
            collection_class=attribute_keyed_dict('name'),
            cascade='all, delete-orphan')
    )
    name = Column(String(128))
    value = Column(String(256))
