import logging
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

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
    MESSAGE_REFUND_DEPOSITOR,
    URL_BASE,
    close_notices,
    confirm_password_if_required,
    masked_text_pattern,
    select_address,
    try_click,
    update_address,
    wait_for_address_form_closed,
)
from app.users.models import Role, User
from common.exceptions import AtomyLoginError, ProductNotAvailableError, PurchaseOrderError
from common.utils.atomy_login import AtomyLoginServiceError, AtomySession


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
        pw = _PW_MOCK.return_value.__enter__.return_value
        pw.chromium.connect.reset_mock()
        pw.chromium.connect_over_cdp.reset_mock()
        self._login_client_patch = patch(
            'app.purchase.models.vendors.atomy_quick.AtomyLoginClient')
        self.mock_login_client_cls = self._login_client_patch.start()
        self.mock_login_client_cls.return_value.login.return_value = \
            AtomySession(
                cookies=[{'name': 'JSESSIONID', 'value': 'abc',
                          'domain': '.atomy.com', 'path': '/'}],
                user_agent='Mozilla/5.0 Test')

    def tearDown(self):
        self._login_client_patch.stop()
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
    def test_post_purchase_order_logs_in_via_service(self):
        po = self._make_po("000000")
        AtomyQuick(config=current_app.config).post_purchase_order(po)
        self.mock_login_client_cls.assert_called_once_with(
            'http://atomy-login:8000', logger=ANY)
        self.mock_login_client_cls.return_value.login.assert_called_once_with(
            's1', 'p1', user_agent=None, socks5_proxy=None, video_name=None)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_service_unavailable_is_retried(self):
        self.mock_login_client_cls.return_value.login.side_effect = (
            AtomyLoginServiceError(
                'Browser is down', code='browser_unavailable', status=503,
                retryable=True))
        po = self._make_po("000000")
        with self.assertRaises(PurchaseOrderError) as ctx:
            AtomyQuick(config=current_app.config).post_purchase_order(po)
        # 1 initial attempt + 3 retries
        self.assertEqual(
            self.mock_login_client_cls.return_value.login.call_count, 4)
        self.assertTrue(ctx.exception.retry)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_uses_same_proxy_for_browser_and_login(self):
        pw = _PW_MOCK.return_value.__enter__.return_value
        pw.reset_mock()
        config = dict(current_app.config)
        config['SOCKS5_PROXY'] = 'proxy.local:1080'
        po = self._make_po("000000")
        AtomyQuick(config=config).post_purchase_order(po)

        pw.chromium.connect.assert_called_once_with(
            'ws://browser:3000/test-browser-path')
        context_kwargs = pw.chromium.connect.return_value.new_context.call_args.kwargs
        self.assertEqual(context_kwargs['proxy'],
                         {'server': 'socks5://proxy.local:1080'})
        self.mock_login_client_cls.return_value.login.assert_called_once_with(
            's1', 'p1', user_agent=None,
            socks5_proxy='socks5://proxy.local:1080', video_name=None)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_does_not_proxy_a_direct_browser(self):
        pw = _PW_MOCK.return_value.__enter__.return_value
        pw.reset_mock()
        config = dict(current_app.config)
        config.pop('SOCKS5_PROXY', None)
        po = self._make_po("000000")
        AtomyQuick(config=config).post_purchase_order(po)

        context_kwargs = pw.chromium.connect.return_value.new_context.call_args.kwargs
        self.assertNotIn('proxy', context_kwargs)
        self.mock_login_client_cls.return_value.login.assert_called_once_with(
            's1', 'p1', user_agent=None, socks5_proxy=None, video_name=None)

    @patch.object(AtomyQuick, '_AtomyQuick__get_product_by_id', new=_PRODUCT_OK_MOCK)
    def test_post_purchase_order_closes_its_context_not_shared_browser(self):
        pw = _PW_MOCK.return_value.__enter__.return_value
        pw.reset_mock()
        po = self._make_po("000000")
        AtomyQuick(config=current_app.config).post_purchase_order(po)

        browser = pw.chromium.connect.return_value
        browser.new_context.return_value.close.assert_called_once()
        browser.close.assert_not_called()

    def test_post_purchase_order_redacts_browser_url_on_connection_error(self):
        pw = _PW_MOCK.return_value.__enter__.return_value
        browser_url = 'ws://browser:3000/test-browser-path'
        po = self._make_po("000000")
        error = Exception(f'could not connect to {browser_url}')
        with patch.object(pw.chromium, 'connect', side_effect=error), \
                patch.object(pw.chromium, 'connect_over_cdp',
                             side_effect=error), \
                self.assertLogs(level='ERROR') as logs:
            with self.assertRaisesRegex(RuntimeError, 'atomy-browser service'):
                AtomyQuick(config=current_app.config).post_purchase_order(po)
        self.assertNotIn('test-browser-path', '\n'.join(logs.output))

    def test_post_purchase_order_requires_service_configuration(self):
        pw = _PW_MOCK.return_value.__enter__.return_value
        pw.reset_mock()
        po = self._make_po("000000")
        for setting in ('BROWSER_URL', 'ATOMY_LOGIN_URL'):
            with self.subTest(setting=setting):
                config = dict(current_app.config)
                config[setting] = ''
                with self.assertRaisesRegex(RuntimeError, setting):
                    AtomyQuick(config=config).post_purchase_order(po)
        pw.chromium.connect.assert_not_called()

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

    @patch("app.purchase.models.vendors.atomy_quick.AtomyLoginClient")
    @patch("app.purchase.models.vendors.atomy_quick.get_html", side_effect=get_html)
    def test_get_po_status(self, mock_get_html, mock_client_cls):
        mock_client_cls.return_value.login.return_value = AtomySession(
            cookies=[{'name': 'JSESSIONID', 'value': 'abc'}],
            user_agent='UA', cookie_header='JSESSIONID=abc')
        subcustomer = Subcustomer(username="40697460", password="Magnit135!")
        suborder = Suborder(order=Order())
        po = p.PurchaseOrder(
            suborder=suborder, vendor_po_id='7012504030031927', customer=subcustomer
        )
        self.try_add_entities([subcustomer, suborder, po])
        AtomyQuick(config=current_app.config).update_purchase_order_status(po)

    @patch("app.purchase.models.vendors.atomy_quick.AtomyLoginClient")
    @patch("app.purchase.models.vendors.atomy_quick.get_html")
    def test_get_po_status_missing_status_element(self, mock_get_html, mock_client_cls):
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


class _LoginServiceHelpers:
    """Helpers for the tests of the login through the Atomy Login service."""

    LOGIN_URL = 'http://atomy-login:8000'
    USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Test'

    def _config(self, **overrides):
        config = dict(current_app.config)
        config['ATOMY_LOGIN_URL'] = self.LOGIN_URL
        config.update(overrides)
        return config

    def _make_page(self, login_form_visible=False):
        page = MagicMock()
        page.evaluate.return_value = self.USER_AGENT
        page.url = f'{URL_BASE}/main'
        login_form = MagicMock()
        login_form.count.return_value = 1 if login_form_visible else 0
        login_form.first.is_visible.return_value = login_form_visible
        page.locator.return_value = login_form
        return page

    def _make_session(self, **overrides):
        params = dict(
            cookies=[{'name': 'JSESSIONID', 'value': 'abc',
                      'domain': '.atomy.com', 'path': '/'}],
            user_agent=self.USER_AGENT,
        )
        params.update(overrides)
        return AtomySession(**params)

    def _make_po(self, username='u123', password='secret', po_id='PO-1'):
        return SimpleNamespace(
            id=po_id,
            customer=SimpleNamespace(username=username, password=password))

    def _login(self, page=None, session=None, context=None, po=None,
               config=None, vendor=None, client_side_effect=None,
               download_side_effect=None):
        page = page or self._make_page()
        context = context or MagicMock()
        po = po or self._make_po()
        # Pass a prebuilt vendor to configure the logging before entering
        # assertLogs: the vendor's constructor sets the root logger level
        vendor = vendor or AtomyQuick(config=config or self._config())
        with patch('app.purchase.models.vendors.atomy_quick.AtomyLoginClient') \
                as client_cls:
            if client_side_effect is not None:
                client_cls.return_value.login.side_effect = client_side_effect
            else:
                client_cls.return_value.login.return_value = \
                    session or self._make_session()
            if download_side_effect is not None:
                client_cls.return_value.download_video.side_effect = \
                    download_side_effect
            vendor._AtomyQuick__login_via_service(context, page, po)
            return client_cls, context, page, vendor



class TestAtomyQuickLoginServiceUnit(_LoginServiceHelpers, BaseTestCase):
    """Unit tests for the login through the Atomy Login service (no browser)."""

    def test_cookies_are_injected_and_main_page_opened(self):
        session = self._make_session()
        client_cls, context, page, vendor = self._login(session=session)
        client_cls.assert_called_once_with(self.LOGIN_URL, logger=ANY)
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', user_agent=self.USER_AGENT, socks5_proxy=None,
            video_name=None)
        context.add_cookies.assert_called_once_with(session.cookies)
        page.goto.assert_called_once_with(f'{URL_BASE}/main')

    def test_socks5_proxy_is_passed_to_the_service(self):
        client_cls, _, _, _ = self._login(
            config=self._config(SOCKS5_PROXY='proxy.local:1080'))
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', user_agent=self.USER_AGENT,
            socks5_proxy='socks5://proxy.local:1080', video_name=None)

    def test_non_string_user_agent_is_not_sent(self):
        page = self._make_page()
        page.evaluate.return_value = True
        client_cls, _, _, _ = self._login(page=page)
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', user_agent=None, socks5_proxy=None,
            video_name=None)

    def test_inactive_warning_is_logged(self):
        session = self._make_session(warnings=['inactive'])
        vendor = AtomyQuick(config=self._config())
        with self.assertLogs(level='WARNING') as logs:
            self._login(session=session, vendor=vendor)
        self.assertIn("The account is inactive. Can proceed",
                      '\n'.join(logs.output))

    def test_visa_expired_warning_is_logged(self):
        session = self._make_session(warnings=['visa_expired'])
        vendor = AtomyQuick(config=self._config())
        with self.assertLogs(level='WARNING') as logs:
            self._login(session=session, vendor=vendor)
        self.assertIn("Visa of u123 has expired", '\n'.join(logs.output))

    def test_unknown_warning_is_logged(self):
        session = self._make_session(warnings=['something_new'])
        vendor = AtomyQuick(config=self._config())
        with self.assertLogs(level='WARNING') as logs:
            self._login(session=session, vendor=vendor)
        self.assertIn("reported a warning for u123: something_new",
                      '\n'.join(logs.output))

    def test_user_agent_mismatch_is_warned(self):
        session = self._make_session(user_agent='Mozilla/5.0 Other')
        vendor = AtomyQuick(config=self._config())
        with self.assertLogs(level='WARNING') as logs:
            self._login(session=session, vendor=vendor)
        self.assertIn("Cloudflare may reject the session",
                      '\n'.join(logs.output))

    def test_retryable_service_error_raises_retryable_po_error(self):
        error = AtomyLoginServiceError(
            'Browser is down', code='browser_unavailable', status=503,
            retryable=True)
        with self.assertRaises(PurchaseOrderError) as ctx:
            self._login(client_side_effect=error)
        self.assertTrue(ctx.exception.retry)
        self.assertIn('browser_unavailable', ctx.exception.message)
        self.assertIs(ctx.exception.__cause__, error)

    def test_non_retryable_service_error_raises_non_retryable_po_error(self):
        error = AtomyLoginServiceError(
            'Cloudflare Turnstile challenge is not solved',
            code='captcha_failed', status=422, retryable=False)
        with self.assertRaises(PurchaseOrderError) as ctx:
            self._login(client_side_effect=error)
        self.assertFalse(ctx.exception.retry)

    def test_credentials_error_is_propagated(self):
        error = AtomyLoginError(username='u123', message='Wrong password')
        with self.assertRaises(AtomyLoginError) as ctx:
            self._login(client_side_effect=error)
        self.assertIs(ctx.exception, error)

    def test_cookies_are_not_injected_on_service_error(self):
        context = MagicMock()
        with self.assertRaises(PurchaseOrderError):
            self._login(context=context,
                        client_side_effect=AtomyLoginServiceError('down'))
        context.add_cookies.assert_not_called()

    def test_not_accepted_session_raises_login_error(self):
        page = self._make_page(login_form_visible=True)
        context = MagicMock()
        with self.assertRaises(AtomyLoginError) as ctx:
            self._login(page=page, context=context)
        self.assertEqual(
            ctx.exception.message,
            'The session returned by the login service was not accepted')
        context.add_cookies.assert_called_once()

    def test_password_is_not_logged(self):
        vendor = AtomyQuick(config=self._config())
        with self.assertLogs(level='DEBUG') as logs:
            self._login(vendor=vendor)
        self.assertNotIn('secret', '\n'.join(logs.output))


class TestAtomyQuickLoginVideo(_LoginServiceHelpers, BaseTestCase):
    """The login service records the login when PO_RECORD_VIDEO is on and the
    video is saved next to the purchase order's own video."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.target = os.path.join(
            self.tmp.name, 'po', 'video', 'PO-1-login.webm')

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def _video_config(self, **overrides):
        params = dict(PO_RECORD_VIDEO=True, TENANT_NAME='kon',
                      DATA_PATH=self.tmp.name)
        params.update(overrides)
        return self._config(**params)

    def test_no_video_is_requested_when_recording_is_off(self):
        client_cls, _, _, _ = self._login(
            config=self._video_config(PO_RECORD_VIDEO=False))
        self.assertIsNone(
            client_cls.return_value.login.call_args.kwargs['video_name'])
        client_cls.return_value.download_video.assert_not_called()

    def test_video_is_requested_under_the_tenant_and_po_id(self):
        client_cls, _, _, _ = self._login(config=self._video_config())
        self.assertEqual(
            client_cls.return_value.login.call_args.kwargs['video_name'],
            'kon.PO-1')

    def test_video_name_is_cleaned(self):
        client_cls, _, _, _ = self._login(
            config=self._video_config(TENANT_NAME='.my tenant/x'))
        self.assertEqual(
            client_cls.return_value.login.call_args.kwargs['video_name'],
            'my_tenant_x.PO-1')

    def test_reported_video_is_downloaded_next_to_the_po_video(self):
        client_cls, _, _, _ = self._login(
            config=self._video_config(),
            session=self._make_session(video='kon.PO-1'))
        client_cls.return_value.download_video.assert_called_once_with(
            'kon.PO-1', self.target)

    def test_nothing_is_downloaded_when_no_video_is_reported(self):
        """E.g. a reused session: the service ran no browser."""
        client_cls, _, _, _ = self._login(
            config=self._video_config(), session=self._make_session())
        client_cls.return_value.download_video.assert_not_called()

    def test_video_of_a_failed_login_is_downloaded(self):
        error = AtomyLoginServiceError(
            'Turnstile not solved', code='captcha_failed', status=422)
        with patch('app.purchase.models.vendors.atomy_quick.AtomyLoginClient') \
                as client_cls:
            client_cls.return_value.login.side_effect = error
            vendor = AtomyQuick(config=self._video_config())
            with self.assertRaises(PurchaseOrderError) as ctx:
                vendor._AtomyQuick__login_via_service(
                    MagicMock(), self._make_page(), self._make_po())
        self.assertIs(ctx.exception.__cause__, error)
        client_cls.return_value.download_video.assert_called_once_with(
            'kon.PO-1', self.target)

    def test_video_of_rejected_credentials_is_downloaded(self):
        error = AtomyLoginError(username='u123', message='Wrong password')
        with patch('app.purchase.models.vendors.atomy_quick.AtomyLoginClient') \
                as client_cls:
            client_cls.return_value.login.side_effect = error
            vendor = AtomyQuick(config=self._video_config())
            with self.assertRaises(AtomyLoginError) as ctx:
                vendor._AtomyQuick__login_via_service(
                    MagicMock(), self._make_page(), self._make_po())
        self.assertIs(ctx.exception, error)
        client_cls.return_value.download_video.assert_called_once()

    def test_download_failure_does_not_fail_the_login(self):
        vendor = AtomyQuick(config=self._video_config())
        with self.assertLogs(level='WARNING') as logs:
            _, context, _, _ = self._login(
                vendor=vendor, session=self._make_session(video='kon.PO-1'),
                download_side_effect=AtomyLoginServiceError('gone'))
        context.add_cookies.assert_called_once()
        self.assertIn("Failed to save the login video", '\n'.join(logs.output))

    def test_download_failure_keeps_the_login_error(self):
        error = AtomyLoginServiceError('down', code='browser_unavailable',
                                       status=503, retryable=True)
        with self.assertRaises(PurchaseOrderError) as ctx:
            self._login(config=self._video_config(), client_side_effect=error,
                        download_side_effect=AtomyLoginServiceError('gone'))
        self.assertIs(ctx.exception.__cause__, error)



class TestAtomyQuickHelpersUnit(BaseTestCase):
    """Unit tests for browser helpers."""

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


ORDER_LIST_HTML = '''
    <div class="my_odr_gds">
        <ul>
        <li>
            <input type="hidden" name="hSaleNum" value="V-1"/>
            <span class="m-stat">Shipping</span>
        </li>
        <li>
            <input type="hidden" name="hSaleNum" value="V-2"/>
            <span class="m-stat">Order Completed</span>
        </li>
        </ul>
    </div>'''


class TestAtomyQuickStatusUpdateUnit(_LoginServiceHelpers, BaseTestCase):
    """PO status update logs in via the Atomy Login service and requests the
    order list with the session's cookies, User-Agent and proxy."""

    def _make_status_po(self, vendor_po_id, username='u123', password='secret'):
        po = MagicMock()
        po.vendor_po_id = vendor_po_id
        po.customer = SimpleNamespace(username=username, password=password)
        return po

    def _run(self, action, config=None, curl_result=(ORDER_LIST_HTML, 'HTTP/2 200 OK'),
             login_side_effect=None):
        vendor = AtomyQuick(config=config or self._config())
        session = self._make_session(cookie_header='JSESSIONID=abc')
        with patch('app.purchase.models.vendors.atomy_quick.AtomyLoginClient') \
                as client_cls, \
             patch('app.purchase.models.vendors.atomy_quick.invoke_curl',
                   return_value=curl_result) as curl:
            if login_side_effect is not None:
                client_cls.return_value.login.side_effect = login_side_effect
            else:
                client_cls.return_value.login.return_value = session
            result = action(vendor)
            return result, client_cls, curl

    def test_single_po_status_via_login_service(self):
        po = self._make_status_po('V-1')
        result, client_cls, curl = self._run(
            lambda v: v.update_purchase_order_status(po),
            config=self._config(SOCKS5_PROXY='proxy:1080'))
        self.assertIs(result, po)
        po.set_status.assert_called_once_with(p.PurchaseOrderStatus.paid)
        client_cls.assert_called_once_with(self.LOGIN_URL, logger=ANY)
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', socks5_proxy='socks5://proxy:1080', reuse=True)
        curl.assert_called_once()
        args, kwargs = curl.call_args
        self.assertIn('/mypage/orderList', args[0])
        headers = args[2]
        self.assertIn({'Cookie': 'JSESSIONID=abc'}, headers)
        self.assertIn({'Cookie': 'KR_language=en'}, headers)
        self.assertEqual(kwargs['user_agent'], self.USER_AGENT)
        # curl's --socks5 takes host:port without a scheme
        self.assertEqual(kwargs['socks5_proxy'], 'proxy:1080')

    def test_no_proxy_is_sent_as_direct_connection(self):
        po = self._make_status_po('V-1')
        _, client_cls, curl = self._run(
            lambda v: v.update_purchase_order_status(po),
            config=self._config(SOCKS5_PROXY=''))
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', socks5_proxy=None, reuse=True)
        self.assertEqual(curl.call_args.kwargs['socks5_proxy'], '')

    def test_single_po_not_found(self):
        from common.exceptions import NoPurchaseOrderError
        po = self._make_status_po('V-404')
        with self.assertRaises(NoPurchaseOrderError):
            self._run(lambda v: v.update_purchase_order_status(po))
        po.set_status.assert_not_called()

    def test_multiple_pos_status_via_login_service(self):
        po1 = self._make_status_po('V-1')
        po2 = self._make_status_po('V-2')
        _, client_cls, curl = self._run(
            lambda v: v.update_purchase_orders_status(
                SimpleNamespace(name='Sub'), [po1, po2]))
        po1.set_status.assert_called_once_with(p.PurchaseOrderStatus.paid)
        po2.set_status.assert_called_once_with(p.PurchaseOrderStatus.delivered)
        client_cls.return_value.login.assert_called_once()
        self.assertEqual(curl.call_args.kwargs['user_agent'], self.USER_AGENT)

    def test_rejected_credentials_raise_login_error(self):
        po = self._make_status_po('V-1')
        error = AtomyLoginError(username='u123', message='Wrong password')
        with self.assertRaises(AtomyLoginError):
            self._run(lambda v: v.update_purchase_order_status(po),
                      login_side_effect=error)
        with self.assertRaises(AtomyLoginError):
            self._run(lambda v: v.update_purchase_orders_status(
                          SimpleNamespace(name='Sub'), [po]),
                      login_side_effect=error)
        po.set_status.assert_not_called()

    def test_login_service_failure_propagates(self):
        po = self._make_status_po('V-1')
        with self.assertRaises(AtomyLoginServiceError):
            self._run(lambda v: v.update_purchase_orders_status(
                          SimpleNamespace(name='Sub'), [po]),
                      login_side_effect=AtomyLoginServiceError('down'))
        po.set_status.assert_not_called()
