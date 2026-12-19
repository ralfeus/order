'''
Browser tests of the subcustomer check on the order form (/orders/new):
when the subcustomer field is left with a new value, its credentials are
validated and its center code is looked up. A newer check cancels the
previous one, so a stale response never overwrites the current result.
'''
import re

import pytest
from playwright.sync_api import BrowserContext, Page, Route, expect

from app import db
from app.currencies.models import Currency
from app.models import Country
from app.products.models import Product
from app.settings.models import Setting
from app.shipping.models.shipping import NoShipping, Shipping, ShippingRate
from app.users.models.user import User

from conftest import PASSWORD_HASH, login

VALIDATE_URL = '**/api/v1/order/subcustomer/validate'
CENTER_CODE_URL = '**/api/v1/order/subcustomer/center_code'


def _setup(check_subcustomers: str):
    db.session.add_all([
        Currency(code='KRW', name='Won', rate=1, base=True, enabled=True),
        Country(id='KR', name='Korea', currency_code='KRW', locale='ko-KR'),
        Shipping(id=1, name='Cargo', enabled=True),
        ShippingRate(shipping_method_id=1, destination='KR', weight=100000, rate=100),
        NoShipping(id=4, enabled=True),
        # Empty product list is a 404 and the form would never finish loading
        Product(id='0001', vendor='Atomy', name='Atomy 1', price=10, weight=10),
        Setting(key='order.new.check_subcustomers', value=check_subcustomers,
                default_value='1'),
        User(username='buyer', password_hash=PASSWORD_HASH, enabled=True),
    ])
    db.session.commit()


def _open_order_page(context: BrowserContext) -> Page:
    login(context, 'buyer')
    page = context.new_page()
    page.goto('/orders/new')
    page.wait_for_function('() => g_dictionaries_loaded.state() == "resolved"')
    expect(page.locator('.wait')).to_be_hidden()
    return page


@pytest.fixture
def order_page(context: BrowserContext) -> Page:
    _setup('1')
    return _open_order_page(context)


@pytest.fixture
def order_page_no_check(context: BrowserContext) -> Page:
    _setup('0')
    return _open_order_page(context)


class Held:
    '''Holds intercepted requests until the test answers them'''

    def __init__(self, page: Page, url: str):
        self.page = page
        self.routes: list[Route] = []
        page.route(url, lambda route: self.routes.append(route))

    def wait_for(self, count: int) -> list[Route]:
        _wait_until(self.page, lambda: len(self.routes) >= count,
                    f'Expected {count} requests')
        return self.routes

    @staticmethod
    def answer(route: Route, body: dict):
        try:
            route.fulfill(json=body)
        except Exception:
            # The page has aborted the request
            pass


def _wait_until(page: Page, condition, message='Condition not met'):
    '''Lets the page process events until the condition holds (max 5 s)'''
    for _ in range(100):
        if condition():
            return
        page.wait_for_timeout(50)
    raise AssertionError(message)


def _identity(page: Page):
    return page.locator('.subcustomer-identity').first


def _identity_spinner(page: Page):
    return page.locator('.subcustomer-identity + .spinner-border').first


def _center_code(page: Page):
    return page.locator('.subcustomer-center-code').first


def _center_code_spinner(page: Page):
    return page.locator('.subcustomer-center-code + .spinner-border').first


def _enter(page: Page, value: str):
    '''Types the value and leaves the field'''
    _identity(page).fill(value)
    _identity(page).press('Tab')


def _aborted_requests(page: Page) -> list[str]:
    aborted: list[str] = []
    page.on('requestfailed', lambda request: aborted.append(
        request.post_data_json['subcustomer']) if '/subcustomer/' in request.url else None)
    return aborted


def test_valid_subcustomer(order_page: Page):
    validation = Held(order_page, VALIDATE_URL)
    center_code = Held(order_page, CENTER_CODE_URL)

    _enter(order_page, '12345678, Mike, secret')

    [check] = validation.wait_for(1)
    assert check.request.post_data_json == {'subcustomer': '12345678, Mike, secret'}
    expect(_identity_spinner(order_page)).to_be_visible()
    Held.answer(check, {'result': 'success'})
    expect(_identity(order_page)).to_have_class(_contains('is-valid'))
    expect(_identity_spinner(order_page)).to_be_hidden()

    [lookup] = center_code.wait_for(1)
    expect(_center_code_spinner(order_page)).to_be_visible()
    Held.answer(lookup, {'result': 'success', 'center_code': 'C001'})
    expect(_center_code(order_page)).to_have_value('C001')
    expect(_center_code(order_page)).to_be_disabled()
    expect(_center_code_spinner(order_page)).to_be_hidden()


def test_invalid_subcustomer_shows_reason(order_page: Page):
    validation = Held(order_page, VALIDATE_URL)
    Held(order_page, CENTER_CODE_URL)

    _enter(order_page, '12345678, Mike, wrong')

    [check] = validation.wait_for(1)
    Held.answer(check, {'result': 'failure', 'message': 'Wrong password'})
    expect(_identity(order_page)).to_have_class(_contains('is-invalid'))
    expect(order_page.locator('.modal-body')).to_contain_text('Wrong password')
    expect(_identity_spinner(order_page)).to_be_hidden()


def test_new_check_cancels_previous(order_page: Page):
    aborted = _aborted_requests(order_page)
    validation = Held(order_page, VALIDATE_URL)
    center_code = Held(order_page, CENTER_CODE_URL)

    _enter(order_page, '11111111, Old, secret')
    validation.wait_for(1)
    center_code.wait_for(1)
    _enter(order_page, '22222222, New, secret')
    first_check, second_check = validation.wait_for(2)
    first_lookup, second_lookup = center_code.wait_for(2)
    assert second_check.request.post_data_json['subcustomer'] == '22222222, New, secret'

    _wait_until(order_page, lambda: len(aborted) >= 2)
    assert aborted == ['11111111, Old, secret'] * 2
    # Aborting the first check doesn't hide the spinner of the second one
    expect(_identity_spinner(order_page)).to_be_visible()
    expect(_center_code_spinner(order_page)).to_be_visible()

    Held.answer(second_check, {'result': 'success'})
    Held.answer(second_lookup, {'result': 'success', 'center_code': 'C002'})
    # Late answers of the cancelled checks are ignored
    Held.answer(first_check, {'result': 'failure', 'message': 'Stale'})
    Held.answer(first_lookup, {'result': 'success', 'center_code': 'C001'})

    expect(_identity(order_page)).to_have_class(_contains('is-valid'))
    expect(_identity_spinner(order_page)).to_be_hidden()
    expect(_center_code(order_page)).to_have_value('C002')
    expect(_center_code_spinner(order_page)).to_be_hidden()
    expect(order_page.locator('.modal-body')).not_to_contain_text('Stale')


def test_clearing_field_cancels_checks(order_page: Page):
    aborted = _aborted_requests(order_page)
    validation = Held(order_page, VALIDATE_URL)
    center_code = Held(order_page, CENTER_CODE_URL)

    _enter(order_page, '11111111, Old, secret')
    validation.wait_for(1)
    center_code.wait_for(1)
    _enter(order_page, '')

    _wait_until(order_page, lambda: len(aborted) >= 2)
    assert len(aborted) == 2
    order_page.wait_for_timeout(300)
    assert len(validation.routes) == 1
    assert len(center_code.routes) == 1
    expect(_identity_spinner(order_page)).to_be_hidden()
    expect(_center_code_spinner(order_page)).to_be_hidden()
    expect(_identity(order_page)).not_to_have_class(_contains('is-valid'))
    expect(_identity(order_page)).not_to_have_class(_contains('is-invalid'))


def test_center_code_looked_up_when_check_is_off(order_page_no_check: Page):
    page = order_page_no_check
    validation = Held(page, VALIDATE_URL)
    center_code = Held(page, CENTER_CODE_URL)

    _enter(page, '12345678, Mike, secret')

    [lookup] = center_code.wait_for(1)
    Held.answer(lookup, {'result': 'success', 'center_code': 'C001'})
    expect(_center_code(page)).to_have_value('C001')
    page.wait_for_timeout(300)
    assert validation.routes == []


def _contains(css_class: str):
    return re.compile(rf'(^|\s){re.escape(css_class)}(\s|$)')
