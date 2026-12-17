"""Fills and submits purchase order at Atomy
using quick order"""
from __future__ import annotations

from functools import reduce
import fcntl
import os
from random import uniform
import shutil
from time import sleep
from typing import Any, Optional

from app.models.address import Address
from app.purchase.models.company import Company
from app.purchase.models.purchase_order import PurchaseOrder
# from app.orders.models.subcustomer import Subcustomer
from app.tools import get_html, try_perform
from common.utils.atomy import atomy_login2
from datetime import date, datetime, timedelta
import json
import logging
from pytz import timezone
import re
from patchright.sync_api import Locator, Page, expect, sync_playwright
from patchright.sync_api import TimeoutError as PlaywrightTimeoutError

from app import db
from common.exceptions import (
    AtomyLoginError,
    NoPurchaseOrderError,
    ProductNotAvailableError,
    PurchaseOrderError,
)
from app.orders.models.order_product import OrderProduct, OrderProductStatus
from app.purchase.models import PurchaseOrderStatus
from . import PurchaseOrderVendorBase

URL_BASE = "https://kr.atomy.com"
URL_NETWORK_MANAGER = "http://localhost:5001"
URL_SUFFIX = "_siteId=kr&_deviceType=pc&locale=ko-KR"
ERROR_BAD_ACCOUNT = "Unverified distributor cannot purchase."
ERROR_ADDRESS_EXISTS = "The same shipping address is already registered."
ERROR_OUT_OF_STOCK = "해당 상품코드의 상품은 품절로 주문이 불가능합니다"
ERROR_SHIPPING_INFO = "Shipping information does not exist."
PRODUCTS_ADDED_TO_CART = 'The product has been added.'
# Product can be purchased only at the customer's affiliated branch.
# Atomy has spelled it both "puchase ... at you" and "purchase ... at your"
AFFILIATED_BRANCH_PATTERN = re.compile(
    r"Please pu?r?chase (.+?) at your? affiliated branch")
MESSAGE_INACTIVE = "12개월 무실적 회원으로 일괄정리 대상자입니다. 상품 구매시 대상자에서 제외 됩니다."
MESSAGE_REGISTRATION_NEEDED = "수당발생 안내"
# The visa expiration notice, shown either in Korean (title) or in English (body)
MESSAGES_VISA_EXPIRED = (
    "비자갱신 안내",
    "Your stay visa and period have expired",
)
# Non-blocking warning shown on submitting an order paid via virtual account
MESSAGE_REFUND_DEPOSITOR = "payments made via virtual account must be in the name of"
LOGIN_ATTEMPTS = 3
TURNSTILE_CLICK_MAX_DELAY = 5.0
CHROMIUM_SINGLETON_FILES = ('SingletonLock', 'SingletonCookie', 'SingletonSocket')

ORDER_STATUSES = {
    "Order Placed": PurchaseOrderStatus.posted,
    "Unpaid Deadline": PurchaseOrderStatus.payment_past_due,
    "Shipping": PurchaseOrderStatus.paid,
    "Processing order": PurchaseOrderStatus.paid,
    "Shipped": PurchaseOrderStatus.shipped,
    "Order Completed": PurchaseOrderStatus.delivered,
    "Cancel Order": PurchaseOrderStatus.cancelled,
}

class AffiliatedBranchError(PurchaseOrderError):
    """The order form refused a product that may be purchased only at the
    customer's affiliated branch. The PO is to be retried without it."""
    def __init__(self, po, vendor, product_name: str, message: str):
        super().__init__(po, vendor, message, retry=True, screenshot=True)
        self.product_name = product_name

def remove_stale_profile_singletons(profile_dir: str) -> list[str]:
    """Remove Chromium's profile lock files left by an unclean browser exit.

    The caller must hold the per-profile app lock. Profiles live on a
    persistent volume, while Chromium stores the container hostname and PID in
    SingletonLock. After the container is recreated those are stale and
    Chromium refuses to launch until the files are removed.
    """
    removed = []
    for filename in CHROMIUM_SINGLETON_FILES:
        path = os.path.join(profile_dir, filename)
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        removed.append(filename)
    return removed

def remove_popup(object: Locator, logger: logging.Logger=logging.root):
        popup = object.page.locator('[layer-role="close-button"]')
        sleep(.5)
        if popup.count() > 0:
            logger.debug("Closing unexpected popup")
            try:
                popup.click(timeout=3000)
            except Exception as ex:
                logger.debug("Couldn't click the popup close button: %s", ex)
                try:
                    popup.first.evaluate("e => e.click()", timeout=2000)
                except Exception as inner_ex:
                    logger.debug("Couldn't close the popup at all: %s", inner_ex)

def select_address(page: Page, address_element: Locator, logger: logging.Logger=logging.root):
    logger.debug("Choosing the address. Expect the address list to be closed")
    try_click(address_element.locator('label[for^="rdo-address-selected-"]'),
            lambda: page.wait_for_selector('#btnLyrPayAddrLstClose', state='detached'), check_popups=False)
    # Need to ensure the address is shown
    logger.debug("Waiting for the address to appear")
    page.wait_for_selector('.address-base', state='visible')
    # Wait for the delivery price list to be loaded
    logger.debug("Waiting for the delivery price list to be loaded")
    page.wait_for_function("""
        () => {
            return new Promise(resolve => {
                overpass.require.load(["__CARTGROUP__"], (cartGroup) => {
                    resolve(cartGroup?.dlvpCartGroupList?.[0]?.deliPriceList?.length > 0);
                });
            });
        }
    """, timeout=30000)
    logger.debug("Address should be set now")


def triage_error(message: str, page: Page, po: PurchaseOrder, logger: logging.Logger=logging.root):
    if ERROR_SHIPPING_INFO in message:
        logger.info("The shipping information is missing.")
        verify_address_set(page, po.address, logger)
    return

def try_click(object: Locator, execute_criteria, retries=3, check_popups: bool=True,
              logger: logging.Logger=logging.root):
    exception = Exception(f"Failed to click the object after {retries} retries.")
    ### Last resort debugging screenshot
    # object.page.screenshot(
    #     path=f'{logger.name}-{datetime.now().strftime("%Y%m%d%H%M%S.%f")}.png',
    #     full_page=True)
    for _ in range(retries):
        try:
            if check_popups:
                remove_popup(object, logger)
            object.click(timeout=10000)
            execute_criteria()
            sleep(.7)
            return
        except Exception as e:
            if 'intercepts pointer events' in str(e):
                logger.debug("Click intercepted by another element.")
                remove_popup(object, logger)
            else:
                logger.debug(str(e))
            exception = e
            if _ < retries - 1:
                logger.debug(f"Retrying click on {object}")
    raise exception

def fill(object: Locator, data: str, logger: logging.Logger=logging.root):
    exc: Optional[Exception] = None
    object.fill(data)
    for _ in range(5):
        try:
            expect(object).to_have_value(data, timeout=5000)
            return
        except Exception as e:
            exc = e
            logger.warning("The value is not set yet. Waiting...")
            sleep(1)
    raise PurchaseOrderError(message=f"Failed to fill the field with value {data}") from exc

def find_address(page: Page, base_address: str):
    fill(page.locator('#lyr_pay_sch_bx33'), base_address)  # Base address
    try_click(page.locator('button[address-role="search-button"]'),
              lambda: page.wait_for_selector('[address-role="result"]'), check_popups=False)
    found_addresses = page.locator('button[address-role="select-button"]')
    if found_addresses.count() < 1:
        raise Exception(f"The base address {base_address} is invalid")
    try_click(found_addresses.first,
              lambda: page.wait_for_selector('[address-role="result"]', state='detached'), check_popups=False)
    
def find_existing_address(page: Page, address: Address) -> Optional[Locator]:
    addresses = page.locator('#dlvp_list > dl.lyr-address').all()
    # print(f"Found {len(addresses)} addresses")
    for address_element in addresses:
        # print(f"Address: {address_element.get_attribute('data-recvr-post-no')}"
        #       f"         {address_element.get_attribute('data-recvr-base-addr')}"
        #       f"         {address_element.get_attribute('data-recvr-dtl-addr')}")
        if address_element.get_attribute('data-recvr-post-no') \
            and ((address_element.get_attribute('data-recvr-base-addr') or '') in address.address_1
                 or address.address_1 in (address_element.get_attribute('data-recvr-base-addr') or '')) \
            and ((address_element.get_attribute('data-recvr-dtl-addr') or '') in address.address_2
                 or address.address_2 in (address_element.get_attribute('data-recvr-dtl-addr') or '')):
            return address_element
    return None
    # data-dlvp-nm="Valentina" 
    # data-dlvp-memo="문 앞에 놓아주세요." 
    # data-recvr-post-no="15211" 
    # data-recvr-base-addr="경기도 안산시 단원구 석수동길 57" 
    # data-recvr-dtl-addr="302호" 
    # data-cell-no="010-7563-8479" 
    # data-deli-state="경기도" 
    # data-deli-city="안산시 단원구"

def create_address(page: Page, address: Address, phone: str):
    addresses_loc = page.locator('#dlvp_list > dl.lyr-address')
    existing_addresses_count = addresses_loc.count()
    try_click(page.locator('#btnOrderDlvpReg'),
        lambda: page.wait_for_selector('div.lyr-pay_addr_add'))
    fill(page.locator('#dlvpNm'), address.name)
    fill(page.locator('#cellNo'), phone.replace('-', ''))
    page.locator('#btnAdressSearch').click()
    find_address(page, address.address_1)  # base address
    # If the found base address is different than provided one
    # there is a chance it exists and just wasn't found
    found_base_address = page.locator('#baseAddr').text_content() or ''
    if not (
        found_base_address in address.address_1 or
        address.address_1 in found_base_address ):
        address.address_1 = found_base_address
        existing_address = find_existing_address(page, address)
        if existing_address:
            try_click(
                page.locator('//button[@id="btnSubmit"]/preceding-sibling::*[1]'),
                lambda: page.wait_for_selector('div.lyr-pay_addr_add', state='detached'), check_popups=False)
            return existing_address
    fill(page.locator('#dtlAddr'), address.address_2)
    page.locator('#dtlAddr').dispatch_event('keyup')          
    try_click(page.locator('#btnSubmit'),
        lambda: page.wait_for_selector('div.lyr-pay_addr_add', state='detached'),
        check_popups=False)
    while addresses_loc.count() == existing_addresses_count:
        sleep(1)
    return find_existing_address(page, address)

def ensure_address_set(page, address_element, address, logger):
    while not verify_address_set(page, address, logger):
        logger.warning("Address was not set properly. Retrying...")
        try_click(
            page.locator('button[data-owns="lyr_pay_addr_lst"]'),
            lambda: page.locator('#lyr_pay_addr_lst').wait_for(timeout=5000))
        select_address(page, address_element, logger)
        sleep(2)

def is_login_enabled(page: Page) -> bool:
    """Returns whether the login submit button is enabled."""
    try:
        return bool(page.evaluate(
            "() => !document.querySelector('.login_btn button')?.disabled"))
    except Exception:
        return False

def solve_turnstile(page: Page, logger: logging.Logger=logging.root) -> bool:
    """Waits for the Cloudflare Turnstile challenge of the login form to be
    solved. The challenge is rendered in a cross-origin iframe, so its
    checkbox is clicked through that frame. Returns whether the login button
    became enabled."""
    for _ in range(15):
        if is_login_enabled(page):
            return True
        sleep(.2)
    logger.info("Cloudflare Turnstile challenge is shown, solving it")
    for attempt in range(3):
        delay = uniform(0, TURNSTILE_CLICK_MAX_DELAY)
        logger.debug("Waiting %.1fs before clicking Turnstile checkbox", delay)
        sleep(delay)
        if is_login_enabled(page):
            logger.info("Cloudflare Turnstile challenge solved")
            return True
        clicked = False
        for frame in page.frames:
            if 'challenges.cloudflare.com' not in frame.url:
                continue
            try:
                # The checkbox may appear in the frame a bit after the frame
                # itself, so let the click wait for it.
                frame.locator(
                    'input[type="checkbox"], label, #challenge-stage'
                ).first.click(timeout=5000)
                clicked = True
                logger.debug("Clicked Turnstile checkbox (attempt %s)", attempt + 1)
                break
            except Exception as ex:
                logger.debug("Couldn't click Turnstile checkbox: %s", ex)
        if not clicked:
            try:
                widget = page.locator(
                    'iframe[src*="challenges.cloudflare.com"]').first
                box = widget.bounding_box()
                if box:
                    page.mouse.click(box['x'] + 30, box['y'] + box['height'] / 2)
                    clicked = True
                    logger.debug("Clicked Turnstile widget by coordinates")
            except Exception as ex:
                logger.debug("Couldn't click Turnstile widget: %s", ex)
        for _ in range(30):
            if is_login_enabled(page):
                logger.info("Cloudflare Turnstile challenge solved")
                return True
            sleep(.5)
    return False

def close_notices(page: Page, logger: logging.Logger=logging.root):
    """Closes notice layers (PV status, promotions) blocking the page."""
    selectors = (
        'a.arr[name="setDayPrimeSolutionCookieBtn"]',
        'div.layer-wrap button.layer-close',
        'div.layer-wrap button[layer-role="close-button"]',
    )
    for _ in range(5):
        closed = False
        for selector in selectors:
            for notice in page.locator(selector).all():
                try:
                    if not notice.is_visible():
                        continue
                    try:
                        notice.click(timeout=2000)
                    except Exception:
                        # Some notice carousels never stop animating and
                        # locator.click() waits for stability forever.
                        # The timeout also bounds stale locators after the
                        # previous notice was closed.
                        notice.evaluate("e => e.click()", timeout=2000)
                    logger.debug("Closed notice with %s", selector)
                    closed = True
                except Exception as ex:
                    logger.debug("Couldn't close notice %s: %s", selector, ex)
        if not closed:
            break

def contains_message(text: str, message: str) -> bool:
    """Returns whether the text contains the message, ignoring the case and
    whitespace differences (line breaks, non-breaking spaces etc.)"""
    return ' '.join(message.split()).lower() in ' '.join(text.split()).lower()

def is_visa_message(text: str) -> bool:
    """Returns whether the text is the visa expiration notice."""
    return any(contains_message(text, message) for message in MESSAGES_VISA_EXPIRED)

def handle_login_alert(user, page: Page, logger: logging.Logger=logging.root):
    sleep(1)
    message = page.locator('div#layer_alert, div#lyr_login_allowance').first.text_content() or ''
    if MESSAGE_INACTIVE in message:
        logger.warning("The account is inactive. Can proceed")
        # try_click(
        #     page.locator('button[layer-role="confirm-button"]'),
        #     lambda: page.wait_for_selector('div#layer_alert', state='detached'))
    elif is_visa_message(message):
        logger.warning(
            "Visa of %s has expired, the account is converted to consumer. "
            "Can proceed", user.username)
    elif MESSAGE_REGISTRATION_NEEDED in message:
        logger.warning("The account needs additional registration. Can proceed")
        raise AtomyLoginError(username=user.username, message=message)
    else:
        raise AtomyLoginError(username=user.username, password=user.password, message=message)
    page.goto(f"{URL_BASE}/main")

def get_receiver_name(purchase_order: PurchaseOrder, template: str) -> str:
    order_id_parts = purchase_order.id[8:].split("-")
    parts = {
        "id0": order_id_parts[0],
        "id1": order_id_parts[1],
        "id2": order_id_parts[2][1:],
        "company": purchase_order.company,
    }
    return template.format(**parts)

def confirm_password_if_required(
        page: Page, password: str,
        logger: logging.Logger = logging.root) -> bool:
    """Confirms the account password when Atomy asks to reconfirm it before
    editing personal information. Returns whether confirmation was required."""
    password_input = page.locator('#pwd')
    try:
        if not password_input.is_visible():
            return False
    except Exception:
        return False
    logger.info("Password confirmation is requested, entering the password")
    password_input.fill(password)
    password_input.dispatch_event('keyup')
    confirm_button = page.locator('#checkInfoConfirm')
    expect(confirm_button).to_be_enabled(timeout=5000)
    confirm_button.click(timeout=10000)
    expect(password_input).to_be_hidden(timeout=10000)
    logger.debug("Password confirmed")
    return True

def wait_for_address_form_closed(
        page: Page, edit_window: Locator, password: str,
        logger: logging.Logger, timeout: float = 10) -> None:
    """Waits for the address edit form to close, confirming the password if
    Atomy asks for it when saving the address."""
    password_confirmed = False
    for _ in range(int(timeout / .2)):
        if not password_confirmed and confirm_password_if_required(
                page, password, logger):
            password_confirmed = True
        try:
            if not edit_window.is_visible():
                return
        except Exception:
            return
        sleep(.2)
    raise PlaywrightTimeoutError("The address form was not closed")

def masked_text_pattern(text: str) -> re.Pattern[str]:
    """Returns a pattern matching the text as Atomy displays it: either in full
    or with any characters masked by asterisks (Irina 0527 -> Iri****527)."""
    chars = ''.join(rf'(?:{re.escape(c)}|\*)' for c in text.strip())
    return re.compile(rf'^\s*{chars}\s*$')

def update_address(address_element: Locator, name: str, address: Address,
                   password: str, logger: logging.Logger) -> Locator:
    logger.debug("Updating address name to %s", name)
    logger.debug("Finding the address edit button and clicking it")
    page = address_element.page
    edit_window = page.locator('#lyr_pay_addr_add')
    try_click(
        address_element.locator('button[data-owns="lyr_pay_addr_edit"]'),
        lambda: page.wait_for_selector(
            '#pwd:visible, #lyr_pay_addr_add:visible', timeout=5000))
    confirm_password_if_required(page, password, logger)
    expect(edit_window).to_be_visible(timeout=10000)
    is_name_changed = False
    new_address_element: Optional[Locator] = None
    try:
        logger.debug("Filling the address name")
        fill(edit_window.locator('#dlvpNm'), name)
        is_name_changed = True
    except Exception as e:
        logger.warning("Couldn't set the address name. Leaving as is")
        logger.warning(str(e))
    logger.debug("Submitting the address form")
    submit_button = edit_window.locator('#btnSubmit')
    if submit_button.is_disabled():
        logger.error("The detailed address is missing. Adding...")
        fill(edit_window.locator('#dtlAddr'), address.address_2)
        edit_window.locator('#dtlAddr').dispatch_event('keyup')          
    try_click(
        submit_button,
        lambda: wait_for_address_form_closed(
            page, edit_window, password, logger),
        check_popups=False)
    logger.debug("Address form submitted. Expecting the address list to be shown again")
    if is_name_changed:
        for _ in range(5):
            try:
                logger.debug("Verifying the address name is updated")
                new_address_element = find_existing_address(address_element.page, address)
                if new_address_element is None:
                    raise Exception("The updated address is not found in the address list")
                expect(new_address_element.locator('dt>b')).to_have_text(
                    masked_text_pattern(name), timeout=5000)
                break
            except Exception as e:
                logger.warning("The address name is not updated yet. Retrying...")
                logger.warning(str(e))
                sleep(1)
    return new_address_element if new_address_element is not None else address_element

def verify_address_set(page: Page, address: Address, logger: logging.Logger):
    try:
        address_element = page.evaluate("$('.address-base').css('display')", isolated_context=False)
        cartGroup = page.evaluate('() => new Promise(r => overpass.require.load(["__CARTGROUP__"], r))', isolated_context=False)
        deliForm = page.evaluate('() => new Promise(r => overpass.require.load(["__SHEET__"], r)).then(sheet => sheet.data.deliForm)', isolated_context=False)
        myCenter = page.evaluate('() =>  new Promise(r => overpass.require.load(["/common/const"], r)).then(c => c.VD_VEND_DELI_FORM_CD_MY_CENTER)', isolated_context=False)
        mbrInfo = page.evaluate('() => new Promise(r => overpass.require.load(["mbrInfo"], r))', isolated_context=False)
        assert address_element != 'none', "The address block is not shown"
        dlvpCartGroupList = cartGroup.get('dlvpCartGroupList', [])
        deliPriceLists = [ l.get('deliPriceList', []) for l in dlvpCartGroupList ]
        # logger.debug(f"Delivery price lists: {deliPriceLists}")
        assert all([ len(l) > 0 for l in deliPriceLists ]), "The delivery price list is empty, probably because the shipping information is not set"
        if (deliForm == myCenter and mbrInfo.get('siteNo', '') in ['KZ', 'UZ']) \
            and deliPriceLists[0][0].get('deliCostAmt', 0) > 0:
            logger.debug(f'deliForm: {deliForm}')
            logger.debug(f'site: {mbrInfo.get("siteNo", "")}')
            logger.debug(f'deliCostAmt: {deliPriceLists[0][0].get("deliCostAmt", 0)}')
            raise Exception(f"deliCostAmt is {deliPriceLists[0][0].get('deliCostAmt', 0)} "
                            "while the deliForm == myCenter and site is KZ or UZ")
        used_address = dlvpCartGroupList[0].get('address', {})
        assert used_address.get('recvrBaseAddr', '') == address.address_1 \
               or used_address.get('recvrDtlAddr', '') == address.address_2 \
               or str(used_address.get('recvrPostNo', '')) == address.zip, \
            f"None of address components match. " + \
            f"Expected: {address.address_1}, {address.address_2}, {address.zip}, " + \
            f"actual: {used_address.get('recvrBaseAddr', '')}, {used_address.get('recvrDtlAddr', '')}, {used_address.get('recvrPostNo', '')}"

        return True
    except Exception as e:
        logger.warning("The shipping information is not properly set.")
        logger.warning(str(e))
        return False
    
class AtomyQuick(PurchaseOrderVendorBase):
    """Manages purchase order at Atomy via quick order"""

    __purchase_order: PurchaseOrder = None  # type: ignore
    
    def __init__(
        self,
        browser=None,
        logger: Optional[logging.Logger] = None,
        config: dict[str, Any] = {},
    ):
        super().__init__()
        log_level = None
        if logger:
            log_level = logger.level
        else:
            if config:
                log_level = config["LOG_LEVEL"]
            else:
                log_level = logging.INFO
        logging.basicConfig(level=log_level)
        logger = logging.getLogger()
        logger.setLevel(log_level)  # type: ignore
        self.__original_logger = self._logger = logger
        self._logger.info(logging.getLevelName(self._logger.getEffectiveLevel()))
        if not config:
            from flask import current_app
            config = current_app.config
        self.__config: dict[str, Any] = config
        _data_path = self.__config.get('DATA_PATH', '/app/data')
        if not os.path.isabs(_data_path):
            _data_path = os.path.join(os.getcwd(), _data_path)
        self.__profile_path = os.path.join(_data_path, 'browser_profiles')
        self.__screenshots_path = os.path.join(_data_path, 'po')
        os.makedirs(self.__screenshots_path, exist_ok=True)
        self.__video_path = os.path.join(_data_path, 'po', 'video')
        self._retries = 3
        # PO ID -> names of products to be purchased at an affiliated branch
        self.__branch_only_products: dict[str, set[str]] = {}

    def __str__(self):
        return "Atomy - Quick order"

    def post_purchase_order(
        self, purchase_order
    ) -> tuple[PurchaseOrder, dict[str, str]]:
        """Posts a purchase order to Atomy based on provided purchase order data

        :param purchase_order:PurchaseOrder purchase order to be posted
        :returns: tuple[PurchaseOrder, dict[str, str]] posted purchase order
            and the list of products that couldn't be ordered"""
        self._logger = self.__original_logger.getChild(purchase_order.id)
        # First check whether purchase date set is in acceptable bounds
        # if not self.__is_purchase_date_valid(purchase_order.purchase_date):
        #     if purchase_order.purchase_date < datetime.now().date():
        #         raise PurchaseOrderError(
        #             purchase_order, self,
        #             f"The purchase date {purchase_order.purchase_date} is not available"
        #         )
        #     self._logger.info(
        #         "Skip <%s>: purchase date is %s",
        #         purchase_order.id,
        #         purchase_order.purchase_date,
        #     )
        #     return purchase_order, {}
        self.__purchase_order = purchase_order
        self._logger.debug("Initializing playwright")
        lock_file = None
        with sync_playwright() as p:
            record_video = self.__config.get('PO_RECORD_VIDEO', False)
            if record_video:
                os.makedirs(self.__video_path, exist_ok=True)
            browser: Any = None
            context: Any = None
            try:
                if self.__config.get('BROWSER_URL'):
                    self._logger.debug("Connecting to the browser")
                    try:
                        browser = p.chromium.connect(self.__config['BROWSER_URL'])
                    except Exception:
                        self._logger.error(
                            "Failed to connect to the browser via `connect`. "
                            "Try connecting via CDP.", exc_info=True)
                        browser = p.chromium.connect_over_cdp(self.__config['BROWSER_URL'])
                    context = browser.new_context(
                        no_viewport=True,
                        record_video_dir=self.__video_path if record_video else None,
                        record_video_size={"width": 1420, "height": 1080} if record_video else None,
                    )
                else:
                    self._logger.debug("Starting the browser")
                    username = str(purchase_order.customer.username)
                    profile_dir = os.path.join(self.__profile_path, username)
                    os.makedirs(profile_dir, exist_ok=True)
                    lock_file = open(
                        os.path.join(self.__profile_path, f"{username}.lock"), 'w')
                    fcntl.flock(lock_file, fcntl.LOCK_EX)
                    removed = remove_stale_profile_singletons(profile_dir)
                    if removed:
                        self._logger.debug(
                            "Removed stale Chromium profile locks for %s: %s",
                            username, ", ".join(removed))
                    channel = self.__config.get('BROWSER_CHANNEL') or 'chrome'
                    launch_args = dict(
                        user_data_dir=profile_dir,
                        headless=False,
                        no_viewport=True,
                        proxy={
                            "server": f"socks5://{self.__config['SOCKS5_PROXY']}"
                        } if self.__config.get('SOCKS5_PROXY') else None,
                        record_video_dir=self.__video_path if record_video else None,
                        record_video_size={"width": 1420, "height": 1080} if record_video else None,
                    )
                    try:
                        context = p.chromium.launch_persistent_context(
                            channel=channel, **launch_args)
                    except Exception as channel_ex:
                        # On Linux arm64 branded Google Chrome is unavailable and
                        # only Patchright's bundled Chromium is installed.
                        error = str(channel_ex)
                        if channel != 'chrome' or not (
                                'not found' in error or "doesn't exist" in error):
                            raise
                        self._logger.warning(
                            "Google Chrome is not available (%s). "
                            "Falling back to bundled Chromium.", error)
                        context = p.chromium.launch_persistent_context(**launch_args)
                page = context.pages[0] if context.pages else context.new_page()
            except Exception:
                if context is not None:
                    try:
                        context.close()
                    except Exception as close_ex:
                        self._logger.warning(
                            "Failed to close the browser context: %s", close_ex)
                elif browser is not None:
                    try:
                        browser.close()
                    except Exception as close_ex:
                        self._logger.warning(
                            "Failed to close the browser: %s", close_ex)
                if lock_file is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                    lock_file.close()
                raise
            try:

                self.__login(page, purchase_order)
                self.__init_quick_order(page)
                self.__set_purchase_date(page, purchase_order.purchase_date)
                ordered_products, unavailable_products = self.__add_products(
                    page, purchase_order.order_products
                )
                self.__set_receiver_mobile(page, purchase_order.contact_phone)
                self.__set_receiver_name(page, purchase_order)
                self.__set_receiver_address(page,
                    purchase_order.address,
                    purchase_order.payment_phone
                )
                self.__set_local_shipment(page, ordered_products)
                self.__set_payment_params(page, purchase_order)
                self.__set_tax_info(page, purchase_order)
                po_params = self.__submit_order(page)
                self._logger.info("Created order %s", po_params[0])
                purchase_order.vendor_po_id = po_params[0]
                purchase_order.payment_account = po_params[1]
                purchase_order.total_krw = po_params[2]
                db.session.flush() # type: ignore
                self._set_order_products_status(
                    ordered_products, OrderProductStatus.purchased
                )
                return purchase_order, unavailable_products
            except AtomyLoginError as ex:
                self._logger.warning("Couldn't log on as a customer %s", str(ex.args))
                raise ex
            except PurchaseOrderError as ex:
                self._logger.warning(ex)
                if ex.screenshot:
                    try:
                        page.screenshot(path=f'{self.__screenshots_path}/failed-{purchase_order.id}.png', full_page=True, timeout=5000)
                    except Exception as screenshot_ex:
                        self._logger.warning("Failed to take screenshot: %s", screenshot_ex)
                if isinstance(ex, AffiliatedBranchError):
                    # Doesn't consume retries: each such retry skips one more
                    # product and a repeated product fails the PO
                    self._logger.warning(
                        "Retrying %s without '%s'", purchase_order.id,
                        ex.product_name)
                elif ex.retry and self._retries > 0:
                    self._retries -= 1
                    self._logger.warning("Retrying %s", purchase_order.id)
                else:
                    raise ex
            except Exception as ex:
                self._logger.exception("Failed to post an order %s", purchase_order.id)
                try:
                    page.screenshot(path=f'{self.__screenshots_path}/failed-{purchase_order.id}.png', full_page=True, timeout=5000)
                except Exception as screenshot_ex:
                    self._logger.warning("Failed to take screenshot: %s", screenshot_ex)
                raise ex
            finally:
                video = page.video if record_video else None
                try:
                    context.close()
                except Exception as close_ex:
                    self._logger.warning("Failed to close the browser context: %s", close_ex)
                if video:
                    try:
                        target = os.path.join(
                            self.__video_path, f'{purchase_order.id}.webm'
                        )
                        try:
                            video.save_as(target)
                        except Exception as save_ex:
                            # Persistent-context videos are finalized on disk
                            # when the context closes; save_as() may fail with
                            # TargetClosedError after that.
                            source = video.path()
                            if not os.path.exists(source):
                                raise save_ex
                            shutil.move(source, target)
                        self._logger.info("Video saved to %s", target)
                    except Exception as video_ex:
                        self._logger.warning("Failed to save video: %s", video_ex)
                if browser is not None:
                    try:
                        browser.close()
                    except Exception as close_ex:
                        self._logger.warning("Failed to close the browser: %s", close_ex)
                if lock_file is not None:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                    lock_file.close()

        # Only way to reach here is the retry is needed
        return self.post_purchase_order(purchase_order)

    def __login(self, page: Page, purchase_order: PurchaseOrder):
        self._logger.info("Logging in as %s", purchase_order.customer.username)
        page.goto(f"{URL_BASE}/login")
        # Wait for the login form to be fully rendered before interacting.
        # A persistent profile may still be authenticated: then the login form
        # never appears and the site redirects to the main page.
        try:
            page.locator("div.login_form").wait_for(state="visible", timeout=10000)
        except PlaywrightTimeoutError:
            self._logger.info(
                "Login form is not shown, the profile is already logged in")
            if not page.url.startswith(f"{URL_BASE}/main"):
                page.goto(f"{URL_BASE}/main")
            page.wait_for_load_state()
            self._logger.debug("Logged in as %s", purchase_order.customer.username)
            return
        # Dismiss any promotional popup that might intercept the login button click
        close_btn = page.locator('button[layer-role="close-button"]')
        if close_btn.count() > 0:
            try:
                close_btn.first.click(timeout=3000)
            except Exception:
                pass
        page.fill("#login_id", str(purchase_order.customer.username))
        page.fill("#login_pw", str(purchase_order.customer.password))
        if not solve_turnstile(page, self._logger):
            raise AtomyLoginError(
                username=purchase_order.customer.username,
                message="Cloudflare Turnstile challenge is not solved")
        page.click(".login_btn button")
        # Race: resolve when alert appears OR login form disappears.
        # Returns 'alert', 'visa' or 'form_gone' so we know which condition
        # triggered without relying on page.url (which may still be /login
        # during navigation).
        # Use specific login-alert IDs to avoid matching promotional/next-page popups.
        # div#layer_alert   → wrong credentials / inactive account
        # div#lyr_login_allowance → registration required
        # div.layer-box with visa message → visa expired, account became consumer
        visa_box = page.locator(', '.join(
            f'div.layer-box:has-text("{message}"):visible'
            for message in MESSAGES_VISA_EXPIRED))
        for _ in range(LOGIN_ATTEMPTS):
            triggered = page.wait_for_function(
                """(visaMessages) => {
                    const form  = document.querySelector('div.login_form');
                    if (!form || form.offsetParent === null) return 'form_gone';
                    const alert = document.querySelector('div#layer_alert, div#lyr_login_allowance');
                    if (alert && alert.getBoundingClientRect().height > 0) return 'alert';
                    const visa = Array.from(document.querySelectorAll('div.layer-box'))
                        .filter(box => box.getBoundingClientRect().height > 0)
                        .some(box => {
                            const text = box.textContent.replace(/\\s+/g, ' ').toLowerCase();
                            return visaMessages.some(m => text.includes(m.toLowerCase()));
                        });
                    if (visa) return 'visa';
                    return false;
                }""",
                arg=list(MESSAGES_VISA_EXPIRED),
                timeout=30000
            ).json_value()
            if triggered != 'visa':
                break
            self._logger.warning(
                "Visa of %s has expired, the account is converted to consumer. "
                "Closing the visa renewal notice and proceeding",
                purchase_order.customer.username)
            sleep(1)
            visa_box.locator('[layer-role="close-button"]').click()
            visa_box.wait_for(state='hidden', timeout=10000)
            # Closed too early the popup disappears but the login doesn't
            # redirect. The session is set already so just go on
            try:
                page.locator('div.login_form').wait_for(state='hidden', timeout=10000)
            except PlaywrightTimeoutError:
                self._logger.warning("Login didn't proceed after closing the visa notice")
                page.goto(f"{URL_BASE}/main")
        else:
            raise AtomyLoginError(
                username=purchase_order.customer.username,
                message="Visa expiration notice keeps appearing")
        if triggered == 'alert':
            handle_login_alert(purchase_order.customer, page, self._logger)
            page.locator('div.login_form').wait_for(state='detached', timeout=10000)
        page.wait_for_load_state()
        if not page.url.startswith(f"{URL_BASE}/main"):
            self._logger.debug(
                "Post-login page is %s, navigating to the main page", page.url)
            page.goto(f"{URL_BASE}/main")
            page.wait_for_load_state()
        self._logger.debug("Logged in as %s", purchase_order.customer.username)

    def __init_quick_order(self, page):
        """Initializes the quick order. Doesn't return anything but essential
        for order creation"""
        self._logger.info("Closing notices")
        close_notices(page, self._logger)
        self._logger.info('Changing language')
        page.locator('button.lang:visible').first.wait_for(state='visible', timeout=10000)
        page.evaluate('overpass.util.setLanguage("en");', isolated_context=False)
        try:
            page.wait_for_load_state("networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            self._logger.debug(
                "The page didn't become network idle after changing language")
        # Switching the language reloads the page and re-opens the notices
        close_notices(page, self._logger)
        # try:
        #     page.locator('button[layer-role="close-button"]').click()
        # except Exception as e:
        #     pass  # No popup to close
        self._logger.info('Opening Quick Order')
        try_click(page.locator('a[href^="javascript:overpass.cart.regist"]'),
                  lambda: page.wait_for_url(f"{URL_BASE}/order/sheet*", timeout=30000),
                  logger=self._logger)
        page.wait_for_load_state()
        if page.locator(f'//p[@layer-role="message" and text() = "{ERROR_BAD_ACCOUNT}"]').count() > 0:
            raise PurchaseOrderError(self.__purchase_order, self, ERROR_BAD_ACCOUNT)
        
    def __remove_cart_item_by_name(self, page: Page, product_name: str) -> Optional[str]:
        """Finds a cart item by product name and removes it.

        :returns: the goods-cart-role value (product ID) if removed, None otherwise"""
        cart_items = page.locator('li[goods-cart-role]')
        for item in cart_items.all():
            if product_name in (item.text_content() or ''):
                cart_id = item.get_attribute('goods-cart-role')
                self._logger.info("Removing cart item '%s' (id: %s)", product_name, cart_id)
                item.locator('div.cls button[item-role="delete-button"]').click()
                return cart_id
        self._logger.warning("Cart item '%s' not found for removal", product_name)
        return None

    def __register_cart(self, page: Page,
                        _previously_removed: dict[str, str] | None = None) -> dict[str, str]:
        """Registers the cart with the products to be ordered.

        :returns: dict of {cart_product_id: reason} for products removed as unavailable"""
        self._logger.info("Registering cart")
        try_click(page.locator('[cart-role="quick-cart-send"]'),
            lambda: page.wait_for_selector('button[layer-role="close-button"]'),
            logger=self._logger)
        message = page.locator('//p[@layer-role="message"]').all_text_contents()
        affiliated_branch_errors = [
            m for m in message if AFFILIATED_BRANCH_PATTERN.search(m)
        ]
        if affiliated_branch_errors:
            try_click(
                page.locator('[layer-role="close-button"]'),
                lambda: page.wait_for_selector('[cart-role="quick-cart-send"]'),
                check_popups=False, logger=self._logger)
            removed_products = {}
            for error_msg in affiliated_branch_errors:
                match = AFFILIATED_BRANCH_PATTERN.search(error_msg)
                if match:
                    product_id = self.__remove_cart_item_by_name(page, match.group(1))
                    if product_id:
                        removed_products[product_id] = error_msg
            all_removed = {**(_previously_removed or {}), **removed_products}
            if page.locator('li[goods-cart-role]').count() == 0:
                raise PurchaseOrderError(
                    self.__purchase_order, self,
                    f"No products left in cart after removing unavailable products: "
                    f"{list(all_removed.keys())}"
                )
            more_removed = self.__register_cart(page, all_removed)
            removed_products.update(more_removed)
            return removed_products
        if PRODUCTS_ADDED_TO_CART not in message:
            raise PurchaseOrderError(self.__purchase_order, self,
                message, screenshot=True)
        try_click(
            page.locator('[layer-role="close-button"]'),
            lambda: page.wait_for_selector('#schInput', state='detached'),
            check_popups=False, logger=self._logger)
        return {}

    def __get_order_details(self, page: Page) -> dict[str, Any]:
        page.wait_for_load_state('networkidle')
        ord_data = [ m.string 
            for m in [
                re.search(r"JSON.parse\((.*)\)", s.text_content() or '')
                for s in page.locator('script').all()
            ] if m != None
        ][0]
        vendor_po = re.search(r"saleNum.*?(\d+)", ord_data).group(1) #type: ignore
        payment_account = re.search(r"ipgumAccountNo.*?(\d+)", ord_data).group(1) #type: ignore
        total = re.search(r"ipgumAmt.*?(\d+)", ord_data).group(1) #type: ignore
        return {
            "vendor_po": vendor_po,
            "payment_account": payment_account,
            "total_price": total,
        }

    def __add_products(self, page, order_products: list[OrderProduct]
            ) -> tuple[list[tuple[OrderProduct, str]], dict[str, str]]:
        """Adds products to be purchased.
        :param order_products: products to be ordered
        :type order_products: list[OrderProduct]
        :returns: list of tuples of ordered products and their entry in the cart
                  and dictionary of products that unavailable along with unavailability reason
        :rtype: tuple[list[tuple[OrderProduct, str]], dict[str, str]]
        """
        self._logger.info("Adding products")
        ordered_products = []
        unavailable_products = {}
        # Open the product search form
        sleep(3)
        try:
            try_click(page.locator('button[quick-form-button="search"]'),
                    lambda: page.wait_for_selector('#schInput', timeout=10000),
                    logger=self._logger)
        except:
            # At this point there should be no issue
            # Therefore the PO will be retried
            self._logger.error("Couldn't open the product search form")
            raise PurchaseOrderError(self.__purchase_order, self,
                "Couldn't open the product search form", retry=True, screenshot=True)
        for op in order_products:
            self._logger.info("Adding product %s", op.product_id)
            if not op.product.purchase:
                self._logger.warning(
                    "The product %s is exempted from purchase", op.product_id
                )
                continue
            if op.quantity <= 0:
                self._logger.warning(
                    "The product %s has wrong quantity %s", op.product_id, op.quantity
                )
                continue
            try:
                product_id = op.product_id.zfill(6)
                if not self.__is_product_allowed(page, product_id):
                    raise ProductNotAvailableError(
                        product_id, 
                        f"The product {product_id} is not allowed for user {self.__purchase_order.customer.username}")
                product_object, product_info = self.__get_product_by_id(page, product_id)
                fill(product_object, str(op.quantity))

                op.product.separate_shipping = bool(
                    int(product_info.get("isIndividualDelivery") or 0)
                )
                ordered_products.append((op,))
                self._logger.info("Added product %s", op.product_id)
            except ProductNotAvailableError as ex:
                self._logger.warning(
                    "Product %s is not available: %s", ex.product_id, ex.message
                )
                unavailable_products[ex.product_id] = ex.message
            except PurchaseOrderError as ex:
                raise ex
            except Exception:
                self._logger.exception("Couldn't add product %s", op.product_id)
        
        if len(ordered_products) == 0:
            raise PurchaseOrderError(
                self.__purchase_order,
                self,
                f"No available products are in the PO. Unavailable products:\n{unavailable_products}",
            )
        # Register the cart with the products to be ordered
        cart_unavailable = self.__register_cart(page)
        self.__check_affiliated_branch_notice(page)
        for product_id, reason in cart_unavailable.items():
            matched = next(
                (t for t in ordered_products if t[0].product_id.zfill(6) == product_id),
                None
            )
            if matched:
                unavailable_products[matched[0].product_id] = reason
                ordered_products.remove(matched)
            else:
                self._logger.warning(
                    "Couldn't match cart item %s to an ordered product", product_id
                )
        return ordered_products, unavailable_products

    def __check_affiliated_branch_notice(self, page: Page):
        """After the cart registration the order form may show a (non-modal)
        notice that a product can be purchased only at the affiliated branch.
        Remembers the product and requests the PO retry, in which the product
        is skipped as unavailable"""
        notice = page.get_by_text(AFFILIATED_BRANCH_PATTERN).filter(visible=True)
        page.locator('#psn-txt_1_0').or_(notice).first.wait_for(
            state='visible', timeout=30000)
        if notice.count() == 0:
            return
        message = (notice.first.text_content() or '').strip()
        product_name = AFFILIATED_BRANCH_PATTERN.search(message).group(1).strip() #type: ignore
        skipped = self.__branch_only_products.setdefault(
            self.__purchase_order.id, set())
        if product_name in skipped:
            raise PurchaseOrderError(self.__purchase_order, self,
                f"'{product_name}' is still in the order after being skipped: "
                f"{message}", screenshot=True)
        skipped.add(product_name)
        self._logger.warning(
            "'%s' can be purchased only at the affiliated branch", product_name)
        raise AffiliatedBranchError(
            self.__purchase_order, self, product_name, message)

    def __ensure_not_branch_only(self, product_id: str,
                                 product_info: dict[str, Any], item_text: str):
        """Raises ProductNotAvailableError if the product was reported earlier
        as purchasable only at the affiliated branch"""
        candidates = [str(v).lower() for v in product_info.values()
                      if isinstance(v, str)] + [item_text.lower()]
        for name in self.__branch_only_products.get(
                self.__purchase_order.id, set()):
            if any(name.lower() in c for c in candidates):
                raise ProductNotAvailableError(product_id,
                    f"Please purchase {name} at your affiliated branch")

    def __get_product_by_id(self, page: Page, product_id):
        '''Gets a product or a specific product option by its ID'''
        self._logger.debug("Getting product %s by ID", product_id)
        fill(page.locator('#schInput'), product_id)
        self._logger.debug("Set '%s' to the search field", product_id)
        page.locator('#schBtn').click()
        sleep(1)
        try: 
            expect(page.locator('#goodsList')).to_be_visible()
        except:
            raise ProductNotAvailableError(product_id, "Not found")
        product = page.locator('.lyr-pay-gds__item > input[data-goodsinfo]')
        product_count = product.count()
        # print(product_count)
        if product_count == 0:
            # No product was found
            raise ProductNotAvailableError(product_id, "Not found")
        if product_count > 1 and product_count < 15:
            raise ProductNotAvailableError(product_id, "More than one product found")
        for _ in range(15):
            if product.count() >= 15:
                self._logger.info("The result isn't shown yet")
                sleep(1)
            else:
                break
        if product.count() >= 15:
            raise ProductNotAvailableError(product_id, 
                    "The result has too many products, probably not loaded properly")
        product_info_attr = product.get_attribute('data-goodsinfo')
        product_info = json.loads(product_info_attr) #type: ignore
        self.__ensure_not_branch_only(product_id, product_info,
            page.locator('.lyr-pay-gds__item').first.text_content() or '')
        button = page.locator('button[cart-role="btn-solo"]')
        if button.count() > 0: 
            # There are no options
            add_button = page.locator('//div[contains(@class, "item_top")]/button[em[text()="Add"]]')
            if add_button.is_disabled():
                raise ProductNotAvailableError(product_id)
            self._logger.debug("The product has no options. Adding to cart")
            try_click(
                add_button, 
                lambda: page.wait_for_selector(f'[goods-cart-role="{product_id}"]'))
            result = page.locator(f'[goods-cart-role="{product_id}"] #selected-qty1')
        else:
            # There are options
            self._logger.debug("The product has options")
            base_product_id = product_info["goodsNo"]
            result = self.__get_product_option(page, base_product_id, product_id, base_logger=self._logger)
        return result, product_info

    def __is_product_allowed(self, page, product_id):
        '''Checks whether product is allowed'''
        self._logger.debug("Checking whether product %s allowed", product_id)
        script = f"""
            async () => {{
                const res = await fetch('{URL_BASE}/cart/checkPurchaseRestrirction', {{
                    method: 'POST',
                    headers: {{'content-type': 'application/json'}},
                    body: '{{"cartGoodsList": [{{"goodsNo": "{product_id}"}}]}}'
                }});
                return await res.ok
            }}
        """
        result = page.evaluate(script) 
        return result

    def __get_product_option(self, page: Page, base_product_id, option_id, 
                             base_logger: logging.Logger=logging.root):
        option_button = page.locator('button[option-role="opt-layer-btn"]')
        if option_button.is_disabled():
            raise ProductNotAvailableError(base_product_id)
        self._logger.debug("Getting available options")
        try_click(option_button,
                    lambda: page.wait_for_selector('#gds_opt_0'))
        # base_product_id = page.locator('.lyr-gd__num').text_content()
        result = page.evaluate(f"""
            async () => {{
                const res = await fetch('{URL_BASE}/goods/itemStatus', {{
                    method: 'POST',
                    headers: {{'content-type': 'application/x-www-form-urlencoded'}},
                    body: 'goodsNo={base_product_id}&goodsTypeCd=101'
                }});
                return await res.json()
            }}
        """)
        option = [o for o in list(result.values()) if o['materialCode'] == option_id][0]
        option_list_loc = page.locator('div[option-role="item-option-list"]')
        product_loc = page.locator(f'//li[@goods-cart-role="{base_product_id}" and div[@class="lyr-gd__opt"]]') \
            .filter(has_text=option["optValNm1"])
        self._logger.debug("Selecting option %s", option["optValNm1"])
        try_click(page.locator('button[aria-controls="pay-gds__slt_0"]').first,
                    lambda: option_list_loc.wait_for(state='visible'))
        if option.get('optValNm2') == None:
            self._logger.debug("The product has 1 option. Adding to cart")
            try_click(page.locator(f'//a[.//span[normalize-space(text()) = "{option["optValNm1"].strip()}"]]'),
                    lambda: page.wait_for_selector('#cart'))
        else:
            product_loc = self.__get_product_2nd_option(page, product_loc, option_list_loc, base_product_id, option, base_logger)
        try_click(page.locator('#cart'), 
                    lambda: product_loc.wait_for(state='visible'))
        return product_loc.locator('input#selected-qty1')
    
    def __get_product_2nd_option(self, page: Page, product_loc: Locator, option_list_loc: Locator,
                                 product_id: str, option: dict, logger: logging.Logger) -> Locator:
            logger.debug("The product has 2 options")
            try_click(page.locator(f'//a[.//span[normalize-space(text()) = "{option["optValNm1"].strip()}"]]'),
                    lambda: page.wait_for_selector('.btn_opt_slt[item-box="1"]'))
            try_click(page.locator('button[aria-controls="pay-gds__slt_0"]').last,
                    lambda: option_list_loc.last.wait_for(state='visible'))
            logger.debug("Selecting 2nd option %s.", option['optValNm2'])
            # Find option #2 text
            option2_loc = page.locator(f'//span[@class="tx" and normalize-space(text()) = "{option["optValNm2"].strip()}"]')
            if option2_loc.count():
                try_click(page.locator('//a').filter(has=option2_loc),
                        lambda: page.wait_for_selector('#cart'))
            else:
                logger.warning("The option %s of product %s is not available", option['optValNm2'], product_id)
                raise ProductNotAvailableError(product_id, f"option {option['optValNm2']}")
            return product_loc.filter(has_text=option["optValNm2"])

    def __is_purchase_date_valid(self, purchase_date):
        tz = timezone("Asia/Seoul")
        today = datetime.now().astimezone(tz)
        days_back = 3 if today.weekday() < 2 else 2
        days_forth = 2 if today.weekday() == 5 else 1
        min_date = (today - timedelta(days=days_back)).date()
        max_date = (today + timedelta(days=days_forth)).date()
        return purchase_date is None or (
            purchase_date >= min_date and purchase_date <= max_date
        )

    def __set_purchase_date(self, page: Page, sale_date: date):
        def is_date_set():
            self._logger.debug("Expecting date to be set to %s", sale_date_str)
            for _ in range(5):
                if page.locator('[order-role="sale-date"]').text_content() == sale_date_str:
                    self._logger.debug("Date is set to %s", sale_date_str)
                    return
                self._logger.debug("Expected %s, got %s. Waiting...",
                                   sale_date_str, page.locator('[order-role="sale-date"]').text_content())
                sleep(1)
            raise Exception("Date is not set")
        
        self._logger.debug("Setting purchase date")
        if sale_date:
            # page.locator('#tgLyr_0').screenshot(path=f'set-date-{self.__purchase_order.id}-0.png')
            page.locator('ul.slt-date').inner_html()
            sale_date_str = sale_date.strftime('%Y-%m-%d')
            selector = f'ul.slt-date input[value="{sale_date_str}"] + label'
            sale_date_loc = page.locator(selector)
            self._logger.debug("Found dates by selector %s: %s", selector, sale_date_loc.count())
            if sale_date_loc.count():
                try:
                    try_click(sale_date_loc,
                        # lambda: expect(page.locator(
                        #     f'ul.slt-date input[value="{sale_date_str}"]'))
                        #     .to_be_checked(), 
                        is_date_set,
                        logger=self._logger)
                except Exception as e:
                    if "intercepts pointer events" in str(e):
                        self._logger.warning("An unexpected popup is shown. "
                                       "The PO will be retried")
                        raise PurchaseOrderError(self.__purchase_order, self,
                            message=str(e), retry=True)
                    raise PurchaseOrderError(self.__purchase_order, self,
                        message=f"Couldn't set the purchase date {sale_date_str}: {str(e)}")
                # page.locator('#tgLyr_0').screenshot(path=f'set-date-{self.__purchase_order.id}-1.png')
                self._logger.info("Purchase date is set to %s", sale_date_str)
            else:
                page.locator('#tgLyr_0').screenshot(path=f'{self.__screenshots_path}/failed-{self.__purchase_order.id}.png')

                raise PurchaseOrderError(self.__purchase_order, self,
                    message=f"Purchase date {sale_date_str} is not available")
        else:
            self._logger.info("Purchase date is left default")

    def __set_local_shipment(
        self, page: Page,
        ordered_products: list[tuple[OrderProduct, str]],
    ):
        self._logger.debug("Seting local shipment")
        free_shipping_eligible_amount = reduce(
            lambda acc, op: (
                acc + (op[0].price * op[0].quantity)
                if not op[0].product.separate_shipping
                else 0
            ),
            ordered_products,
            0,
        )
        local_shipment = (
            free_shipping_eligible_amount
            < self.__config["FREE_LOCAL_SHIPPING_AMOUNT_THRESHOLD"]
        )
        if local_shipment:
            self._logger.debug("Setting combined shipment")
            try_perform(lambda: self.__set_combined_shipping(page), logger=self._logger)
            self._logger.debug("Combined shipment is set")
        else:
            self._logger.debug("No combined shipment is needed")

    def __set_combined_shipping(self, page: Page):
        combined_shipping = page.locator('label[for="pay-dlv_ck0_1"]')
        if combined_shipping.count() > 0:
            try_click(combined_shipping,
                lambda: page.wait_for_selector('[layer-role="close-button"]'))
            try_click(page.locator('[layer-role="close-button"]'),
                lambda: page.wait_for_selector('[layer-role="close-button"]', state='detached'),
                check_popups=False)
            if not page.locator('#pay-dlv_ck0_1').is_checked():
                raise Exception("Combined shipping is not set")

    def __set_receiver_name(self, page: Page, purchase_order: PurchaseOrder) -> None:
        self._logger.debug("Setting recipient's name")
        rcpt_name = get_receiver_name(purchase_order, 
            self.__config.get("ATOMY_RECEIVER_NAME_FORMAT", "{company} {id1}"))
        try:
            fill(page.locator("#psn-txt_0_0"), rcpt_name)
            try_click(page.locator('label[for="psn-ck_waybill"]'),
                    lambda: expect(page.locator('#psn-ck_waybill')).to_be_checked(checked=True))
        except PurchaseOrderError as ex:
            raise PurchaseOrderError(self.__purchase_order, self,
                f"Couldn't set recipient's name: {ex.message}", screenshot=True, retry=True)
        self._logger.debug(f"Recipient's name set to {rcpt_name}")


    def __set_receiver_mobile(self, page: Page, phone="     "):
        self._logger.debug("Setting receiver phone number to %s", phone)
        phone_loc = page.locator("#psn-txt_1_0")
        phone_loc.fill(phone.replace('-', ''))
        phone_loc.press("Tab")
        try:
            expect(phone_loc).to_have_value(phone)
        except:
            if phone_loc.input_value() == '':
                self._logger.warning("Couldn't set receiver phone number. Retrying")
                return self.__set_receiver_mobile(page, phone)


    def __set_receiver_address(self, page: Page, address: Address, phone: str):
        self._logger.debug("Setting recipient's address to: %s", address.to_dict())
        try:
            try_click(
                page.locator('button[data-owns="lyr_pay_addr_lst"]'),
                lambda: page.locator('#lyr_pay_addr_lst').wait_for(timeout=5000))
            address_element: Locator = find_existing_address(page, address) #type: ignore
            if address_element:
                self._logger.debug("Found the existing address.")
            else:
                self._logger.debug("No address found, creating:")
                self._logger.debug(address.to_dict())
                address_element = create_address(page, address, phone)
            address_element = update_address(address_element,
                name=get_receiver_name(self.__purchase_order,
                    self.__config.get("ATOMY_RECEIVER_NAME_FORMAT", "{company} {id1}")),
                address=address,
                password=self.__purchase_order.customer.password,
                logger=self._logger)
            self._logger.debug("Selecting the address")
            select_address(page, address_element, self._logger)
            sleep(2)
            self._logger.debug("Ensuring the address is set")
            ensure_address_set(page, address_element, address, self._logger)

        except PurchaseOrderError:
            raise
        except Exception as e:
            raise PurchaseOrderError(self.__purchase_order, self, 
                f"Couldn't set the recipient address: {str(e)}", screenshot=True)
        
    def __set_payment_params(
        self, page: Page, po: PurchaseOrder
    ):
        self._logger.debug("Setting payment parameters")
        # Set the payment method
        self._logger.debug("Setting payment method...")
        page.locator('#mth-tab_4').click()
        self._logger.debug("Ensuring the selected payment method is Bank Deposits")
        try:
            page.locator('#mth-cash-slt_0').wait_for(state='visible', timeout=5000)
        except:
            raise PurchaseOrderError(self.__purchase_order, self,
                "Bank deposit payment method is not available. Will retry", retry=True)
        self._logger.debug("Setting bank to %s", po.company.bank_id)
        page.locator('#mth-cash-slt_0').select_option(po.company.bank_id) 
        # Set the payment mobile
        self._logger.debug("Setting payment mobile...")
        page.locator('#mth-cash-txt_0').fill(po.payment_phone)
        self._logger.debug("Payment parameters are set")

    def __set_tax_info(self, page: Page, purchase_order: PurchaseOrder):
        self._logger.info("Setting counteragent tax information")
        if purchase_order.company.tax_id != ("", "", ""):  # Company is taxable
            company = purchase_order.company
            if company.tax_simplified:
                self._logger.debug("Setting tax information for simplified tax invoice")
                page.locator('label[for="cash-mth-proof_rdo_1"]').click()
                confirm_button = page.locator('button[layer-role="confirm-button"]')
                try_click(page.locator('label[for="pay_important_ck_0"]'),
                    lambda: expect(confirm_button).to_be_enabled(), retries=5)
                confirm_button.click()
                self._logger.debug('Set usage purpose')
                page.locator('#cash-mth-proof-slt_0').select_option('cash-receipt_1')
                page.locator('#cash-mth-receipt_opr').fill('%s%s%s' % company.tax_id)
                page.locator('label[for="cash-mth-cash-btm_ck0"]').click()            
            else:
                self._logger.debug("Setting tax information for tax invoice")
                confirm_button = page.locator('button[layer-role="confirm-button"]')
                self._logger.debug("Switch to Tax Invoice")
                try_click(page.locator('label[for="cash-mth-proof_rdo_2"]'),
                        lambda: expect(confirm_button).to_be_attached())
                self._logger.debug("Close notice")
                try_click(page.locator('label[for="pay_important_ck_1"]'),
                        lambda: expect(confirm_button).to_be_enabled())
                try_click(confirm_button,
                        lambda: expect(confirm_button).not_to_be_attached(),
                        check_popups=False)
                self._logger.debug("Select New")
                try_click(page.locator('label[for="cash-mth-taxes_rdo_1"]'),
                        lambda: page.wait_for_selector('#cash-mth-taxes-txt_0'))
                self._logger.debug("Fill data")
                fill(page.locator('#cash-mth-taxes-txt_0'), company.name) # Company Name
                fill(page.locator('#cash-mth-taxes-txt_1'), '%s%s%s' % company.tax_id) # Business Number
                fill(page.locator('#cash-mth-taxes-txt_2'), company.contact_person) # Representative name
                self._logger.debug("Find address")
                try_click(page.locator('#cash-btnAdressSearch'),
                        lambda: page.wait_for_selector('#lyr_pay_sch_bx33'))
                find_address(page, company.address.address_1)
                fill(page.locator('#cash-mth-taxes-txt_3_dtl'), company.address.address_2) # Detailed address
                fill(page.locator('#cash-mth-taxes-txt_4'), company.business_type) # Business status
                fill(page.locator('#cash-mth-taxes-txt_5'), company.business_category) # Business type
                fill(page.locator('#cash-mth-taxes-txt_6'), company.tax_phone) # Mobile
                fill(page.locator('#cash-mth-taxes-txt_7'), company.contact_person) # Manager
                fill(page.locator('#cash-mth-taxes-txt_8'), company.email) # E-mail
            self._logger.debug("Tax information is set")

    def __wait_for_submit_result(self, page: Page) -> Optional[str]:
        """Waits until either the order is completed or a message is shown.

        :returns: text of the message, None if the order is completed"""
        message_selector = 'p[layer-role="message"]:visible'
        page.wait_for_selector(
            f'.odrComp:visible, {message_selector}', timeout=60000)
        message = page.locator(message_selector)
        if message.count() == 0:
            return None
        text = message.first.text_content() or "Unknown error"
        # repr() reveals unusual whitespace preventing recognition
        self._logger.debug("Message on submitting the order: %r", text)
        return text

    def __submit_order(self, page: Page):
        # triage_error(ERROR_SHIPPING_INFO, page)
        self._logger.debug("Agreeing to terms")
        page.locator('label[for="fxd-agr_ck_2502000478"]').click()
        self._logger.debug("Submitting order")
        page.locator('button[sheet-role="pay-button"]').click()
        message = self.__wait_for_submit_result(page)
        if message and contains_message(message, MESSAGE_REFUND_DEPOSITOR):
            self._logger.debug("Confirming refund depositor warning")
            confirm_button = page.locator('button[layer-role="confirm-button"]')
            try_click(confirm_button,
                      lambda: confirm_button.wait_for(state='detached', timeout=10000),
                      check_popups=False, logger=self._logger)
            message = self.__wait_for_submit_result(page)
        if message:
            # Some error happened. As I don't know what exactly, retry the PO
            triage_error(message, page, self.__purchase_order)
            self._logger.error("Couldn't submit the order: %s", message)
            raise PurchaseOrderError(self.__purchase_order, self,
                message, screenshot=True, retry=True)

        vendor_po = self.__get_order_details(page)
        self._logger.debug("Created order: %s", vendor_po)
        return (
            vendor_po["vendor_po"],
            vendor_po["payment_account"],
            vendor_po["total_price"],
        )

    def update_purchase_order_status(self, purchase_order: PurchaseOrder):
        self._logger.info("Updating %s status", purchase_order.id)
        self._logger.debug("Logging in as %s", purchase_order.customer.username)
        session = [{"Cookie": atomy_login2(
            purchase_order.customer.username,
            purchase_order.customer.password
        )}]
        self._logger.debug("Getting POs from Atomy...")
        vendor_purchase_orders = self.__get_purchase_orders(session)
        self._logger.debug("Got %s POs", len(vendor_purchase_orders))
        for o in vendor_purchase_orders:
            # logger.debug(str(o))
            if o["id"] == purchase_order.vendor_po_id:
                purchase_order.set_status(ORDER_STATUSES[o["status"]])
                return purchase_order

        raise NoPurchaseOrderError(
            "No corresponding purchase order for Atomy PO <%s> was found"
            % purchase_order.vendor_po_id
        )

    def update_purchase_orders_status(self, subcustomer, 
                                      purchase_orders: list[PurchaseOrder]):
        self._logger.info("Updating %s POs status", len(purchase_orders))
        self._logger.debug("Attempting to log in as %s...", subcustomer.name)
        session = [{"Cookie": atomy_login2(
            purchase_orders[0].customer.username,
            purchase_orders[0].customer.password
        )}]
        self._logger.debug("Getting subcustomer's POs")
        vendor_purchase_orders = self.__get_purchase_orders(session)
        self._logger.debug("Got %s POs", len(vendor_purchase_orders))
        for o in vendor_purchase_orders:
            # logger.debug(str(o))
            if ORDER_STATUSES[o["status"]] == PurchaseOrderStatus.posted:
                self._logger.debug("Skipping PO %s", o["id"])
                continue
            filtered_po = [
                po for po in purchase_orders if po and po.vendor_po_id == o["id"]
            ]
            try:
                po = filtered_po[0]
                status = ORDER_STATUSES[o["status"]]
                self._logger.debug(f"Setting {po.id} status to <{status}>")
                po.set_status(status)
            except IndexError:
                self._logger.warning(
                    "No corresponding purchase order for Atomy PO <%s> was found",
                    o["id"],
                )

    def __get_purchase_orders(self, session_headers: list[dict[str, str]]):
        self._logger.debug("Getting purchase orders")
        res = get_html(
            url=f"{URL_BASE}/mypage/orderList?"
            + "psearchMonth=12&startDate=&endDate=&orderStatus=all&pageIdx=2&rowsPerPage=100",
            headers=session_headers + [{"Cookie": "KR_language=en"}],
        )

        orders = []
        for element in res.cssselect("div.my_odr_gds>ul>li"):
            status_element = element.cssselect("span.m-stat")
            if len(status_element) == 0:
                status_element = element.cssselect("div.txt-state span:first-child")
            if len(status_element) == 0:
                self._logger.warning("Could not find status element for order, skipping")
                continue
            orders.append({
                "id": element.cssselect("input[name='hSaleNum']")[0].attrib["value"],
                "status": status_element[0].text.strip(),
            })
        return orders