'''
Browser tests of the subcustomer validation in the purchase order creation
form (/admin/purchase/orders): a spinner is shown while the subcustomers are
validated, then the outcome. Changing the order or closing the form cancels
the running validation.
'''
import pytest
from playwright.sync_api import BrowserContext, Page, Route, expect

from conftest import login
# Shared fixtures of the PO creation form tests
from test_purchase_order_vendors import _add_order, admin  # noqa: F401

VALIDATE_URL = '**/api/v1/admin/purchase/order/validate'


class HeldValidations:
    '''Holds validation requests until the test answers them'''

    def __init__(self, page: Page):
        self.page = page
        self.routes: list[Route] = []
        self.aborted: list[str] = []
        page.route(VALIDATE_URL, lambda route: self.routes.append(route))
        page.on('requestfailed', lambda request: self.aborted.append(
            request.post_data_json['order_id']) if '/order/validate' in request.url else None)

    def wait_for(self, count: int) -> list[Route]:
        _wait_until(self.page, lambda: len(self.routes) >= count,
                    f'Expected {count} validation requests')
        return self.routes

    @staticmethod
    def answer(route: Route, body: dict, status: int = 200):
        try:
            route.fulfill(status=status, json=body)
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


@pytest.fixture
def form(context: BrowserContext, admin):  # noqa: F811
    '''Opens the PO creation form for an order and holds its validation'''
    def open_form(order_id: str) -> tuple[Page, HeldValidations]:
        login(context, 'po_admin')
        page = context.new_page()
        held = HeldValidations(page)
        page.goto(f'/admin/purchase/orders?action=create&order_id={order_id}')
        expect(page.locator('div.DTE')).to_be_visible()
        return page, held
    return open_form


def _message(page: Page):
    return page.locator('div.DTE .DTE_Form_Info')


def test_spinner_then_all_valid(form, admin):  # noqa: F811
    order_id = _add_order(admin, ['Atomy'])
    page, held = form(order_id)

    held.wait_for(1)
    # The form triggers several change events on opening: the order is
    # validated once
    page.wait_for_timeout(500)
    [validation] = held.routes
    assert validation.request.post_data_json['order_id'] == order_id
    expect(_message(page)).to_contain_text('Validating subcustomers')
    expect(_message(page).locator('img')).to_be_visible()

    HeldValidations.answer(validation, {'status': 'success', 'checked': 1})
    expect(_message(page)).to_have_text('All subcustomers are valid')
    expect(_message(page).locator('img')).to_have_count(0)


def test_invalid_subcustomers(form, admin):  # noqa: F811
    order_id = _add_order(admin, ['Atomy'])
    page, held = form(order_id)

    [validation] = held.wait_for(1)
    HeldValidations.answer(validation, {
        'status': 'error', 'checked': 2,
        'message': "Couldn't validate subcustomers: s1,<b>s2</b>"})
    # The message is shown as text, not as HTML
    expect(_message(page)).to_have_text("Couldn't validate subcustomers: s1,<b>s2</b>")
    expect(_message(page).locator('img')).to_have_count(0)


def test_no_subcustomers_to_validate(form, admin):  # noqa: F811
    order_id = _add_order(admin, ['AtomyAza'])
    page, held = form(order_id)

    [validation] = held.wait_for(1)
    HeldValidations.answer(validation, {'status': 'success', 'checked': 0})
    expect(_message(page)).to_have_text('No subcustomers to validate')


def test_request_error(form, admin):  # noqa: F811
    order_id = _add_order(admin, ['Atomy'])
    page, held = form(order_id)

    [validation] = held.wait_for(1)
    HeldValidations.answer(validation, {}, status=500)
    expect(_message(page)).to_have_text("Couldn't validate subcustomers: HTTP 500")


def test_order_change_cancels_validation(form, admin):  # noqa: F811
    first_order = _add_order(admin, ['Atomy'])
    second_order = _add_order(admin, ['Atomy'])
    page, held = form(first_order)
    held.wait_for(1)

    page.evaluate('id => g_create_editor.val("order_id", id)', second_order)

    first, second = held.wait_for(2)
    assert second.request.post_data_json['order_id'] == second_order
    _wait_until(page, lambda: held.aborted == [first_order], 'First validation not aborted')
    expect(_message(page)).to_contain_text('Validating subcustomers')

    HeldValidations.answer(second, {'status': 'success', 'checked': 1})
    # A late answer for the previous order is ignored
    HeldValidations.answer(first, {'status': 'error', 'checked': 1,
                                   'message': 'Stale'})
    expect(_message(page)).to_have_text('All subcustomers are valid')
    page.wait_for_timeout(300)
    expect(_message(page)).to_have_text('All subcustomers are valid')


def test_closing_form_cancels_validation(form, admin):  # noqa: F811
    order_id = _add_order(admin, ['Atomy'])
    page, held = form(order_id)
    [validation] = held.wait_for(1)

    page.evaluate('g_create_editor.close()')

    _wait_until(page, lambda: held.aborted == [order_id], 'Validation not aborted')
    HeldValidations.answer(validation, {'status': 'error', 'checked': 1,
                                        'message': 'Stale'})
    page.wait_for_timeout(300)
    assert 'Stale' not in (page.evaluate('g_create_editor.message()') or '')
