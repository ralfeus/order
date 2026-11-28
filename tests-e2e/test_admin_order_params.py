'''
Browser tests of the order params table in the admin order details (/admin/orders).
'''
import pytest
from playwright.sync_api import BrowserContext, Page, expect

from app import db
from app.currencies.models import Currency
from app.models import Country
from app.orders.models.order import Order
from app.orders.models.order_status import OrderStatus
from app.shipping.models.shipping import Shipping, ShippingRate
from app.users.models.role import Role
from app.users.models.user import User

from conftest import PASSWORD_HASH, login


@pytest.fixture
def admin(app):
    user = User(username='admin', password_hash=PASSWORD_HASH, enabled=True,
                roles=[Role(name='admin')])
    db.session.add_all([
        Currency(code='KRW', name='Won', rate=1, base=True, enabled=True),
        Country(id='KR', name='Korea', currency_code='KRW', locale='ko-KR'),
        Shipping(id=1, name='Cargo', enabled=True),
        ShippingRate(shipping_method_id=1, destination='KR', weight=100000, rate=100),
        user,
    ])
    db.session.commit()
    return user


def _add_order(admin, params: dict[str, str]) -> str:
    order = Order(user=admin, status=OrderStatus.packed, country_id='KR',
                  shipping_method_id=1)
    db.session.add(order)
    db.session.commit()
    for name, value in params.items():
        order.params[name] = value
    db.session.commit()
    return order.id


def _open_details(context: BrowserContext, order_id: str) -> Page:
    login(context, 'admin')
    page = context.new_page()
    page.goto('/admin/orders')
    page.locator('#orders tbody tr', has_text=order_id) \
        .locator('td.details-control').click()
    return page


def test_params_with_nested_names_are_shown(context: BrowserContext, admin):
    order_id = _add_order(admin, {
        'eurocargo.shipment_url': 'https://eurocargo.test/shipments/TOKEN1',
        'eurocargo.shipment_token.1': 'TOKEN1',
    })
    page = _open_details(context, order_id)
    params = page.locator('.order-details #order-params')
    expect(params.locator('tr.dtrg-group')).to_have_text('eurocargo')
    expect(params.locator('tbody tr', has_text='shipment_url')) \
        .to_contain_text('https://eurocargo.test/shipments/TOKEN1')
    expect(params.locator('tbody tr', has_text='shipment_token.1')) \
        .to_contain_text('TOKEN1')


def test_two_part_params_are_shown(context: BrowserContext, admin):
    order_id = _add_order(admin, {'shipping.items': 'Item A|1|100\nItem B|2|200'})
    page = _open_details(context, order_id)
    params = page.locator('.order-details #order-params')
    expect(params.locator('tr.dtrg-group')).to_have_text('shipping')
    expect(params.locator('tbody tr', has_text='items')) \
        .to_contain_text('Item A|1|100')
