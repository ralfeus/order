import logging
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from lxml.etree import fromstring
from patchright.sync_api import TimeoutError as PlaywrightTimeoutError
from tests import BaseTestCase
from flask import current_app

from app import db
from app.addresses.models import Address
from app.orders.models.order import Order
from app.orders.models.order_product import OrderProduct
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
import app.products.models as pr
import app.purchase.models as p
from app.purchase.models.vendors.atomy_quick import (
    AFFILIATED_BRANCH_PATTERN,
    AffiliatedBranchError,
    AtomyQuick,
    MESSAGE_INACTIVE,
    MESSAGE_REGISTRATION_NEEDED,
    MESSAGE_REFUND_DEPOSITOR,
    URL_BASE,
    close_notices,
    confirm_password_if_required,
    masked_text_pattern,
    remove_stale_profile_singletons,
    select_address,
    solve_turnstile,
    try_click,
    update_address,
    wait_for_address_form_closed,
)
from app.users.models import Role, User
from common.exceptions import AtomyLoginError, ProductNotAvailableError, PurchaseOrderError


# ---------------------------------------------------------------------------
# Mock helpers for HTTP / HTML responses used by multiple tests
# ---------------------------------------------------------------------------

def invoke_curl(url, **kwargs) -> tuple[str, str]:
    url_parts = {
        '/goods/goodsResult': f'''
            <html>
                <input id="goodsInfo_0" data-goodsinfo="{{\\"goodsNo\\": \\"000000\\"}}" />
                {'<button option-role="" />' if '000002' in (kwargs.get('raw_data') or '') else ''}
            </html>''',
        '/order/finish': 'saleNum: 000, ipgumAccountNo: 456, ipgumAmt: 000',
        # CSS selector used is "div.my_odr_gds>ul>li" – <ul> must be present
        '/mypage/orderList': '''
            <div class="my_odr_gds">
                <ul>
                <li>
                    <input type="hidden" name="hSaleNum" value="7012504030031927"/>
                    <span class="m-stat">Shipping</span>
                </li>
                </ul>
            </div>''',
    }

    for url_part, response in url_parts.items():
        if url_part in url:
            return response, "HTTP/2 200 OK"
    return "", "HTTP/2 200 OK"


def get_html(url, **kwargs):
    return fromstring(invoke_curl(url, **kwargs)[0])


# ---------------------------------------------------------------------------
# Playwright mock – used by TestPurchaseOrdersVendorAtomyQuick
# ---------------------------------------------------------------------------

def _build_playwright_mock():
    """Build a sync_playwright mock where every locator().count() returns 0
    and locator().page refers back to the page so remove_popup() works."""
    page = MagicMock()
    page.video = MagicMock()

    locator = MagicMock()
    locator.count.return_value = 0
    locator.is_disabled.return_value = False
    locator.page = page           # KEY: lets remove_popup() do object.page.locator().count()

    page.locator.return_value = locator
    page.evaluate.return_value = True  # __is_product_allowed always returns True

    wff = MagicMock()
    wff.json_value.return_value = 'form_gone'   # login succeeds, no alert
    page.wait_for_function.return_value = wff

    context = MagicMock()
    context.pages = [page]
    context.new_page.return_value = page

    browser = MagicMock()
    browser.new_context.return_value = context

    ctx = MagicMock()
    ctx.chromium.launch_persistent_context.return_value = context
    ctx.chromium.connect.return_value = browser
    ctx.chromium.connect_over_cdp.return_value = browser

    pw = MagicMock()
    pw.return_value.__enter__.return_value = ctx
    pw.return_value.__exit__.return_value = False
    return pw


_PW_MOCK = _build_playwright_mock()

# Reusable product mock: returns a quantity-input locator + product info dict
_PRODUCT_OK_MOCK = MagicMock(
    return_value=(MagicMock(), {"goodsNo": "000000", "isIndividualDelivery": "0"})
)


# ---------------------------------------------------------------------------
# Main purchase-order tests
# ---------------------------------------------------------------------------

@patch("app.purchase.models.vendors.atomy_quick.sync_playwright", _PW_MOCK)
@patch("app.purchase.models.vendors.atomy_quick.expect", MagicMock())
@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestPurchaseOrdersVendorAtomyQuick(BaseTestCase):

    def setUp(self):
        super().setUp()
        db.create_all()

        admin_role = Role(name="admin")
        self.user = User(
            username="user1_test_po_api",
            email="root_test_po_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
        )
        self.admin = User(
            username="root_test_po_api",
            email="root_test_po_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
            roles=[admin_role],
        )
        self.try_add_entities([
            self.user, self.admin, admin_role,
            pr.Product(id="000000", name="Test product", price=10, weight=10),
            pr.Product(id="000002", name="Unavailable option", price=10, weight=10),
        ])

        # Patch every private method that touches the real browser so tests
        # exercise orchestration logic only; __get_product_by_id is patched
        # per-test to allow differentiated product behaviour.
        self._browser_patches = [
            patch.object(AtomyQuick, '_AtomyQuick__login'),
            patch.object(AtomyQuick, '_AtomyQuick__init_quick_order'),
            patch.object(AtomyQuick, '_AtomyQuick__set_purchase_date'),
            patch.object(AtomyQuick, '_AtomyQuick__register_cart', return_value={}),
            patch.object(AtomyQuick, '_AtomyQuick__set_receiver_mobile'),
            patch.object(AtomyQuick, '_AtomyQuick__check_affiliated_branch_notice'),
            patch.object(AtomyQuick, '_AtomyQuick__set_receiver_name'),
            patch.object(AtomyQuick, '_AtomyQuick__set_receiver_address'),
            patch.object(AtomyQuick, '_AtomyQuick__set_local_shipment'),
            patch.object(AtomyQuick, '_AtomyQuick__set_payment_params'),
            patch.object(AtomyQuick, '_AtomyQuick__set_tax_info'),
            patch.object(AtomyQuick, '_AtomyQuick__submit_order',
                         return_value=('000', '456', '000')),
        ]
        for bp in self._browser_patches:
            bp.start()

    def tearDown(self):
        for bp in self._browser_patches:
            bp.stop()
        return super().tearDown()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_po(self, product_id="000000"):
        subcustomer = Subcustomer(username="s1", password="p1")
        order = Order()
        so = Suborder(order)
        op = OrderProduct(suborder=so, product_id=product_id, quantity=10)
        company = p.Company(bank_id="32")
        po = p.PurchaseOrder(
            so,
            customer=subcustomer,
            company=company,
            contact_phone="010-1234-1234",
            payment_phone="010-1234-1234",
            address=Address(address_1="", address_2=""),
        )
        self.try_add_entities([order, so, op, po, company])
        return db.session.get(p.PurchaseOrder, po.id)

    # ------------------------------------------------------------------
    # Tests
    # ------------------------------------------------------------------

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order(self):
        po = self._make_po("000000")
        res = AtomyQuick(config=current_app.config).post_purchase_order(po)
        self.assertEqual(res[0].payment_account, "456")

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_cleans_stale_profile_singletons(self):
        with TemporaryDirectory() as data_dir:
            profile_dir = os.path.join(data_dir, 'browser_profiles', 's1')
            os.makedirs(profile_dir)
            for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                os.symlink('old-container-34', os.path.join(profile_dir, name))
            po = self._make_po("000000")
            config = dict(current_app.config)
            config['DATA_PATH'] = data_dir
            AtomyQuick(config=config).post_purchase_order(po)
            for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                self.assertFalse(
                    os.path.lexists(os.path.join(profile_dir, name)), name)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id',
                  new=MagicMock(side_effect=ProductNotAvailableError("000000", "Out of stock")))
    def test_post_purchase_order_unavailable_product(self):
        po = self._make_po("000000")
        with self.assertRaises(PurchaseOrderError):
            AtomyQuick(config=current_app.config).post_purchase_order(po)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_exempted_product(self):
        self.try_add_entities([
            pr.Product(id="000001", name="Test product 1", price=10, weight=10, purchase=False),
        ])
        subcustomer = Subcustomer(username="s1", password="p1")
        order = Order()
        so = Suborder(order)
        op = OrderProduct(suborder=so, product_id="000000", quantity=10)
        op1 = OrderProduct(suborder=so, product_id="000001", quantity=10)
        company = p.Company(bank_id="32")
        po = p.PurchaseOrder(
            so,
            customer=subcustomer,
            company=company,
            contact_phone="010-1234-1234",
            payment_phone="010-1234-1234",
            address=Address(address_1="", address_2=""),
        )
        self.try_add_entities([order, so, op, op1, po, company])
        po = db.session.get(p.PurchaseOrder, po.id)
        # Must complete without error; the purchase=False product is skipped
        AtomyQuick(config=current_app.config).post_purchase_order(po)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id',
                  new=MagicMock(side_effect=ProductNotAvailableError("000002", "option unavailable")))
    def test_post_purchase_order_unavailable_option(self):
        po = self._make_po("000002")
        with self.assertRaises(PurchaseOrderError):
            AtomyQuick(config=current_app.config).post_purchase_order(po)

    @patch("app.purchase.models.vendors.atomy_quick.atomy_login2",
           return_value="fake_cookie=value")
    @patch("app.purchase.models.vendors.atomy_quick.get_html", side_effect=get_html)
    def test_get_po_status(self, mock_get_html, mock_atomy_login):
        subcustomer = Subcustomer(username="40697460", password="Magnit135!")
        suborder = Suborder(order=Order())
        po = p.PurchaseOrder(
            suborder=suborder, vendor_po_id='7012504030031927', customer=subcustomer
        )
        self.try_add_entities([subcustomer, suborder, po])
        AtomyQuick(config=current_app.config).update_purchase_order_status(po)

    @patch("app.purchase.models.vendors.atomy_quick.atomy_login2",
           return_value="fake_cookie=value")
    @patch("app.purchase.models.vendors.atomy_quick.get_html")
    def test_get_po_status_missing_status_element(self, mock_get_html, mock_atomy_login):
        """Orders whose <li> has no status element must be skipped, not raise IndexError."""
        from lxml.etree import fromstring
        from common.exceptions import NoPurchaseOrderError
        mock_get_html.return_value = fromstring('''
            <div class="my_odr_gds">
                <ul>
                <li>
                    <input type="hidden" name="hSaleNum" value="7012504030099999"/>
                </li>
                </ul>
            </div>''')
        subcustomer = Subcustomer(username="40697460", password="Magnit135!")
        suborder = Suborder(order=Order())
        po = p.PurchaseOrder(
            suborder=suborder, vendor_po_id='7012504030099999', customer=subcustomer
        )
        self.try_add_entities([subcustomer, suborder, po])
        # The order is skipped (no status element), so the PO won't be found — but
        # must not raise IndexError; NoPurchaseOrderError is the expected outcome.
        with self.assertRaises(NoPurchaseOrderError):
            AtomyQuick(config=current_app.config).update_purchase_order_status(po)


# ---------------------------------------------------------------------------
# Unit tests for __login (no real browser)
# ---------------------------------------------------------------------------

class TestAtomyQuickLoginUnit(BaseTestCase):
    """Unit tests for __login — no real browser required."""

    def _make_page_mock(self, has_popup: bool):
        page = MagicMock()
        close_btn_locator = MagicMock()
        close_btn_locator.count.return_value = 1 if has_popup else 0
        form_locator = MagicMock()

        def locator_side_effect(selector):
            if 'close-button' in selector:
                return close_btn_locator
            return form_locator

        page.locator.side_effect = locator_side_effect
        wff_result = MagicMock()
        wff_result.json_value.return_value = 'form_gone'
        page.wait_for_function.return_value = wff_result
        return page, close_btn_locator

    def test_login_dismisses_popup_when_present(self):
        """Regression: popup close-button must be clicked before the login
        button; without this the click is intercepted and wait_for_function
        times out."""
        page, close_btn = self._make_page_mock(has_popup=True)
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        AtomyQuick(config=current_app.config)._AtomyQuick__login(page, po)
        close_btn.first.click.assert_called_once()

    def test_login_no_popup(self):
        """Login must succeed without error when no popup is present."""
        page, close_btn = self._make_page_mock(has_popup=False)
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        AtomyQuick(config=current_app.config)._AtomyQuick__login(page, po)
        close_btn.first.click.assert_not_called()

    def test_login_fails_when_turnstile_not_solved(self):
        """Turnstile must be solved before the login button is clicked."""
        page, _ = self._make_page_mock(has_popup=False)
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        with patch("app.purchase.models.vendors.atomy_quick.solve_turnstile",
                   return_value=False):
            with self.assertRaises(AtomyLoginError):
                AtomyQuick(config=current_app.config)._AtomyQuick__login(page, po)
        page.click.assert_not_called()


class TestAtomyQuickHelpersUnit(BaseTestCase):
    """Unit tests for Turnstile solving and notice closing helpers."""

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    def test_turnstile_skipped_when_login_is_enabled(self):
        page = MagicMock()
        page.evaluate.return_value = True
        self.assertTrue(solve_turnstile(page))
        page.evaluate.assert_called_once()

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    def test_turnstile_clicks_checkbox_in_challenge_frame(self):
        """The checkbox lives in a cross-origin frame, so it must be clicked
        through that frame. Layouts without a frame checkbox are covered by
        the widget coordinates fallback."""
        page = MagicMock()
        state = {'clicks': 0, 'evaluates': 0}

        def evaluate(script):
            state['evaluates'] += 1
            if state['evaluates'] <= 15:
                return False
            return state['clicks'] > 0

        page.evaluate.side_effect = evaluate
        frame = MagicMock()
        frame.url = ('https://challenges.cloudflare.com/cdn-cgi/challenge-platform'
                     '/h/g/turnstile/f/av0')
        frame.locator.return_value.first.click.side_effect = (
            lambda **kwargs: state.__setitem__('clicks', state['clicks'] + 1))
        page.frames = [frame]

        self.assertTrue(solve_turnstile(page))
        frame.locator.assert_called_once_with(
            'input[type="checkbox"], label, #challenge-stage')
        frame.locator.return_value.first.click.assert_called_once_with(timeout=5000)

    @patch("app.purchase.models.vendors.atomy_quick.uniform", return_value=3.25)
    @patch("app.purchase.models.vendors.atomy_quick.sleep")
    def test_turnstile_waits_random_delay_before_click(
            self, mock_sleep, mock_uniform):
        page = MagicMock()
        events = []
        state = {'clicks': 0, 'evaluates': 0}

        def evaluate(script):
            state['evaluates'] += 1
            if state['evaluates'] <= 15:
                return False
            return state['clicks'] > 0

        def click(**kwargs):
            events.append(('click', kwargs))
            state['clicks'] += 1

        mock_sleep.side_effect = lambda seconds: events.append(('sleep', seconds))
        page.evaluate.side_effect = evaluate
        frame = MagicMock()
        frame.url = ('https://challenges.cloudflare.com/cdn-cgi/challenge-platform'
                     '/h/g/turnstile/f/av0')
        frame.locator.return_value.first.click.side_effect = click
        page.frames = [frame]

        self.assertTrue(solve_turnstile(page))
        mock_uniform.assert_called_once_with(0, 5)
        self.assertLess(
            events.index(('sleep', 3.25)),
            events.index(('click', {'timeout': 5000})))

    @patch("app.purchase.models.vendors.atomy_quick.uniform", return_value=2.5)
    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    def test_turnstile_skips_click_when_solved_during_delay(self, mock_uniform):
        page = MagicMock()
        state = {'evaluates': 0}

        def evaluate(script):
            state['evaluates'] += 1
            return state['evaluates'] > 15

        page.evaluate.side_effect = evaluate
        frame = MagicMock()
        frame.url = ('https://challenges.cloudflare.com/cdn-cgi/challenge-platform'
                     '/h/g/turnstile/f/av0')
        page.frames = [frame]

        self.assertTrue(solve_turnstile(page))
        mock_uniform.assert_called_once_with(0, 5)
        frame.locator.assert_not_called()

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    def test_turnstile_returns_false_when_challenge_is_not_solved(self):
        page = MagicMock()
        page.evaluate.return_value = False
        page.frames = []
        page.locator.return_value.first.bounding_box.return_value = None
        self.assertFalse(solve_turnstile(page))

    @patch("app.purchase.models.vendors.atomy_quick.try_click")
    def test_select_address_wait_for_function_signature(self, mock_try_click):
        """select_address must call wait_for_function with the Patchright
        1.64.4 signature, which does not accept isolated_context."""
        class FakePage:
            def __init__(self):
                self.selector_calls = []
                self.function_calls = []

            def wait_for_selector(self, selector, **kwargs):
                self.selector_calls.append((selector, kwargs))

            def wait_for_function(self, expression, *, arg=None, polling=None,
                                  timeout=None):
                self.function_calls.append({
                    'expression': expression,
                    'arg': arg,
                    'polling': polling,
                    'timeout': timeout,
                })

        page = FakePage()
        select_address(page, MagicMock())

        mock_try_click.assert_called_once()
        self.assertEqual(len(page.function_calls), 1)
        call = page.function_calls[0]
        self.assertIn('overpass.require.load', call['expression'])
        self.assertEqual(call['timeout'], 30000)

    @patch("app.purchase.models.vendors.atomy_quick.expect", MagicMock())
    def test_confirm_password_fills_and_confirms_modal(self):
        page = MagicMock()
        password_input = MagicMock()
        password_input.is_visible.return_value = True
        confirm_button = MagicMock()

        def locator(selector):
            if selector == '#pwd':
                return password_input
            if selector == '#checkInfoConfirm':
                return confirm_button
            raise AssertionError(selector)

        page.locator.side_effect = locator

        self.assertTrue(confirm_password_if_required(page, 'secret'))

        password_input.fill.assert_called_once_with('secret')
        password_input.dispatch_event.assert_called_once_with('keyup')
        confirm_button.click.assert_called_once_with(timeout=10000)

    def test_confirm_password_does_nothing_when_not_requested(self):
        page = MagicMock()
        password_input = page.locator.return_value
        password_input.is_visible.return_value = False

        self.assertFalse(confirm_password_if_required(page, 'secret'))
        password_input.fill.assert_not_called()

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    @patch("app.purchase.models.vendors.atomy_quick.confirm_password_if_required",
           return_value=True)
    def test_form_close_confirms_password_when_asked_on_save(
            self, mock_confirm):
        page = MagicMock()
        edit_window = MagicMock()
        edit_window.is_visible.side_effect = [True, False]

        wait_for_address_form_closed(
            page, edit_window, 'secret', logging.getLogger('test'))

        mock_confirm.assert_called_once()
        self.assertEqual(mock_confirm.call_args.args[1], 'secret')

    @patch("app.purchase.models.vendors.atomy_quick.expect", MagicMock())
    @patch("app.purchase.models.vendors.atomy_quick.try_click")
    @patch("app.purchase.models.vendors.atomy_quick.find_existing_address")
    @patch("app.purchase.models.vendors.atomy_quick.confirm_password_if_required",
           return_value=True)
    def test_update_address_enters_password_when_editing(
            self, mock_confirm, mock_find, mock_try_click):
        logger = logging.getLogger('test')
        page = MagicMock()
        edit_window = MagicMock()
        edit_window.locator.return_value.is_disabled.return_value = False
        page.locator.return_value = edit_window
        address_element = MagicMock()
        address_element.page = page
        updated_element = MagicMock()
        mock_find.return_value = updated_element
        address = SimpleNamespace(address_2='')

        result = update_address(
            address_element, 'New name', address, 'secret', logger)

        address_element.locator.assert_any_call(
            'button[data-owns="lyr_pay_addr_edit"]')
        criteria = mock_try_click.call_args_list[0].args[1]
        criteria()
        page.wait_for_selector.assert_called_once_with(
            '#pwd:visible, #lyr_pay_addr_add:visible', timeout=5000)
        mock_confirm.assert_called_once_with(page, 'secret', logger)
        self.assertIs(result, updated_element)

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    @patch("app.purchase.models.vendors.atomy_quick.ensure_address_set")
    @patch("app.purchase.models.vendors.atomy_quick.select_address")
    @patch("app.purchase.models.vendors.atomy_quick.update_address")
    @patch("app.purchase.models.vendors.atomy_quick.find_existing_address")
    @patch("app.purchase.models.vendors.atomy_quick.try_click")
    def test_receiver_address_passes_customer_password_to_update(
            self, mock_try_click, mock_find, mock_update, mock_select,
            mock_ensure):
        page = MagicMock()
        address = MagicMock()
        existing_address = MagicMock()
        mock_find.return_value = existing_address
        mock_update.return_value = existing_address
        vendor = AtomyQuick(config=current_app.config)
        vendor._AtomyQuick__purchase_order = SimpleNamespace(
            id='PO-2026-01-0001-001',
            company='Company',
            customer=SimpleNamespace(password='secret'),
        )

        vendor._AtomyQuick__set_receiver_address(page, address, '01012345678')

        self.assertEqual(
            mock_update.call_args.kwargs['password'], 'secret')

    def test_remove_stale_profile_singletons(self):
        with TemporaryDirectory() as profile_dir:
            for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                os.symlink('old-container-34', os.path.join(profile_dir, name))
            kept_file = os.path.join(profile_dir, 'Preferences')
            with open(kept_file, 'w') as file:
                file.write('{}')

            removed = remove_stale_profile_singletons(profile_dir)

            self.assertEqual(
                set(removed),
                {'SingletonLock', 'SingletonCookie', 'SingletonSocket'})
            for name in ('SingletonLock', 'SingletonCookie', 'SingletonSocket'):
                self.assertFalse(
                    os.path.lexists(os.path.join(profile_dir, name)), name)
            self.assertTrue(os.path.exists(kept_file))
            self.assertEqual(remove_stale_profile_singletons(profile_dir), [])

    @patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
    def test_close_notices_falls_back_to_js_click(self):
        """Carousel notice close buttons never become stable, so a failed
        Playwright click must fall back to a DOM click."""
        page = MagicMock()
        state = {'closed': False}
        visible_notice = MagicMock()
        visible_notice.is_visible.side_effect = lambda: not state['closed']
        visible_notice.click.side_effect = PlaywrightTimeoutError('not stable')
        visible_notice.evaluate.side_effect = (
            lambda script, **kwargs: state.__setitem__('closed', True))
        hidden_notice = MagicMock()
        hidden_notice.is_visible.return_value = False

        def locator(selector):
            loc = MagicMock()
            loc.all.return_value = (
                [hidden_notice] if 'setDayPrimeSolutionCookieBtn' in selector
                else [visible_notice])
            return loc

        page.locator.side_effect = locator

        close_notices(page)

        visible_notice.click.assert_called_once_with(timeout=2000)
        visible_notice.evaluate.assert_called_once_with(
            "e => e.click()", timeout=2000)


@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestAtomyQuickInitQuickOrder(BaseTestCase):
    """__init_quick_order must close notices both before and after the
    language switch (which reloads the page and re-opens them), and must wait
    for the Quick Order page itself, not just for the click."""

    def test_notices_closed_after_language_switch_and_waits_for_sheet(self):
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.page = page
        vendor = AtomyQuick(config=current_app.config)
        with patch("app.purchase.models.vendors.atomy_quick.close_notices") as notices:
            vendor._AtomyQuick__init_quick_order(page)
        self.assertEqual(notices.call_count, 2)
        page.evaluate.assert_called_once_with(
            'overpass.util.setLanguage("en");', isolated_context=False)
        page.wait_for_url.assert_called_once_with(
            f"{URL_BASE}/order/sheet*", timeout=30000)

    def test_networkidle_timeout_after_language_switch_is_not_fatal(self):
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        page.locator.return_value.page = page
        page.wait_for_load_state.side_effect = [
            PlaywrightTimeoutError('not idle'), MagicMock()]
        vendor = AtomyQuick(config=current_app.config)
        with patch("app.purchase.models.vendors.atomy_quick.close_notices"):
            vendor._AtomyQuick__init_quick_order(page)
        page.wait_for_url.assert_called_once()


# ---------------------------------------------------------------------------
# Integration-style login scenarios — fully mocked (no real browser/network)
# ---------------------------------------------------------------------------

@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestAtomyQuickLogin(BaseTestCase):
    """Tests for the __login flow covering success and the two alert variants.
    Uses mock Playwright pages so no real browser or credentials are needed."""

    # (outcome, alert_message, username, password, expect_success, label)
    SCENARIOS = [
        ('success', '',                         'any_user', 'pass', True,  'clean login'),
        ('alert',   MESSAGE_REGISTRATION_NEEDED,'reg_user', 'pass', False, 'registration-required alert'),
        ('alert',   'Invalid credentials',      'baduser',  'bad',  False, 'wrong credentials'),
    ]

    def _make_login_page(self, outcome: str, alert_message: str):
        """Return a page mock whose wait_for_function simulates the given outcome.

        outcome='success' → triggered == 'form_gone' (login OK)
        outcome='alert'   → triggered == 'alert', alert locator returns alert_message
        """
        page = MagicMock()

        # Generic locator: count=0 (no blocking popups), page back-ref fixed
        locator = MagicMock()
        locator.count.return_value = 0
        locator.page = page
        if outcome == 'alert':
            locator.first.text_content.return_value = alert_message
        page.locator.return_value = locator

        wff_result = MagicMock()
        wff_result.json_value.return_value = 'form_gone' if outcome == 'success' else 'alert'
        page.wait_for_function.return_value = wff_result
        return page

    def test_login(self):
        for outcome, alert_msg, username, password, expect_success, label in self.SCENARIOS:
            with self.subTest(label=label):
                page = self._make_login_page(outcome, alert_msg)
                vendor = AtomyQuick(logger=logging.getLogger(self.__class__.__name__))
                po = SimpleNamespace(
                    customer=SimpleNamespace(username=username, password=password)
                )
                try:
                    vendor._AtomyQuick__login(page, po)
                    self.assertTrue(
                        expect_success,
                        f"[{label}] expected AtomyLoginError but login succeeded",
                    )
                except AtomyLoginError:
                    self.assertFalse(
                        expect_success,
                        f"[{label}] expected login to succeed but got AtomyLoginError",
                    )

    def test_login_redirects_from_post_login_page_to_main(self):
        """After login Atomy lands on /aq/open, so the main page must be
        opened explicitly before looking for the Quick Order link."""
        page = self._make_login_page('success', '')
        page.url = f'{URL_BASE}/aq/open'
        vendor = AtomyQuick(logger=logging.getLogger(self.__class__.__name__))
        po = SimpleNamespace(
            customer=SimpleNamespace(username='u', password='p'))
        vendor._AtomyQuick__login(page, po)
        self.assertEqual(page.goto.call_args, call(f'{URL_BASE}/main'))


# ---------------------------------------------------------------------------
# Visa renewal popup during login
# ---------------------------------------------------------------------------

@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestAtomyQuickLoginVisaPopup(BaseTestCase):
    """Accounts with expired visa get a "비자갱신 안내" layer-box (no id) right
    after login. It must be closed and the login must proceed."""

    def _make_page_mock(self, race_results: list[str], alert_message: str = ''):
        page = MagicMock()
        visa_box = MagicMock()
        other_locator = MagicMock()
        other_locator.count.return_value = 0
        other_locator.first.text_content.return_value = alert_message

        def locator_side_effect(selector, *args, **kwargs):
            if 'layer-box' in selector:
                return visa_box
            return other_locator

        page.locator.side_effect = locator_side_effect
        wff_results = []
        for value in race_results:
            wff = MagicMock()
            wff.json_value.return_value = value
            wff_results.append(wff)
        page.wait_for_function.side_effect = wff_results
        return page, visa_box

    def test_login_closes_visa_popup_and_proceeds(self):
        page, visa_box = self._make_page_mock(['visa', 'form_gone'])
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        vendor = AtomyQuick(logger=logging.getLogger(self.__class__.__name__))
        with self.assertLogs(level='WARNING') as logs:
            vendor._AtomyQuick__login(page, po)
        visa_box.locator.assert_called_with('[layer-role="close-button"]')
        visa_box.locator.return_value.click.assert_called_once()
        self.assertTrue(any('visa' in line.lower() for line in logs.output))
        self.assertEqual(page.wait_for_function.call_count, 2)

    def test_login_fails_when_visa_popup_keeps_appearing(self):
        page, visa_box = self._make_page_mock(['visa'] * 10)
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        vendor = AtomyQuick(logger=logging.getLogger(self.__class__.__name__))
        with self.assertRaises(AtomyLoginError):
            vendor._AtomyQuick__login(page, po)
        self.assertLessEqual(page.wait_for_function.call_count, 3)

    def _login(self, page):
        po = SimpleNamespace(customer=SimpleNamespace(username='u', password='p'))
        vendor = AtomyQuick(logger=logging.getLogger(self.__class__.__name__))
        vendor._AtomyQuick__login(page, po)

    def test_alert_takes_precedence_over_visa_popup(self):
        """Wrong credentials alert must still fail login even if the visa
        popup is present: the race reports 'alert' first."""
        page, visa_box = self._make_page_mock(['alert'], 'Invalid credentials')
        with self.assertRaises(AtomyLoginError):
            self._login(page)
        visa_box.locator.return_value.click.assert_not_called()

    def test_visa_popup_followed_by_inactive_alert(self):
        """After closing the visa popup the inactive-account alert is handled
        as before and login proceeds."""
        page, visa_box = self._make_page_mock(['visa', 'alert'], MESSAGE_INACTIVE)
        self._login(page)
        visa_box.locator.return_value.click.assert_called_once()
        page.goto.assert_called_with(f'{URL_BASE}/main')

    def test_visa_popup_followed_by_registration_alert(self):
        page, _ = self._make_page_mock(['visa', 'alert'], MESSAGE_REGISTRATION_NEEDED)
        with self.assertRaises(AtomyLoginError):
            self._login(page)

    def test_visa_popup_not_closing_propagates_error(self):
        """If the popup stays visible after clicking close, the wait error must
        propagate instead of the login silently continuing."""
        page, visa_box = self._make_page_mock(['visa', 'form_gone'])
        visa_box.wait_for.side_effect = TimeoutError('popup still visible')
        with self.assertRaises(TimeoutError):
            self._login(page)
        self.assertEqual(page.wait_for_function.call_count, 1)

    def test_visa_popup_renew_button_not_clicked(self):
        """Only the close button may be clicked, never "바로 갱신하기"."""
        page, visa_box = self._make_page_mock(['visa', 'form_gone'])
        self._login(page)
        selectors = [c.args[0] for c in visa_box.locator.call_args_list]
        self.assertEqual(selectors, ['[layer-role="close-button"]'])

    def test_visa_popup_closed_but_login_stalls_goes_to_main(self):
        """Closing the popup too early leaves the login form in place without
        redirect. Login must recover by opening the main page."""
        page, _ = self._make_page_mock(['visa', 'form_gone'])
        def form_wait_for(state, **kwargs):
            if state == 'hidden':
                raise PlaywrightTimeoutError('login form still visible')
        page.locator('div.login_form').wait_for.side_effect = form_wait_for
        self._login(page)
        page.goto.assert_called_with(f'{URL_BASE}/main')

    VISA_MESSAGE_EN = (
        "Your stay visa and period have expired, so your status has been "
        "converted to consumer.")

    def test_visa_popup_is_detected_by_both_messages(self):
        """The popup is shown either in Korean or in English. Both texts must
        be looked for by the login race and by the popup locator."""
        page, _ = self._make_page_mock(['visa', 'form_gone'])
        self._login(page)
        raced = page.wait_for_function.call_args_list[0].kwargs['arg']
        selector = next(c.args[0] for c in page.locator.call_args_list
                        if 'layer-box' in c.args[0])
        for shown in ("비자갱신 안내", self.VISA_MESSAGE_EN):
            with self.subTest(shown=shown):
                matching = [m for m in raced if m in shown]
                self.assertEqual(len(matching), 1)
                self.assertIn(matching[0], selector)

    def test_visa_message_in_generic_alert_proceeds(self):
        for shown in ("비자갱신 안내", self.VISA_MESSAGE_EN,
                      "\n Your stay visa  and\n period have expired, so ..."):
            with self.subTest(shown=shown):
                page, _ = self._make_page_mock(['alert'], shown)
                with self.assertLogs(level='WARNING') as logs:
                    self._login(page)
                self.assertTrue(any('visa' in l.lower() for l in logs.output))
                page.goto.assert_called_with(f'{URL_BASE}/main')

    def test_visa_popup_closed_and_login_progresses_no_navigation(self):
        page, _ = self._make_page_mock(['visa', 'form_gone'])
        self._login(page)
        self.assertNotIn(call(f'{URL_BASE}/main'), page.goto.call_args_list)


@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestTryClickClosesLatePopup(BaseTestCase):
    """Visa popup appearing after the login redirect is closed by try_click's
    generic popup removal before the target click."""

    def test_popup_closed_before_click(self):
        page = MagicMock()
        popup = MagicMock()
        popup.count.return_value = 1
        page.locator.return_value = popup
        target = MagicMock()
        target.page = page
        order = MagicMock()
        order.attach_mock(popup.click, 'popup_click')
        order.attach_mock(target.click, 'target_click')

        try_click(target, lambda: None)

        page.locator.assert_called_with('[layer-role="close-button"]')
        self.assertEqual(
            [c[0] for c in order.mock_calls], ['popup_click', 'target_click'])


@patch("app.purchase.models.vendors.atomy_quick.sleep", MagicMock())
class TestAtomyQuickSubmitOrder(BaseTestCase):
    """__submit_order must confirm the refund-depositor warning and proceed,
    while still treating any other message as an error."""

    MESSAGE_SELECTOR = 'p[layer-role="message"]:visible'
    RESULT_SELECTOR = f'.odrComp:visible, {MESSAGE_SELECTOR}'
    CONFIRM_SELECTOR = 'button[layer-role="confirm-button"]'

    def _make_page(self, messages: list[str]):
        """messages: texts of the message layers shown one after another.
        Each one appears only while the page is waited for the submission
        result. Each confirm click dismisses the current one."""
        page = MagicMock()
        pending = list(messages)
        shown = []

        def wait_for_selector(selector, **kwargs):
            if 'layer-role="message"' in selector and pending and not shown:
                shown.append(pending.pop(0))

        page.wait_for_selector.side_effect = wait_for_selector
        message = MagicMock()
        message.count.side_effect = lambda: 1 if shown else 0
        message.first.text_content.side_effect = \
            lambda: shown[0] if shown else None
        confirm = MagicMock()
        confirm.page = page
        confirm.click.side_effect = lambda **kwargs: shown.pop(0)
        others = {}

        def locator(selector):
            if selector == self.MESSAGE_SELECTOR:
                return message
            if selector == self.CONFIRM_SELECTOR:
                return confirm
            return others.setdefault(selector, MagicMock())

        page.locator.side_effect = locator
        return page, confirm

    def _submit(self, page):
        vendor = AtomyQuick(config=current_app.config)
        vendor._AtomyQuick__purchase_order = MagicMock()
        with patch.object(AtomyQuick, '_AtomyQuick__get_order_details',
                          return_value={'vendor_po': '1', 'payment_account': '2',
                                        'total_price': '3'}):
            return vendor._AtomyQuick__submit_order(page)

    def test_refund_depositor_warning_is_confirmed(self):
        page, confirm = self._make_page([
            'As a general rule, payments made via virtual account must be in '
            'the name of the person who placed the order. \n\nIf a payment is '
            'made under a different name and the order is subsequently '
            'canceled, a refund can only be processed after the actual '
            'payer’s identity has been verified.'])
        self.assertEqual(self._submit(page), ('1', '2', '3'))
        confirm.click.assert_called_once()
        page.wait_for_selector.assert_called_with(
            self.RESULT_SELECTOR, timeout=60000)

    def test_warning_with_irregular_whitespace_is_confirmed(self):
        for space in ('\u00a0', '\n', '  ', ' \r\n\t'):
            with self.subTest(space=space):
                page, confirm = self._make_page(
                    [MESSAGE_REFUND_DEPOSITOR.replace(' ', space)])
                self.assertEqual(self._submit(page), ('1', '2', '3'))
                confirm.click.assert_called_once()

    def test_repeated_warning_raises(self):
        page, confirm = self._make_page([MESSAGE_REFUND_DEPOSITOR] * 2)
        with self.assertRaises(PurchaseOrderError):
            self._submit(page)
        confirm.click.assert_called_once()

    def test_no_result_times_out(self):
        page, confirm = self._make_page([])
        page.wait_for_selector.side_effect = PlaywrightTimeoutError('timeout')
        with self.assertRaises(PlaywrightTimeoutError):
            self._submit(page)
        confirm.click.assert_not_called()

    def test_warning_constant_matches_case_insensitively(self):
        page, confirm = self._make_page([MESSAGE_REFUND_DEPOSITOR.upper()])
        self.assertEqual(self._submit(page), ('1', '2', '3'))
        confirm.click.assert_called_once()

    def test_error_after_warning_raises(self):
        page, _ = self._make_page([MESSAGE_REFUND_DEPOSITOR, 'Some error'])
        with self.assertRaises(PurchaseOrderError) as ctx:
            self._submit(page)
        self.assertIn('Some error', str(ctx.exception))

    def test_other_message_raises(self):
        page, confirm = self._make_page(['Some error'])
        with self.assertRaises(PurchaseOrderError):
            self._submit(page)
        confirm.click.assert_not_called()

    def test_no_message_proceeds(self):
        page, confirm = self._make_page([])
        self.assertEqual(self._submit(page), ('1', '2', '3'))
        confirm.click.assert_not_called()


class TestAtomyQuickAffiliatedBranch(BaseTestCase):
    """A product that may only be bought at the customer's affiliated branch
    shows a non-modal notice on the order form after cart registration.
    It must be detected, its product remembered and the PO retried with the
    product skipped as unavailable."""

    NOTICE = "Please purchase Atomy Absolute CellActive Skincare Set " \
             "at your affiliated branch."
    PRODUCT = "Atomy Absolute CellActive Skincare Set"

    def _vendor(self):
        vendor = AtomyQuick(config=current_app.config)
        vendor._AtomyQuick__purchase_order = SimpleNamespace(id='PO-1')
        return vendor

    def _page(self, notice_text=None):
        page = MagicMock()
        notice = MagicMock()
        notice.count.return_value = 1 if notice_text else 0
        notice.first.text_content.return_value = notice_text
        page.get_by_text.return_value.filter.return_value = notice
        return page

    def test_pattern_matches_both_spellings(self):
        for text in (self.NOTICE,
                     f"Please puchase {self.PRODUCT} at you affiliated branch"):
            m = AFFILIATED_BRANCH_PATTERN.search(text)
            self.assertIsNotNone(m)
            self.assertEqual(m.group(1), self.PRODUCT)

    def test_notice_raises_retryable_error_with_product(self):
        vendor = self._vendor()
        with self.assertRaises(AffiliatedBranchError) as ctx:
            vendor._AtomyQuick__check_affiliated_branch_notice(
                self._page(self.NOTICE))
        self.assertTrue(ctx.exception.retry)
        self.assertEqual(ctx.exception.product_name, self.PRODUCT)
        self.assertIn(self.PRODUCT,
                      vendor._AtomyQuick__branch_only_products['PO-1'])

    def test_no_notice_proceeds(self):
        vendor = self._vendor()
        vendor._AtomyQuick__check_affiliated_branch_notice(self._page())
        self.assertNotIn('PO-1', vendor._AtomyQuick__branch_only_products)

    def test_same_product_again_fails_without_retry(self):
        vendor = self._vendor()
        page = self._page(self.NOTICE)
        with self.assertRaises(AffiliatedBranchError):
            vendor._AtomyQuick__check_affiliated_branch_notice(page)
        with self.assertRaises(PurchaseOrderError) as ctx:
            vendor._AtomyQuick__check_affiliated_branch_notice(page)
        self.assertNotIsInstance(ctx.exception, AffiliatedBranchError)
        self.assertFalse(ctx.exception.retry)

    def test_branch_only_product_is_skipped(self):
        vendor = self._vendor()
        vendor._AtomyQuick__branch_only_products['PO-1'] = {self.PRODUCT}
        with self.assertRaises(ProductNotAvailableError) as ctx:
            vendor._AtomyQuick__ensure_not_branch_only(
                '000177', {'goodsNm': self.PRODUCT.upper()}, '')
        self.assertEqual(ctx.exception.product_id, '000177')
        self.assertIn('affiliated branch', ctx.exception.message)

    def test_branch_only_product_matched_by_displayed_name(self):
        vendor = self._vendor()
        vendor._AtomyQuick__branch_only_products['PO-1'] = {self.PRODUCT}
        with self.assertRaises(ProductNotAvailableError):
            vendor._AtomyQuick__ensure_not_branch_only(
                '000177', {}, f'NEW {self.PRODUCT} 300,000 KRW')

    def test_other_product_is_not_skipped(self):
        vendor = self._vendor()
        vendor._AtomyQuick__branch_only_products['PO-1'] = {self.PRODUCT}
        vendor._AtomyQuick__ensure_not_branch_only(
            '000178', {'goodsNm': 'Atomy Toothpaste'}, 'Atomy Toothpaste')


# Atomy's error page shown instead of the order form when a product may be
# purchased only at the affiliated branch (captured 2026-12-10)
AFFILIATED_BRANCH_ERROR_PAGE = """
<div class="container etc">
    <div class="etc-error">
        <h1 class="etc-error__logo"><a href="/main"><span><img alt="ATOMY"></span></a></h1>
        <div class="etc-error__cont">
            <span>Please puchase Atomy Green Propolis Spray at you affiliated branch.</span>
        </div>
        <div class="btn-set">
            <button type="button" class="btn ln sp mg" onclick="window.location.href='/main'">
                <em>Go to Atomy Main</em>
            </button>
        </div>
    </div>
</div>"""


class BrowserTestCase(BaseTestCase):
    """Provides a page of a real browser"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from patchright.sync_api import sync_playwright
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch()
        except Exception as ex:
            cls._pw.stop()
            import unittest
            raise unittest.SkipTest(f"Chromium isn't available: {ex}")

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.page = self._browser.new_page()

    def tearDown(self):
        self.page.close()
        super().tearDown()


class TestAtomyQuickAffiliatedBranchPage(BrowserTestCase):
    """Runs the notice detection in a real browser against the actual page"""

    def setUp(self):
        super().setUp()
        self.vendor = AtomyQuick(config=current_app.config)
        self.vendor._AtomyQuick__purchase_order = SimpleNamespace(id='PO-1')

    def test_error_page_detected(self):
        self.page.set_content(AFFILIATED_BRANCH_ERROR_PAGE)
        with self.assertRaises(AffiliatedBranchError) as ctx:
            self.vendor._AtomyQuick__check_affiliated_branch_notice(self.page)
        self.assertEqual(ctx.exception.product_name, 'Atomy Green Propolis Spray')

    def test_order_form_proceeds(self):
        self.page.set_content('<input id="psn-txt_1_0">')
        self.vendor._AtomyQuick__check_affiliated_branch_notice(self.page)

    def test_hidden_notice_ignored(self):
        self.page.set_content('<input id="psn-txt_1_0"><div style="display:none">'
            'Please purchase X at your affiliated branch.</div>')
        self.vendor._AtomyQuick__check_affiliated_branch_notice(self.page)


ADDRESS_LIST_PAGE = """
<div id="dlvp_list">
    <dl class="lyr-address" data-recvr-post-no="15211"
        data-recvr-base-addr="Base address" data-recvr-dtl-addr="302">
        <dt><b>Old name</b></dt>
        <dd><button data-owns="lyr_pay_addr_edit" onclick="
            document.querySelector('#lyr_pay_addr_add').style.display = 'block'
        ">Edit</button></dd>
    </dl>
</div>
<div id="lyr_pay_addr_add" style="display:none">
    <input id="dlvpNm"><input id="dtlAddr">
    <button id="btnSubmit" onclick="
        document.querySelector('dt>b').textContent = '%s';
        document.querySelector('#lyr_pay_addr_add').style.display = 'none'
    ">Save</button>
</div>"""


class TestAtomyQuickUpdateAddressName(BrowserTestCase):
    """Verifies the name check after the address is updated"""

    def _update(self, shown_name: str):
        self.page.set_content(ADDRESS_LIST_PAGE % shown_name)
        return update_address(
            self.page.locator('dl.lyr-address'), 'Irina 0527',
            SimpleNamespace(address_1='Base address', address_2='302'),
            'secret', logging.getLogger('test.update_address'))

    def test_masked_name_is_accepted(self):
        with self.assertNoLogs('test.update_address', logging.WARNING):
            result = self._update('Iri****527 ')
        self.assertEqual(
            result.get_attribute('data-recvr-post-no'), '15211')

    def test_full_name_is_accepted(self):
        with self.assertNoLogs('test.update_address', logging.WARNING):
            self._update('Irina 0527')

    @patch("app.purchase.models.vendors.atomy_quick.fill",
           side_effect=PurchaseOrderError(message='Failed to fill'))
    def test_name_not_filled_keeps_address(self, _mock_fill):
        result = self._update('Old name')
        self.assertEqual(
            result.get_attribute('data-recvr-post-no'), '15211')

    def test_pattern(self):
        cases = [
            ('Irina 0527', 'Iri****527', True),
            ('Irina 0527', ' Irina 0527 ', True),
            ('Irina 0527', 'Iri****528', False),
            ('Irina 0527', 'Iri***527', False),
            ('Irina 0527', 'Old name', False),
            ('Irina 0527', '', False),
            ('001-0001-12', '001*****-12', True),
            ('A.(B)+', 'A.(*)+', True),
            ('A.(B)+', 'Ax(B)+', False),
        ]
        for name, shown, expected in cases:
            with self.subTest(name=name, shown=shown):
                self.assertEqual(
                    bool(masked_text_pattern(name).search(shown)), expected)
