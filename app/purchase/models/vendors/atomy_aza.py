'''Manages purchase orders at AtomyAza (atomyaza.co.kr).
Orders are placed with the company account via plain HTTP requests:
cart -> order form -> virtual account payment'''
from contextlib import contextmanager
from datetime import date, timedelta
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag
import requests
from sqlalchemy import text

from app import db
from app.orders.models.order_product import OrderProduct, OrderProductStatus
from app.orders.models.subcustomer import Subcustomer
from app.purchase.models.purchase_order import PurchaseOrder, PurchaseOrderStatus
from common.exceptions import ProductNotAvailableError, PurchaseOrderError
from common.utils.aza import TIMEOUT, URL_BASE, AzaLoginError, aza_login
from .atomy_quick import get_receiver_name
from .vendor_base import PurchaseOrderVendorBase

# Company bank IDs (see companies.js) to AtomyAza virtual account bank codes
BANK_CODES = {
    '03': '003', # IBK기업은행
    '06': '004', # KB국민은행
    '07': '007', # Sh수협은행
    '11': '011', # NH농협은행
    '20': '020', # 우리은행
    '31': '031', # DGB대구은행
    '32': '032', # 부산은행
    '34': '034', # 광주은행
    '39': '039', # 경남은행
    '71': '071', # 우체국
    '81': '081', # 하나은행
    '88': '088', # 신한은행
}
PAYMENT_METHOD = '가상계좌'
NEW_ADDRESS = '2'
CASH_RECEIPT_NONE = 'N'
CASH_RECEIPT_BUSINESS = 'S'
MAX_REDIRECTS = 5
LOCK_TIMEOUT = 300
# Order item status codes (em.dan_nm<code>) of the order history
ORDER_STATUSES = {
    1: PurchaseOrderStatus.posted,    # 입금대기
    2: PurchaseOrderStatus.paid,      # 결제완료
    3: PurchaseOrderStatus.paid,      # 배송준비
    4: PurchaseOrderStatus.shipped,   # 배송중
    5: PurchaseOrderStatus.delivered, # 배송완료
    6: PurchaseOrderStatus.cancelled, # 취소완료
}
STATUS_PROGRESS = [PurchaseOrderStatus.posted, PurchaseOrderStatus.paid,
                   PurchaseOrderStatus.shipped, PurchaseOrderStatus.delivered]

_ALERT = re.compile(
    r'''alert\(\s*(["'])(?P<message>.*?)\1\s*\)\s*;?\s*'''
    r'''(history\.(back|go)|(window\.|document\.)?location)''', re.S)
_SCRIPT_REDIRECT = re.compile(
    r'''location(\.href)?\s*(=|\.replace\(|\.assign\()\s*(["'])(?P<url>[^"']+)\3''')
_META_REDIRECT = re.compile(r'''url\s*=\s*['"]?(?P<url>[^'">\s]+)''', re.I)

def _get(session: requests.Session, url: str, params: Optional[dict[str, str]]=None
         ) -> requests.Response:
    response = session.get(url, params=params, timeout=TIMEOUT)
    response.raise_for_status()
    return _follow(session, response)

def _post(session: requests.Session, url: str, data: Any,
          headers: Optional[dict[str, str]]=None) -> requests.Response:
    response = session.post(url, data=data, headers=headers, timeout=TIMEOUT)
    response.raise_for_status()
    return _follow(session, response)

def _follow(session: requests.Session, response: requests.Response) -> requests.Response:
    '''Checks the page for login and site errors and follows redirects
    made by script or meta refresh (HTTP redirects are followed by requests)'''
    for _ in range(MAX_REDIRECTS):
        text = response.text
        if re.search(r'tb_is_member\s*=\s*"0"', text):
            raise AzaLoginError("AtomyAza session isn't authenticated")
        doc = BeautifulSoup(text, 'html.parser')
        # Pages with content have alerts and redirects in their scripts too
        if doc.select_one('form, section, ul, dl'):
            return response
        alert = _ALERT.search(text)
        if alert:
            raise PurchaseOrderError(message=alert.group('message'))
        redirect = _get_redirect(doc, text)
        if redirect is None:
            return response
        response = session.get(urljoin(response.url, redirect), timeout=TIMEOUT)
        response.raise_for_status()
    raise PurchaseOrderError(message=f"Too many redirects at {response.url}")

def _ajax_post(session: requests.Session, url: str, data: Any) -> requests.Response:
    '''Posts a form the way site's scripts do. The response is JSON with
    the next page URL or an error. Then goes to the next page'''
    response = session.post(url, data=data, headers={'X-Requested-With': 'XMLHttpRequest'},
                            timeout=TIMEOUT)
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError:
        # Not JSON - an error page
        return _follow(session, response)
    if result.get('error') or not result.get('url'):
        raise PurchaseOrderError(message=result.get('error') or
                                 f"Unexpected response at {url}: {result}")
    return _get(session, urljoin(url, result['url']))

def _get_redirect(doc: BeautifulSoup, text: str) -> Optional[str]:
    '''Returns target URL of a page that only redirects'''
    meta = doc.select_one('meta[http-equiv="refresh" i]')
    if meta and _META_REDIRECT.search(str(meta.get('content', ''))):
        return _META_REDIRECT.search(str(meta['content'])).group('url') #type: ignore
    match = _SCRIPT_REDIRECT.search(text)
    return match.group('url') if match else None

def _form_fields(form: Tag) -> list[tuple[str, str]]:
    '''Serializes the form like a browser does'''
    fields = []
    for element in form.select('input, select, textarea'):
        name = element.get('name')
        if not name or element.has_attr('disabled'):
            continue
        if element.name == 'select':
            option = element.select_one('option[selected]') or element.select_one('option')
            fields.append((str(name), str(option.get('value', option.get_text())) if option else ''))
        elif element.name == 'textarea':
            fields.append((str(name), element.get_text()))
        else:
            input_type = str(element.get('type', 'text')).lower()
            if input_type in ('submit', 'button', 'image', 'file', 'reset'):
                continue
            if input_type in ('checkbox', 'radio'):
                if not element.has_attr('checked'):
                    continue
                fields.append((str(name), str(element.get('value', 'on'))))
            else:
                fields.append((str(name), str(element.get('value', ''))))
    return fields

def _set_field(fields: list[tuple[str, str]], name: str, value: str) -> None:
    '''Sets the single value of the field'''
    fields[:] = [field for field in fields if field[0] != name] + [(name, value)]

def _bind_shipping_fees(doc: BeautifulSoup, form: Tag,
                        fields: list[tuple[str, str]]) -> None:
    '''Sets shipping fees of destinations the way send_cost_bind() of the page does.
    Without them the order isn't completed'''
    script = ' '.join(s.get_text() for s in doc.find_all('script'))
    lists = {}
    for name in ('sc_list', 'sg_list'):
        match = re.search(rf'var\s+{name}\s*=\s*(\{{.*?\}})\s*;', script, re.S)
        try:
            lists[name] = json.loads(match.group(1)) if match else {}
        except ValueError:
            lists[name] = {}
    values = []
    for element in form.select('input[name="baesong_chk[]"]:not([disabled])'):
        value = str(element.get('value', ''))
        for css_class in element.get('class') or []:
            code = css_class.removeprefix('baesong_chk_dst_')
            if code != css_class and code in lists['sc_list'] and code in lists['sg_list']:
                value = f"{lists['sc_list'][code]}||{lists['sg_list'][code]}"
        values.append(value)
    values.reverse()
    fields[:] = [(name, values.pop() if name == 'baesong_chk[]' and values else value)
                 for name, value in fields]

def _digits(text: Optional[str]) -> str:
    return re.sub(r'\D', '', text or '')

def _get_form(response: requests.Response, selector: str) -> Tag:
    form = BeautifulSoup(response.text, 'html.parser').select_one(selector)
    if form is None:
        raise PurchaseOrderError(message=f"No form <{selector}> at {response.url}")
    return form

def _get_option(doc: BeautifulSoup, product_id: str, option_id: Optional[str]
                ) -> dict[str, Any]:
    '''Returns cart fields of the option to be ordered. Option's data-value is
    "name,additional price,stock,base price,PV,option ID"'''
    options = []
    for li in doc.select('li.opt_list_li[data-value]'):
        name, _add_price, stock, _price, _points, number = \
            str(li['data-value']).rsplit(',', 5)
        options.append({'io_id': name, 'io_no': number.strip(), 'io_value': f'옵션선택:{name}',
                        'stock': int(stock), 'possible': li.get('data-possible') == '1'})
    if len(options) == 0:
        return _get_single_item(doc, product_id, option_id)
    if option_id is None:
        if len(options) > 1:
            raise ProductNotAvailableError(
                product_id, "The product has multiple options and none was specified")
        return options[0]
    option = next((o for o in options if o['io_no'] == option_id), None)
    if option is None:
        raise ProductNotAvailableError(product_id, "Product option doesn't exist")
    return option

def _get_single_item(doc: BeautifulSoup, product_id: str, option_id: Optional[str]
                     ) -> dict[str, Any]:
    '''Returns cart fields of product without options.
    Its option row is in the purchase form already'''
    row = doc.select_one('form[name="fbuyform"] .sit_opt_list')
    if row is None:
        raise ProductNotAvailableError(product_id, "Product has no options to order")
    if option_id is not None:
        raise ProductNotAvailableError(product_id, "Product option doesn't exist")
    def value(selector: str) -> str:
        element = row.select_one(selector)
        return str(element.get('value', '')) if element is not None else ''
    stock = int(_digits(value('input.io_stock')) or 0)
    return {'io_id': value('input[name^="io_id["]'), 'io_no': value('input[name^="io_no["]'),
            'io_value': value('input[name^="io_value["]'), 'stock': stock,
            'possible': stock > 0}

def _add_to_cart(session: requests.Session, order_product: OrderProduct) -> None:
    '''Adds the order product to the cart.
    Raises ProductNotAvailableError if the product can't be added'''
    product_id = str(order_product.product_id)
    gs_id, _, option_id = product_id.partition(':')
    try:
        response = _get(session, f'{URL_BASE}/m/shop/view.php', params={'gs_id': gs_id})
    except PurchaseOrderError as ex:
        # Discontinued product's page is an alert only
        raise ProductNotAvailableError(product_id, ex.message) from ex
    doc = BeautifulSoup(response.text, 'html.parser')
    ca_id = doc.select_one('form[name="fbuyform"] input[name="ca_id"]')
    if ca_id is None:
        raise ProductNotAvailableError(product_id, "Product page has no purchase form")
    option = _get_option(doc, product_id, option_id or None)
    if not option['possible'] or option['stock'] < order_product.quantity:
        raise ProductNotAvailableError(product_id, f"Only {option['stock']} available"
                                       if option['possible'] else "Sold out")
    response = session.post(f'{URL_BASE}/shop/ajax.cartsave.php', data=[
        ('gs_id[]', gs_id),
        ('ca_id', str(ca_id.get('value', ''))),
        ('sw_direct', ''),
        (f'io_type[{gs_id}][]', '0'),
        (f'io_id[{gs_id}][]', option['io_id']),
        (f'io_no[{gs_id}][]', option['io_no']),
        (f'io_value[{gs_id}][]', option['io_value']),
        (f'ct_qty[{gs_id}][]', str(order_product.quantity)),
    ], headers={'X-Requested-With': 'XMLHttpRequest'}, timeout=TIMEOUT)
    response.raise_for_status()
    # Empty response means success. Otherwise it's an error message
    if response.text.strip():
        raise ProductNotAvailableError(product_id, response.text.strip())

def _buy_cart_products(session: requests.Session, gs_ids: set[str]) -> requests.Response:
    '''Proceeds to the order form with the provided products of the cart.
    Other products in the cart are left intact as the account can be shared'''
    response = _update_cart(session, gs_ids, 'buy')
    if response is None:
        raise PurchaseOrderError(message=f"Products {sorted(gs_ids)} aren't in the cart")
    return response

def _remove_cart_products(session: requests.Session, gs_ids: set[str]) -> None:
    '''Removes the provided products from the cart. Others are left intact'''
    _update_cart(session, gs_ids, 'seldelete', all_required=False)

def _update_cart(session: requests.Session, gs_ids: set[str], act: str,
                 all_required: bool=True) -> Optional[requests.Response]:
    '''Applies the cart action to the provided products only.
    Returns None if there are no products to apply the action to'''
    response = _get(session, f'{URL_BASE}/m/shop/cart.php')
    form = _get_form(response, 'form[name="frmcartlist"]')
    rows = {str(row.get('value')): str(row['name']).replace('gs_id', 'ct_chk', 1)
            for row in form.select('input[name^="gs_id["]')}
    found = gs_ids & rows.keys()
    if not found or (all_required and found != gs_ids):
        return None
    fields = [field for field in _form_fields(form)
              if not field[0].startswith('ct_chk[') and field[0] != 'ct_all']
    fields += [(rows[gs_id], '1') for gs_id in sorted(found)]
    _set_field(fields, 'act', act)
    return _ajax_post(session, urljoin(response.url, str(form.get('action', ''))), fields)

def _check_order_form(form: Tag, quantities: dict[str, int],
                      purchase_order: PurchaseOrder) -> None:
    '''Ensures the order form has exactly the products to be ordered.
    Anything else got to the cart from another posting with the same account'''
    lines: dict[str, int] = {}
    for gs_id in form.select('input[name^="gs_id["]'):
        quantity = form.select_one(
            f'input[name="{str(gs_id["name"]).replace("gs_id", "sum_qty", 1)}"]')
        value = _digits(str(quantity.get('value', ''))) if quantity is not None else ''
        lines[str(gs_id.get('value'))] = \
            lines.get(str(gs_id.get('value')), 0) + int(value or 0)
    if lines != quantities:
        raise PurchaseOrderError(purchase_order, message=
            f"Order form products {lines} don't match ordered ones {quantities}", retry=True)

def _has_no_pv(form: Tag) -> bool:
    '''Whether every line of the order form surely has zero PV.
    The site offers no sales dates for such orders'''
    lines = form.select('input[name^="gs_id["]')
    points = [_digits(str(element.get('value', '')))
              for element in form.select('input[name^="sum_pv["]')]
    return 0 < len(lines) == len(points) and all(p and int(p) == 0 for p in points)

def _place_order(session: requests.Session, purchase_order: PurchaseOrder,
                 receiver_name: str, quantities: dict[str, int]) -> dict[str, Any]:
    '''Orders the products of the cart with virtual account payment.
    :param quantities: quantities of the products to be ordered by gs_id
    Returns vendor's order ID, payment account and total price'''
    response = _buy_cart_products(session, set(quantities))
    form = _get_form(response, 'form[action*="orderformupdate"]')
    _check_order_form(form, quantities, purchase_order)
    fields = _form_fields(form)
    _bind_shipping_fees(BeautifulSoup(response.text, 'html.parser'), form, fields)

    sales_dates = [str(r['value']) for r in form.select('input[name="sales_date"]')]
    sales_date = purchase_order.purchase_date.isoformat() if purchase_order.purchase_date \
        else dict(fields).get('sales_date', '')
    has_sales_date = bool(sales_dates) or not _has_no_pv(form)
    if has_sales_date and sales_date not in sales_dates:
        raise PurchaseOrderError(purchase_order, message=
            f"Sales date {sales_date} isn't available. Available dates are {sales_dates}")
    bank_code = BANK_CODES.get(str(purchase_order.company.bank_id))
    if bank_code is None:
        raise PurchaseOrderError(purchase_order, message=
            f"Bank {purchase_order.company.bank_id} isn't supported by AtomyAza")
    business_number = ''.join(part or '' for part in purchase_order.company.tax_id)
    address = purchase_order.address
    if has_sales_date:
        _set_field(fields, 'sales_date', sales_date)
    for name, value in {
        'ad_sel_addr': NEW_ADDRESS,
        'b_name': receiver_name,
        'b_cellphone': _digits(purchase_order.contact_phone),
        'b_zip': address.zip,
        'b_addr1': address.address_1,
        'b_addr2': address.address_2 or '',
        'b_addr3': '',
        'b_addr_jibeon': '',
        # Page clears island surcharges for a new address
        'add_island_array': '',
        'paymethod': PAYMENT_METHOD,
        'virtualAcc_code': bank_code,
        'virtualAcc_hp': _digits(purchase_order.payment_phone),
        'taxsave_yes': CASH_RECEIPT_BUSINESS if business_number else CASH_RECEIPT_NONE,
        'tax_saupja_no': business_number,
    }.items():
        _set_field(fields, name, value)
    if business_number:
        # Browser clears personal receipt phone for business receipt.
        # Otherwise the payment fails
        _set_field(fields, 'tax_hp', '')
    # Browser strips thousands separators before submit
    values = dict(fields)
    for name in ('use_point', 'tot_price', 'tot_price_valid'):
        if name in values:
            _set_field(fields, name, values[name].replace(',', ''))

    response = _ajax_post(session, urljoin(response.url, str(form.get('action', ''))), fields)
    # Virtual account is requested by the form the page submits by itself
    form = BeautifulSoup(response.text, 'html.parser').select_one('form#forderform')
    vendor_order_id = ''
    if form is not None:
        vendor_order_id = dict(_form_fields(form)).get('od_id', '')
        response = _post(session, urljoin(response.url, str(form.get('action', ''))),
                         _form_fields(form))
    query = parse_qs(urlparse(response.url).query)
    order_id = query.get('od_id', [''])[0]
    if not urlparse(response.url).path.endswith('orderinquiryview.php') or not order_id:
        raise PurchaseOrderError(purchase_order, message=
            f"AtomyAza order {vendor_order_id or order_id} wasn't completed: " +
            (query.get('result_reason', [''])[0] or _get_page_message(response)))
    return _parse_order_details(response.text, purchase_order)

def _get_page_message(response: requests.Response) -> str:
    '''Returns the alert of an unexpected page or its text'''
    alert = re.search(r'''alert\(\s*(["'])(?P<message>.*?)\1\s*\)''', response.text, re.S)
    if alert:
        return alert.group('message')
    doc = BeautifulSoup(response.text, 'html.parser')
    for element in doc(['script', 'style']):
        element.decompose()
    text = ' '.join(doc.get_text(' ').split())
    return f"Unexpected page {response.url}: {text[:300]}"

def _parse_order_details(text: str, purchase_order: PurchaseOrder) -> dict[str, Any]:
    details = {}
    for dt in BeautifulSoup(text, 'html.parser').select('section.section_order dl dt'):
        dd = dt.find_next_sibling('dd')
        if dd is not None:
            details[dt.get_text(strip=True)] = dd
    try:
        account = details['입금계좌']
        bank = account.find(string=True, recursive=False)
        return {
            'vendor_po': details['주문번호'].get_text(strip=True),
            'payment_account': f"{str(bank).strip()} " +
                account.select_one('.bank_account').get_text(strip=True), #type: ignore
            'total_price': int(_digits(details['결제금액'].get_text()))
        }
    except (KeyError, AttributeError, ValueError) as ex:
        raise PurchaseOrderError(purchase_order, message=
            f"Couldn't get the order details: {ex}") from ex

def _get_order_lines(session: requests.Session, from_date: date, to_date: date
                     ) -> list[dict[str, Any]]:
    '''Returns ordered items of the account's orders made in the period.
    Status is per item'''
    # All search form fields are needed. Otherwise the dates are ignored
    # and the last week is shown
    response = _get(session, f'{URL_BASE}/m/shop/orderinquiry.php', params={
        'dtbtnval': '',
        'shop_table_name': 'shop_order',
        'mng_method': '',
        'date_period': '',
        'fr_date': from_date.isoformat(),
        'to_date': to_date.isoformat(),
        'gname': ''
    })
    lines = []
    for order in BeautifulSoup(response.text, 'html.parser').select('li'):
        order_id = order.select_one('div.inquiry_idtime .idtime_link')
        if order_id is None:
            continue
        for item in order.select('div.inquiry_info'):
            status = item.find_previous_sibling('div', class_='inquiry_inv')
            status = status.select_one('em[class^="dan_nm"]') if status else None
            link = item.select_one('.inquiry_name a[href*="gs_id"]')
            quantity = item.select_one('.inquiry_qty')
            if status is None or link is None:
                logging.warning("Couldn't parse an item of AtomyAza order %s",
                                order_id.get_text(strip=True))
                continue
            lines.append({
                'id': order_id.get_text(strip=True),
                'gs_id': parse_qs(urlparse(str(link['href'])).query)['gs_id'][0],
                'status_code': int(_digits(' '.join(status.get('class', []))) or 0),
                'quantity': int(_digits(quantity.get_text()) or 0) if quantity else 0
            })
    return lines


def _get_quantities(ordered_products: list[tuple[OrderProduct]]) -> dict[str, int]:
    '''Returns quantities by AtomyAza product (gs_id). Options of the same
    product are one line of the order form'''
    quantities: dict[str, int] = {}
    for (op,) in ordered_products:
        gs_id = str(op.product_id).partition(':')[0]
        quantities[gs_id] = quantities.get(gs_id, 0) + op.quantity
    return quantities


@contextmanager
def _account_lock(username: str, timeout: int):
    '''Holds MySQL named lock of the AtomyAza account while its cart is used.
    Named locks are server wide, so tenants sharing the account wait for each other.
    The lock is released by MySQL if the worker dies'''
    name = f'po_posting:aza:{username}'
    with db.engine.connect() as connection:
        acquired = connection.execute(
            text("SELECT GET_LOCK(:name, :timeout)"), {'name': name, 'timeout': timeout}
        ).scalar()
        connection.commit()
        if not acquired:
            raise PurchaseOrderError(message=
                f"Another posting with AtomyAza account {username} is in progress")
        try:
            yield
        finally:
            connection.execute(text("SELECT RELEASE_LOCK(:name)"), {'name': name})
            connection.commit()


class AtomyAza(PurchaseOrderVendorBase):
    '''Manages purchase orders at AtomyAza. Orders are placed with the suborder's
    subcustomer credentials when available, with AZA_LOGIN/AZA_PASSWORD as fallback'''
    def __init__(self, browser=None, logger: Optional[logging.Logger]=None,
                 config: Optional[dict[str, Any]]=None, **_kwargs):
        super().__init__()
        if not config:
            from flask import current_app
            config = current_app.config
        self.__config: dict[str, Any] = config
        self._logger = logger or logging.getLogger(type(self).__name__)

    def __str__(self):
        return "AtomyAza"

    def __login(self, purchase_order: Optional[PurchaseOrder]=None
                ) -> tuple[requests.Session, str]:
        '''Logs in and returns (session, username). Tries subcustomer credentials first,
        falls back to AZA_LOGIN/AZA_PASSWORD. Called fresh on every use.
        TODO: cache sessions by username to avoid re-login on each call'''
        proxy = self.__config.get('AZA_SOCKS5_PROXY', '')
        subcustomer = (purchase_order.suborder.subcustomer
                       if purchase_order and purchase_order.suborder else None)
        if subcustomer and subcustomer.username and subcustomer.password:
            try:
                return aza_login(subcustomer.username, subcustomer.password, proxy), subcustomer.username
            except AzaLoginError:
                self._logger.warning(
                    "Subcustomer %s login failed, falling back to company account",
                    subcustomer.username)
        username = self.__config.get('AZA_LOGIN')
        password = self.__config.get('AZA_PASSWORD')
        if not username or not password:
            raise PurchaseOrderError(purchase_order, self,
                "AZA_LOGIN and AZA_PASSWORD must be configured")
        try:
            return aza_login(username, password, proxy), username
        except (AzaLoginError, requests.RequestException) as ex:
            raise PurchaseOrderError(purchase_order, self,
                f"Couldn't log in to AtomyAza: {ex}") from ex

    def post_purchase_order(self, purchase_order: PurchaseOrder
                            ) -> tuple[PurchaseOrder, dict[str, str]]:
        '''Posts the purchase order to AtomyAza.
        Returns the purchase order and products that couldn't be ordered'''
        session, username = self.__login(purchase_order)
        logger = self._logger.getChild(purchase_order.id)
        try:
            with _account_lock(username,
                               int(self.__config.get('AZA_PO_LOCK_TIMEOUT', LOCK_TIMEOUT))):
                ordered_products: list[tuple[OrderProduct]] = []
                try:
                    unavailable_products = self.__add_products(
                        session, purchase_order, ordered_products, logger)
                    if len(ordered_products) == 0:
                        raise PurchaseOrderError(purchase_order, self,
                                                 "No products could be added")
                    receiver_name = get_receiver_name(purchase_order,
                        self.__config.get('ATOMY_RECEIVER_NAME_FORMAT', '{company} {id1}'))
                    details = _place_order(session, purchase_order, receiver_name,
                                           _get_quantities(ordered_products))
                except Exception:
                    # Products left in the cart would break next posting
                    if ordered_products:
                        self.__clean_cart(session, set(_get_quantities(ordered_products)),
                                          logger)
                    raise
        except AzaLoginError as ex:
            raise PurchaseOrderError(purchase_order, self, str(ex)) from ex
        except requests.RequestException as ex:
            raise PurchaseOrderError(purchase_order, self, str(ex)) from ex
        except PurchaseOrderError as ex:
            if ex.po_id is None:
                raise PurchaseOrderError(purchase_order, self, ex.message) from ex
            raise
        logger.info("Created order %s", details['vendor_po'])
        purchase_order.vendor_po_id = details['vendor_po']
        purchase_order.payment_account = details['payment_account']
        purchase_order.total_krw = details['total_price']
        self._set_order_products_status(ordered_products, OrderProductStatus.purchased)
        return purchase_order, unavailable_products

    @staticmethod
    def __clean_cart(session: requests.Session, gs_ids: set[str], logger: logging.Logger):
        try:
            _remove_cart_products(session, gs_ids)
        except Exception as ex:
            logger.warning("Couldn't remove products %s from the cart: %s", sorted(gs_ids), ex)

    def __add_products(self, session: requests.Session, purchase_order: PurchaseOrder,
                       ordered_products: list[tuple[OrderProduct]], logger: logging.Logger
                       ) -> dict[str, str]:
        '''Adds products to the cart. Added ones are appended to ordered_products
        right away, so they are known even if adding of others fails.
        Returns products that couldn't be added'''
        unavailable_products = {}
        for op in purchase_order.order_products:
            if not op.product.purchase:
                logger.warning("The product %s is exempted from purchase", op.product_id)
                continue
            if op.quantity <= 0:
                logger.warning("The product %s has wrong quantity %s",
                               op.product_id, op.quantity)
                continue
            try:
                _add_to_cart(session, op)
                ordered_products.append((op,))
                logger.info("Added product %s", op.product_id)
            except ProductNotAvailableError as ex:
                logger.warning("Product %s is not available: %s", ex.product_id, ex.message)
                unavailable_products[ex.product_id] = ex.message
        return unavailable_products

    def update_purchase_orders_status(self, customer: Subcustomer,
                                      customer_pos: list[PurchaseOrder]):
        '''Updates statuses of the purchase orders by AtomyAza order history.
        The customer is irrelevant as all orders are made with the company account'''
        created = [po.when_created.date() for po in customer_pos if po.when_created]
        from_date = min(created) - timedelta(days=1) if created \
            else date.today() - timedelta(weeks=1)
        # Orders are dated in Korean time, which can be the next day already
        session, _ = self.__login()
        lines = _get_order_lines(session, from_date,
                                 date.today() + timedelta(days=1))
        orders: dict[str, list[int]] = {}
        for line in lines:
            orders.setdefault(line['id'], []).append(line['status_code'])
        for po in customer_pos:
            codes = orders.get(str(po.vendor_po_id))
            if codes is None:
                self._logger.warning("No AtomyAza order <%s> of %s was found",
                                     po.vendor_po_id, po.id)
                continue
            status = self.__get_order_status(codes)
            if status is None:
                self._logger.warning("Unknown status codes %s of AtomyAza order <%s>",
                                     codes, po.vendor_po_id)
            elif status != po.status:
                self._logger.debug("Setting %s status to <%s>", po.id, status)
                po.set_status(status)

    @staticmethod
    def __get_order_status(codes: list[int]) -> Optional[PurchaseOrderStatus]:
        '''Order is cancelled if all its items are. Otherwise
        the least advanced of not cancelled items defines the status'''
        if any(code not in ORDER_STATUSES for code in codes):
            return None
        statuses = [ORDER_STATUSES[code] for code in codes
                    if ORDER_STATUSES[code] != PurchaseOrderStatus.cancelled]
        if len(statuses) == 0:
            return PurchaseOrderStatus.cancelled
        return min(statuses, key=STATUS_PROGRESS.index)
