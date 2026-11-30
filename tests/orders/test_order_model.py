"""
Tests for Order model currency methods (Subtask 1: DB Migration + Order Model Refactor)
"""
from tests import BaseTestCase, db
from app.currencies.models import Currency
from app.models.country import Country
from app.orders.models.order import Order
from app.orders.models.order_status import OrderStatus
from app.orders.models.order_product import OrderProduct
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.products.models import Product
from app.shipping.models.shipping import NoShipping, Shipping, ShippingRate
from app.users.models.user import User


class TestOrderModelCurrency(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        self.base_currency = Currency(code='KRW', rate=1, base=True)
        self.usd = Currency(code='USD', rate=0.001)   # 1 KRW = 0.001 USD
        self.eur = Currency(code='EUR', rate=0.0009)  # 1 KRW = 0.0009 EUR
        self.user = User(
            username='test_order_model_user',
            email='test_order_model@test.com',
            password_hash='pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576',
            enabled=True,
        )
        self.country = Country(id='KR', name='South Korea')
        self.no_shipping = NoShipping(id=999)
        self.try_add_entities([
            self.base_currency, self.usd, self.eur,
            self.user, self.country, self.no_shipping,
        ])

    def _make_order(self, user_currency_code='USD', total_base_currency=100000,
                    total_user_currency=100.0, shipping_base_currency=10000,
                    shipping_user_currency=10.0, subtotal_base_currency=90000,
                    subtotal_user_currency=90.0):
        """Helper to create an order with preset currency amounts."""
        order = Order(user=self.user, status=OrderStatus.pending)
        order.user_currency_code = user_currency_code
        order.total_base_currency = total_base_currency
        order.total_user_currency = total_user_currency
        order.shipping_base_currency = shipping_base_currency
        order.shipping_user_currency = shipping_user_currency
        order.subtotal_base_currency = subtotal_base_currency
        order.subtotal_user_currency = subtotal_user_currency
        self.try_add_entity(order)
        return order

    # --- get_total() tests ---

    def test_get_total_no_currency_returns_krw(self):
        """get_total() with no argument returns base (KRW) amount."""
        order = self._make_order(total_base_currency=100000, total_user_currency=100.0)
        self.assertEqual(order.get_total(), 100000)

    def test_get_total_base_currency_returns_krw(self):
        """get_total(base_currency) returns base (KRW) amount."""
        order = self._make_order(total_base_currency=100000, total_user_currency=100.0)
        self.assertEqual(order.get_total(self.base_currency), 100000)

    def test_get_total_matching_user_currency_returns_precomputed(self):
        """get_total() with currency matching order.user_currency_code returns stored amount."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=100.0)
        result = order.get_total(self.usd)
        self.assertEqual(result, 100.0)

    def test_get_total_arbitrary_currency_converts_from_krw(self):
        """get_total() with a currency different from order.user_currency_code converts on the fly."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=100.0)
        # EUR rate = 0.0009, so 100000 * 0.0009 = 90.0
        result = order.get_total(self.eur)
        self.assertAlmostEqual(float(result), 90.0, places=2)

    def test_get_total_none_user_currency_falls_back_to_conversion(self):
        """get_total() when stored user_currency amount is 0/None uses conversion."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=0)
        result = order.get_total(self.usd)
        # Falls back to conversion: 100000 * 0.001 = 100.0
        self.assertAlmostEqual(float(result), 100.0, places=2)

    # --- get_shipping() tests ---

    def test_get_shipping_no_currency_returns_krw(self):
        order = self._make_order(shipping_base_currency=10000, shipping_user_currency=10.0)
        self.assertEqual(order.get_shipping(), 10000)

    def test_get_shipping_base_currency_returns_krw(self):
        order = self._make_order(shipping_base_currency=10000, shipping_user_currency=10.0)
        self.assertEqual(order.get_shipping(self.base_currency), 10000)

    def test_get_shipping_user_currency_returns_precomputed(self):
        order = self._make_order(user_currency_code='USD', shipping_base_currency=10000, shipping_user_currency=10.0)
        self.assertEqual(order.get_shipping(self.usd), 10.0)

    def test_get_shipping_arbitrary_currency_converts(self):
        order = self._make_order(user_currency_code='USD', shipping_base_currency=10000, shipping_user_currency=10.0)
        result = order.get_shipping(self.eur)
        self.assertAlmostEqual(float(result), 9.0, places=2)

    # --- get_subtotal() tests ---

    def test_get_subtotal_no_currency_returns_krw(self):
        order = self._make_order(subtotal_base_currency=90000, subtotal_user_currency=90.0)
        self.assertEqual(order.get_subtotal(), 90000)

    def test_get_subtotal_base_currency_returns_krw(self):
        order = self._make_order(subtotal_base_currency=90000, subtotal_user_currency=90.0)
        self.assertEqual(order.get_subtotal(self.base_currency), 90000)

    def test_get_subtotal_user_currency_returns_precomputed(self):
        order = self._make_order(user_currency_code='USD', subtotal_base_currency=90000, subtotal_user_currency=90.0)
        self.assertEqual(order.get_subtotal(self.usd), 90.0)

    def test_get_subtotal_arbitrary_currency_converts(self):
        order = self._make_order(user_currency_code='USD', subtotal_base_currency=90000, subtotal_user_currency=90.0)
        result = order.get_subtotal(self.eur)
        self.assertAlmostEqual(float(result), 81.0, places=2)

    # --- to_dict() tests ---

    def test_to_dict_includes_user_currency_code(self):
        """to_dict() must include user_currency_code field."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=100.0)
        result = order.to_dict()
        self.assertIn('user_currency_code', result)
        self.assertEqual(result['user_currency_code'], 'USD')

    def test_to_dict_includes_total_user_currency(self):
        """to_dict() must include total_user_currency instead of total_cur1/total_cur2."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=100.0)
        result = order.to_dict()
        self.assertIn('total_user_currency', result)
        self.assertAlmostEqual(result['total_user_currency'], 100.0, places=2)

    def test_to_dict_includes_backward_compat_aliases(self):
        """to_dict() includes total_cur1/total_cur2 aliases for frontend backward compatibility."""
        order = self._make_order(user_currency_code='USD', total_base_currency=100000, total_user_currency=100.0)
        result = order.to_dict()
        self.assertIn('total_cur1', result)
        self.assertAlmostEqual(result['total_cur1'], 100.0, places=2)
        self.assertIn('total_cur2', result)
        self.assertAlmostEqual(result['total_cur2'], 100.0, places=2)
        self.assertIn('total_krw', result)
        self.assertEqual(result['total_krw'], 100000)

    # --- update_total() tests ---

    def test_update_total_stores_user_currency_amounts(self):
        """update_total() computes user_currency amounts using order.user_currency_code rate."""
        product = Product(id='T001', name='Test', price=10000, weight=100)
        self.try_add_entity(product)
        order = Order(user=self.user, status=OrderStatus.pending)
        order.user_currency_code = 'USD'
        order.country = self.country
        order.shipping = self.no_shipping
        self.try_add_entity(order)
        suborder = Suborder(order=order)
        self.try_add_entity(suborder)
        op = OrderProduct(suborder=suborder, product_id='T001', quantity=2)
        self.try_add_entity(op)

        order.update_total()

        # subtotal = 10000 * 2 = 20000 KRW + 2500 local shipping (below threshold) = 22500
        self.assertEqual(order.subtotal_base_currency, 22500)
        # subtotal_user_currency = 22500 * 0.001 = 22.5 USD
        self.assertAlmostEqual(float(order.subtotal_user_currency), 22.5, places=2)
        # NoShipping has no cost, so shipping = 0
        self.assertEqual(order.shipping_base_currency, 0)
        self.assertEqual(float(order.shipping_user_currency), 0.0)
        # total_base_currency = 22500
        self.assertEqual(order.total_base_currency, 22500)
        # total_user_currency = 22.5
        self.assertAlmostEqual(float(order.total_user_currency), 22.5, places=2)

    def test_update_total_base_currency_sets_zero_user_amounts(self):
        """update_total() when user_currency_code is base (KRW), user_currency amounts are 0."""
        product = Product(id='T002', name='Test2', price=10000, weight=100)
        self.try_add_entity(product)
        order = Order(user=self.user, status=OrderStatus.pending)
        order.user_currency_code = 'KRW'
        order.country = self.country
        order.shipping = self.no_shipping
        self.try_add_entity(order)
        suborder = Suborder(order=order)
        self.try_add_entity(suborder)
        op = OrderProduct(suborder=suborder, product_id='T002', quantity=1)
        self.try_add_entity(op)

        order.update_total()

        # subtotal = 10000 + 2500 local shipping (below 30000 threshold) = 12500
        self.assertEqual(order.subtotal_base_currency, 12500)
        # Base currency — user_currency amounts should be 0 (no conversion needed)
        self.assertEqual(float(order.subtotal_user_currency), 0.0)
        self.assertEqual(float(order.total_user_currency), 0.0)


class TestOrderSetShipping(BaseTestCase):
    '''Order.set_shipping(): status lock and shipping_changed signal'''

    def setUp(self):
        super().setUp()
        db.create_all()
        self.user = User(
            username='test_set_shipping_user',
            email='test_set_shipping@test.com',
            password_hash='pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576',
            enabled=True,
        )
        self.shipping1 = Shipping(id=1, name='Shipping1')
        self.shipping2 = Shipping(id=2, name='Shipping2')
        self.try_add_entities([self.user, self.shipping1, self.shipping2])
        self.received = []
        from app.orders.signals import sale_order_shipping_changed
        self.signal = sale_order_shipping_changed
        self.signal.connect(self._on_changed)

    def tearDown(self):
        self.signal.disconnect(self._on_changed)
        super().tearDown()

    def _on_changed(self, order, **kwargs):
        self.received.append((order, kwargs.get('old_shipping')))

    def _order(self, status):
        order = Order(user=self.user, status=status, shipping=self.shipping1)
        self.try_add_entity(order)
        return order

    def test_change_sends_signal_with_old_shipping(self):
        order = self._order(OrderStatus.packed)
        order.set_shipping(2)
        self.assertEqual(order.shipping_method_id, 2)
        self.assertIs(order.shipping, self.shipping2)
        self.assertEqual(self.received, [(order, self.shipping1)])

    def test_same_shipping_as_string_is_no_change(self):
        order = self._order(OrderStatus.packed)
        order.set_shipping('1')
        self.assertEqual(order.shipping_method_id, 1)
        self.assertEqual(self.received, [])

    def test_change_blocked_once_handed_over_for_shipping(self):
        from common.exceptions import OrderError
        for status in (OrderStatus.ready_to_ship, OrderStatus.shipped,
                       OrderStatus.at_warehouse, OrderStatus.shipment_is_paid):
            with self.subTest(status=status):
                order = self._order(status)
                with self.assertRaises(OrderError):
                    order.set_shipping(2)
                self.assertEqual(order.shipping_method_id, 1)
        self.assertEqual(self.received, [])

    def test_same_shipping_allowed_when_locked(self):
        order = self._order(OrderStatus.shipped)
        order.set_shipping(1)
        self.assertEqual(self.received, [])

    def test_change_allowed_in_other_statuses(self):
        for status in (OrderStatus.pending, OrderStatus.po_created,
                       OrderStatus.packed):
            with self.subTest(status=status):
                order = self._order(status)
                order.set_shipping(2)
                self.assertEqual(order.shipping_method_id, 2)

    def test_unknown_shipping_rejected(self):
        from common.exceptions import OrderError
        order = self._order(OrderStatus.pending)
        with self.assertRaises(OrderError):
            order.set_shipping(12345)
        self.assertEqual(order.shipping_method_id, 1)


class TestOrderStatusChangedSignal(BaseTestCase):
    '''Order.set_status() → sale_order_status_changed, and on_status_change()'''

    def setUp(self):
        super().setUp()
        db.create_all()
        self.user = User(
            username='test_status_signal_user',
            email='test_status_signal@test.com',
            password_hash='pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576',
            enabled=True,
        )
        self.try_add_entities([self.user, NoShipping(id=999)])
        from app.orders.signals import sale_order_status_changed
        self.signal = sale_order_status_changed
        self.receivers = []
        self.received = []

    def tearDown(self):
        for receiver in self.receivers:
            self.signal.disconnect(receiver)
        super().tearDown()

    def _record(self, order, old_status=None, new_status=None, **_extra):
        self.received.append((order, old_status, new_status))

    def _connect(self, **filters):
        from app.orders.signals import on_status_change
        self.receivers.append(on_status_change(self._record, **filters))

    def _order(self, status=OrderStatus.po_created):
        order = Order(user=self.user, status=status)
        self.try_add_entity(order)
        return order

    def test_change_sends_old_and_new_status(self):
        self._connect()
        order = self._order()
        order.set_status(OrderStatus.packed, self.user)
        self.assertEqual(self.received,
                         [(order, OrderStatus.po_created, OrderStatus.packed)])

    def test_same_status_sends_nothing(self):
        self._connect()
        order = self._order(OrderStatus.packed)
        order.set_status(OrderStatus.packed, self.user)
        self.assertEqual(self.received, [])

    def test_first_status_of_new_order_has_no_old_status(self):
        self._connect()
        order = Order(user=self.user)
        order.set_status(OrderStatus.pending, self.user)
        self.assertEqual(self.received, [(order, None, OrderStatus.pending)])

    def test_string_status_is_converted(self):
        self._connect()
        order = self._order()
        order.set_status('packed', self.user)
        self.assertEqual(self.received,
                         [(order, OrderStatus.po_created, OrderStatus.packed)])

    def test_filter_by_to_status(self):
        self._connect(to_status=OrderStatus.packed)
        order = self._order()
        order.set_status(OrderStatus.can_be_paid, self.user)
        order.set_status(OrderStatus.packed, self.user)
        self.assertEqual(self.received,
                         [(order, OrderStatus.can_be_paid, OrderStatus.packed)])

    def test_filter_by_from_status(self):
        self._connect(from_status=OrderStatus.ready_to_ship)
        order = self._order(OrderStatus.packed)
        order.set_status(OrderStatus.ready_to_ship, self.user)
        order.set_status(OrderStatus.packed, self.user)
        self.assertEqual(self.received,
                         [(order, OrderStatus.ready_to_ship, OrderStatus.packed)])

    def test_filter_by_from_and_to_status(self):
        self._connect(from_status=OrderStatus.ready_to_ship,
                      to_status=OrderStatus.packed)
        order = self._order(OrderStatus.po_created)
        order.set_status(OrderStatus.packed, self.user)        # wrong from
        order.set_status(OrderStatus.ready_to_ship, self.user)  # wrong to
        order.set_status(OrderStatus.packed, self.user)        # match
        self.assertEqual(self.received,
                         [(order, OrderStatus.ready_to_ship, OrderStatus.packed)])

    def test_helper_receiver_survives_garbage_collection(self):
        import gc
        from app.orders.signals import on_status_change
        received = []
        self.receivers.append(on_status_change(
            lambda order, **kw: received.append(kw['new_status']),
            to_status=OrderStatus.packed))
        gc.collect()
        self._order().set_status(OrderStatus.packed, self.user)
        self.assertEqual(received, [OrderStatus.packed])

    def test_helper_receiver_can_be_disconnected(self):
        from app.orders.signals import on_status_change
        receiver = on_status_change(self._record)
        self.signal.disconnect(receiver)
        self._order().set_status(OrderStatus.packed, self.user)
        self.assertEqual(self.received, [])

    def test_helper_same_subscription_connected_once(self):
        '''A second registration (e.g. a second create_app()) must not double
        side effects like shipment creation or stock deduction.'''
        from app.orders.signals import on_status_change
        first = on_status_change(self._record, to_status=OrderStatus.packed)
        second = on_status_change(self._record, to_status=OrderStatus.packed)
        self.receivers.append(first)
        self.assertIs(first, second)
        self._order().set_status(OrderStatus.packed, self.user)
        self.assertEqual(len(self.received), 1)


class TestOrderReadyToShipGuard(BaseTestCase):
    '''Order.set_status() asks Shipping.is_ready_to_ship() before handing
    the order over for shipping'''

    def setUp(self):
        super().setUp()
        db.create_all()
        self.user = User(
            username='test_ready_to_ship_user',
            email='test_ready_to_ship@test.com',
            password_hash='pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576',
            enabled=True,
        )
        self.shipping = Shipping(id=1, name='Shipping1')
        self.try_add_entities([self.user, self.shipping])
        from unittest.mock import patch
        self.check = patch.object(Shipping, 'is_ready_to_ship',
                                  autospec=True,
                                  return_value=(False, 'not ready')).start()
        self.addCleanup(patch.stopall)

    def _order(self, status, shipping=None):
        order = Order(user=self.user, status=status,
                      shipping=shipping or self.shipping)
        self.try_add_entity(order)
        return order

    def test_base_shipping_is_always_ready(self):
        from unittest.mock import patch
        patch.stopall()
        order = self._order(OrderStatus.packed)
        self.assertEqual(self.shipping.is_ready_to_ship(order), (True, ''))
        order.set_status(OrderStatus.ready_to_ship, self.user)
        self.assertEqual(order.status, OrderStatus.ready_to_ship)

    def test_handover_from_earlier_status_blocked(self):
        from common.exceptions import ShipmentNotReadyError, OrderError
        for old in (OrderStatus.pending, OrderStatus.po_created,
                    OrderStatus.packed, OrderStatus.cancelled):
            for new in (OrderStatus.ready_to_ship, OrderStatus.shipped):
                with self.subTest(old=old, new=new):
                    order = self._order(old)
                    with self.assertRaises(ShipmentNotReadyError) as ctx:
                        order.set_status(new, self.user)
                    self.assertIsInstance(ctx.exception, OrderError)
                    self.assertIn('not ready', str(ctx.exception))
                    self.assertEqual(order.status, old)

    def test_handover_allowed_when_ready(self):
        self.check.return_value = (True, '')
        order = self._order(OrderStatus.packed)
        order.set_status(OrderStatus.ready_to_ship, self.user)
        self.assertEqual(order.status, OrderStatus.ready_to_ship)
        self.check.assert_called_once_with(self.shipping, order)

    def test_ready_to_ship_to_shipped_not_checked(self):
        from unittest.mock import patch
        order = self._order(OrderStatus.ready_to_ship)
        with patch.object(Order, '_Order__pay'):
            order.set_status(OrderStatus.shipped, self.user)
        self.assertEqual(order.status, OrderStatus.shipped)
        self.check.assert_not_called()

    def test_other_transitions_not_checked(self):
        order = self._order(OrderStatus.po_created)
        order.set_status(OrderStatus.packed, self.user)
        self.assertEqual(order.status, OrderStatus.packed)
        self.check.assert_not_called()

    def test_order_without_shipping_not_checked(self):
        order = Order(user=self.user, status=OrderStatus.packed)
        self.try_add_entity(order)
        order.set_status(OrderStatus.ready_to_ship, self.user)
        self.assertEqual(order.status, OrderStatus.ready_to_ship)
        self.check.assert_not_called()

    def test_blocked_shipped_does_not_pay(self):
        from unittest.mock import patch
        from common.exceptions import ShipmentNotReadyError
        order = self._order(OrderStatus.packed)
        with patch.object(Order, '_Order__pay') as pay:
            with self.assertRaises(ShipmentNotReadyError):
                order.set_status(OrderStatus.shipped, self.user)
            pay.assert_not_called()

    def test_unready_attached_order_blocks_before_any_change(self):
        from unittest.mock import patch
        from common.exceptions import ShipmentNotReadyError
        other = Shipping(id=2, name='Shipping2')
        self.try_add_entity(other)
        self.check.side_effect = lambda shipping, order: \
            (shipping is self.shipping, 'attached not ready')
        main = self._order(OrderStatus.ready_to_ship)
        attached = self._order(OrderStatus.packed, shipping=other)
        main.attached_orders = [attached]
        with patch.object(Order, '_Order__pay') as pay:
            with self.assertRaises(ShipmentNotReadyError) as ctx:
                main.set_status(OrderStatus.shipped, self.user)
            pay.assert_not_called()
        self.assertIn('attached not ready', str(ctx.exception))
        self.assertEqual(main.status, OrderStatus.ready_to_ship)
        self.assertEqual(attached.status, OrderStatus.packed)
