'''
Browser tests of loading an order from an Excel spreadsheet on the order form
(/orders/new)
'''
import pytest
from openpyxl import Workbook
from playwright.sync_api import BrowserContext, Page, expect

from app import db
from app.currencies.models import Currency
from app.models import Country
from app.products.models import Product
from app.shipping.models.shipping import NoShipping, Shipping, ShippingRate
from app.users.models.user import User

from conftest import PASSWORD_HASH, login


@pytest.fixture
def user(app):
    buyer = User(username='buyer', password_hash=PASSWORD_HASH, enabled=True)
    db.session.add_all([
        Currency(code='KRW', name='Won', rate=1, base=True, enabled=True),
        # Spreadsheet country 0 is loaded as 'korea'
        Country(id='korea', name='Korea', currency_code='KRW', locale='ko-KR'),
        Shipping(id=1, name='Cargo', enabled=True),
        ShippingRate(shipping_method_id=1, destination='korea', weight=100000, rate=100),
        NoShipping(id=4, enabled=True),
        Product(id='0001', vendor='Atomy', name='Atomy 1', price=10, weight=10),
        Product(id='0002', vendor='Atomy', name='Atomy 2', price=30, weight=10),
        buyer,
    ])
    db.session.commit()
    return buyer


@pytest.fixture
def order_file(tmp_path):
    '''Order spreadsheet with one subcustomer ordering 2 x 0001 and 1 x 0002'''
    wb = Workbook()
    ws = wb.active
    ws.title = 'Бланк'
    ws['B5'] = 'Buyer'
    ws['B6'] = 'Address'
    ws['B7'] = '123'
    ws['L1'] = 1
    ws['L2'] = 0
    ws['A12'] = '1'
    ws['B12'] = 'subcustomer, password'
    ws['A13'] = '0001'
    ws['B13'] = 'Atomy 1'
    ws['D13'] = 2
    ws['A14'] = '0002'
    ws['B14'] = 'Atomy 2'
    ws['D14'] = 1
    path = tmp_path / 'order.xlsx'
    wb.save(path)
    return path


def test_import_updates_totals(context: BrowserContext, user, order_file):
    '''Totals must reflect imported products without any further change'''
    login(context, 'buyer')
    page = context.new_page()
    page.goto('/orders/new')
    page.wait_for_function('() => g_dictionaries_loaded.state() == "resolved"')

    page.set_input_files('#excel', str(order_file))

    items = page.locator('tr.item .item-name')
    expect(items.nth(0)).to_contain_text('Atomy 1')
    expect(items.nth(1)).to_contain_text('Atomy 2')
    # Items cost is 2 x 10 + 1 x 30 = 50 plus local shipping
    page.wait_for_function(
        "() => $('#totalItemsCostKRW').data('value') - g_total_local_shipping == 50",
        timeout=5000)
