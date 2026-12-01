'''
Browser tests of the wait spinner on the order form (/orders/new):
it must stay visible until all requests of an operation are complete
'''
import pytest
from playwright.sync_api import BrowserContext, Page, Route, expect

from app import db
from app.currencies.models import Currency
from app.models import Country
from app.orders.models.order import Order
from app.orders.models.order_product import OrderProduct
from app.orders.models.order_status import OrderStatus
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.products.models import Product
from app.shipping.models.shipping import NoShipping, Shipping, ShippingRate
from app.users.models.user import User

from conftest import PASSWORD_HASH, login


@pytest.fixture
def user(app):
    buyer = User(username='buyer', password_hash=PASSWORD_HASH, enabled=True)
    db.session.add_all([
        Currency(code='KRW', name='Won', rate=1, base=True, enabled=True),
        Country(id='KR', name='Korea', currency_code='KRW', locale='ko-KR'),
        Country(id='UA', name='Ukraine', currency_code='KRW', locale='ko-KR'),
        Shipping(id=1, name='Cargo', enabled=True),
        ShippingRate(shipping_method_id=1, destination='KR', weight=100000, rate=100),
        ShippingRate(shipping_method_id=1, destination='UA', weight=100000, rate=200),
        NoShipping(id=4, enabled=True),
        # Empty product list is a 404 and the form would never finish loading
        Product(id='0001', vendor='Atomy', name='Atomy 1', price=10, weight=10),
        buyer,
    ])
    db.session.commit()
    return buyer


@pytest.fixture
def order_page(context: BrowserContext, user) -> Page:
    login(context, 'buyer')
    page = context.new_page()
    page.goto('/orders/new')
    page.wait_for_function('() => g_dictionaries_loaded.state() == "resolved"')
    expect(page.locator('.wait')).to_be_hidden()
    return page


def test_spinner_shown_until_shipping_rates_loaded(order_page: Page):
    '''Shipping methods and rates are loaded one after another.
    The spinner must not disappear between them'''
    held: list[Route] = []
    order_page.route('**/api/v1/shipping/rate/**', lambda route: held.append(route))

    with order_page.expect_request('**/api/v1/shipping/rate/**'):
        order_page.locator('#country').select_option('UA')

    expect(order_page.locator('.wait')).to_be_visible()

    for route in held:
        route.continue_()
    expect(order_page.locator('.wait')).to_be_hidden()


@pytest.fixture
def draft_order(user):
    '''Draft order of 3 subcustomers with one product each'''
    order = Order(id='ORD-DRAFT', user=user, status=OrderStatus.draft,
                  country_id='KR', shipping_method_id=1)
    db.session.add(order)
    for i in range(3):
        suborder = Suborder(order=order, subcustomer=Subcustomer(
            name=f'Sub {i}', username=f'S000{i}'))
        db.session.add(suborder)
        db.session.flush()
        db.session.add(OrderProduct(suborder=suborder, product_id='Atomy:0001', quantity=1))
    db.session.commit()
    return order.id


# Records items total each time the spinner gets hidden
RECORD_SPINNER_HIDING = '''
window.__hidden_with_totals = [];
document.addEventListener('DOMContentLoaded', () => {
    var spinner = document.querySelector('.wait');
    var visible = false;
    new MutationObserver(() => {
        var now_visible = spinner.style.display != 'none';
        if (visible && !now_visible) {
            window.__hidden_with_totals.push($('#totalItemsCostKRW').data('value'));
        }
        visible = now_visible;
    }).observe(spinner, {attributes: true, attributeFilter: ['style']});
});
'''


def test_spinner_shown_until_order_loaded(context: BrowserContext, user, draft_order):
    login(context, 'buyer')
    page = context.new_page()
    page.add_init_script(RECORD_SPINNER_HIDING)
    shipping_methods_requests = []
    page.on('request', lambda request: shipping_methods_requests.append(request.url)
            if '/api/v1/shipping/KR/' in request.url else None)

    page.goto(f'/orders/{draft_order}')

    expect(page.locator('tr.item .item-name')).to_have_count(3)
    page.wait_for_load_state('networkidle')
    expect(page.locator('.wait')).to_be_hidden()
    final_total = page.evaluate("$('#totalItemsCostKRW').data('value')")
    assert final_total >= 30
    hidden_with_totals = page.evaluate('window.__hidden_with_totals')
    assert hidden_with_totals[0] == final_total, \
        'spinner was hidden before the order was loaded'
    # Requested on form start, on clearing the form and after the order is loaded,
    # not after each subcustomer
    assert len(shipping_methods_requests) <= 3
