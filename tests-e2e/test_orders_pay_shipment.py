'''
Browser tests of the "Pay the shipment" button in the user's orders list
(/orders): it's shown whenever the order has a Eurocargo shipment URL,
regardless of the order status.
'''
import pytest
from playwright.sync_api import BrowserContext, Page, expect

from app import db
from app.currencies.models import Currency
from app.models import Country
from app.orders.models.order import Order
from app.orders.models.order_status import OrderStatus
from app.shipping.methods.eurocargo.models.eurocargo_shipping import (
    URL_PARAM, EurocargoShipping)
from app.shipping.models.shipping import Shipping, ShippingRate
from app.users.models.user import User

from conftest import PASSWORD_HASH, login

SHIPMENT_URL = 'http://eurocargo.test/shipments/abc123'


@pytest.fixture
def user(app):
    buyer = User(username='buyer', password_hash=PASSWORD_HASH, enabled=True)
    db.session.add_all([
        Currency(code='KRW', name='Won', rate=1, base=True, enabled=True),
        Country(id='KR', name='Korea', currency_code='KRW', locale='ko-KR'),
        Shipping(id=1, name='Cargo', enabled=True),
        EurocargoShipping(id=2, name='Eurocargo', enabled=True),
        ShippingRate(shipping_method_id=1, destination='KR', weight=100000, rate=100),
        ShippingRate(shipping_method_id=2, destination='KR', weight=100000, rate=0),
        buyer,
    ])
    db.session.commit()
    return buyer


def _add_order(user, status: OrderStatus, shipping_id: int,
               shipment_url: str | None = None) -> str:
    order = Order(user=user, status=status, country_id='KR',
                  shipping_method_id=shipping_id)
    db.session.add(order)
    db.session.commit()
    if shipment_url:
        order.params[URL_PARAM] = shipment_url
        db.session.commit()
    return order.id


def _pay_button(context: BrowserContext, order_id: str) -> tuple[Page, object]:
    login(context, 'buyer')
    page = context.new_page()
    page.goto('/orders/')
    row = page.locator('#orders tbody tr', has_text=order_id)
    expect(row).to_be_visible()
    return page, row.locator('.btn-pay-shipment')


@pytest.mark.parametrize('status', [
    OrderStatus.packed, OrderStatus.ready_to_ship, OrderStatus.shipped,
    OrderStatus.shipment_is_paid])
def test_button_shown_when_shipment_url_set(context, user, status):
    order_id = _add_order(user, status, 2, SHIPMENT_URL)
    _, button = _pay_button(context, order_id)
    expect(button).to_be_visible()


def test_button_hidden_without_shipment_url(context, user):
    order_id = _add_order(user, OrderStatus.shipped, 2)
    _, button = _pay_button(context, order_id)
    expect(button).to_have_count(0)


def test_button_hidden_for_other_shipping(context, user):
    order_id = _add_order(user, OrderStatus.shipped, 1)
    _, button = _pay_button(context, order_id)
    expect(button).to_have_count(0)


def test_button_opens_shipment_url_with_user(context, user):
    order_id = _add_order(user, OrderStatus.packed, 2, SHIPMENT_URL)
    page, button = _pay_button(context, order_id)
    page.route('http://eurocargo.test/**',
               lambda route: route.fulfill(status=200, body='ok'))
    button.click()
    page.wait_for_url(f'{SHIPMENT_URL}?user=buyer')
