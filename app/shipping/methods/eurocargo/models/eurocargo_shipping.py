'''EurocargoShipping method - shipping cost is charged separately via eurocargo_management'''
from __future__ import annotations
import logging
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

import requests
from flask import current_app, url_for

from app import db
from app.models.country import Country
from app.shipping.models.consign_result import ConsignResult
from app.shipping.models.shipping import Shipping
from app.shipping.models.shipping_rate import ShippingRate

logger = logging.getLogger(__name__)

# Eurocargo accepts at most this many inventory lines per shipment
MAX_ITEMS = 100
# Order params holding Eurocargo shipment references.  The URL of the first
# box is shown to the customer; every box's token is kept for later updates.
URL_PARAM = 'eurocargo.shipment_url'
TOKEN_PARAM_PREFIX = 'eurocargo.shipment_token.'
# Shipments that couldn't be deleted: <prefix><token> = order ID
DELETE_FAILED_PARAM_PREFIX = 'eurocargo.delete_failed.'

_LINE_BREAKS = re.compile(r'\s*[\r\n\t]+\s*')
_CENTS = Decimal('0.01')
_GRAMS = Decimal('0.001')


class EurocargoShipping(Shipping):
    '''Shipping method where cost is charged separately via eurocargo_management.

    At order creation the shipping cost is 0 (the customer pays later on the
    ECmgmt payment page after selecting a carrier).  Country availability is
    controlled by ShippingRate entries for this shipping method: any row whose
    ``destination`` matches the order country means "this country is available",
    regardless of the weight / rate values stored.

    Shipment operations (``create_shipments``, ``delete_shipments``,
    ``has_shipment``, ``missing_fields``) don't depend on the instance: they
    are also used for orders whose shipping method is no longer (or not)
    Eurocargo, e.g. after a shipping change or from the CLI.
    '''

    __mapper_args__ = {'polymorphic_identity': 'eurocargo'}  # type: ignore

    type = 'EurocargoShipping'
    _consign_implemented = True

    def _get_print_label_url(self) -> str:
        from .. import bp_client_admin
        return url_for(endpoint=f'{bp_client_admin.name}.admin_print_label')

    def get_edit_url(self) -> str:
        return f'/admin/shipping/eurocargo/{self.id}'

    def get_shipping_cost(self, destination: str, weight: int) -> int:
        '''Returns 0 at order creation time.  Real cost is determined later in ECmgmt.'''
        return 0

    def can_ship(self, country: Country, weight: int, products: list = []) -> tuple[bool, str]:
        '''Returns (True, "") when *country* is in the configured available-country list,
        otherwise (False, reason).

        The list is stored as ShippingRate rows for this shipping method.
        Weight and rate values in those rows are ignored; only the destination
        country code is checked.
        '''
        all_shippable, bad_products = self._are_all_products_shippable(products)
        if not all_shippable:
            return False, f"Products not shippable by this method: {', '.join(bad_products)}"
        if not country:
            return True, ""
        country_id = country.id if isinstance(country, Country) else str(country)
        rate_exists = db.session.query(ShippingRate).filter_by(
            shipping_method_id=self.id,
            destination=country_id,
        ).count() > 0
        if rate_exists:
            return True, ""
        return False, f"No shipping rate to {country.name if isinstance(country, Country) else country_id}"

    def is_ready_to_ship(self, order) -> tuple[bool, str]:
        '''The order must have everything a Eurocargo shipment requires'''
        missing = self.missing_fields(order)
        if missing:
            return False, f"Missing for Eurocargo shipment: {', '.join(missing)}"
        return True, ""

    def consign(self, order, config=None) -> ConsignResult:
        '''Create Eurocargo shipment(s) for *order*, one per physical box.

        Returns a ConsignResult whose tracking_id and next_step_url are the
        first shipment's URL (empty on failure).
        '''
        shipment_url = EurocargoShipping.create_shipments(order, config)
        return ConsignResult(
            tracking_id=shipment_url,
            next_step_url=shipment_url,
            next_step_message='Complete payment on Eurocargo' if shipment_url else '',
        )

    def print(self, order) -> bytes:
        '''Generate a PDF shipping label: Code 128 barcode of
        ``{EUROCARGO_API_CLIENT}-{order.id}`` with the same text below.'''
        from io import BytesIO
        from reportlab.graphics.barcode import code128
        from reportlab.lib.pagesizes import A6
        from reportlab.lib.units import cm
        from reportlab.platypus import SimpleDocTemplate

        client = current_app.config.get('EUROCARGO_API_CLIENT', '')
        barcode_value = f'{client}-{order.id}'

        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A6,
                                topMargin=1 * cm, bottomMargin=1 * cm,
                                leftMargin=1 * cm, rightMargin=1 * cm)
        barcode = code128.Code128(barcode_value, barHeight=2 * cm, humanReadable=True)
        doc.build([barcode])
        return buffer.getvalue()

    # ------------------------------------------------------------------
    # Shipment operations
    # ------------------------------------------------------------------

    @staticmethod
    def has_shipment(order) -> bool:
        '''True if a Eurocargo shipment was created for *order*.  Orders shipped
        before tokens were stored are recognised by the shipment URL.'''
        params = order.params or {}
        return URL_PARAM in params or \
            any(name.startswith(TOKEN_PARAM_PREFIX) for name in params)

    @staticmethod
    def missing_fields(order) -> list[str]:
        '''Fields Eurocargo requires from API partners that the order lacks.'''
        missing = []
        if not order.email:
            missing.append('email')
        if not _single_line(order.address):
            missing.append('address')
        if not order.boxes:
            missing.append('boxes')
        elif not all(b.length and b.width and b.height for b in order.boxes):
            missing.append('box dimensions')
        return missing

    @staticmethod
    def create_shipments(order, config=None) -> str:
        '''Create one eurocargo_management shipment per physical box of *order*,
        regardless of the order's shipping method or status.

        On success the shipment URL of the first box is stored in
        ``order.params['eurocargo.shipment_url']`` and the token of each box in
        ``order.params['eurocargo.shipment_token.<seq>']``.  Errors are logged,
        not raised.  Returns the first shipment's URL ('' if none).
        '''
        if config is None:
            config = current_app.config
        missing = EurocargoShipping.missing_fields(order)
        if missing:
            logger.error('Eurocargo shipment for order %s not created: missing %s',
                         order.id, ', '.join(missing))
            return ''

        api_url = config.get('EUROCARGO_API_URL', 'http://localhost:8000')
        base_url = config.get('EUROCARGO_BASE_URL', 'http://localhost:3000')
        api_key = config.get('EUROCARGO_API_KEY', 'supersecretkey')

        units = list(_box_units(order.boxes))
        content_weight_per_unit_kg = order.total_weight / 1000 / len(units)
        common = _common_fields(order)
        items = _items(order)

        for box, seq in units:
            shipment_order_id = order.id if len(units) == 1 else f'{order.id}-{seq}'
            payload = {
                'external_ref': shipment_order_id,
                **common,
                'weight_kg': str(round(max(content_weight_per_unit_kg,
                                           _volumetric_kg(box)), 3)),
                'length_cm': box.length,
                'width_cm': box.width,
                'height_cm': box.height,
            }
            # Box contents are unknown per box: the whole inventory travels with
            # the first box; Eurocargo derives its declared cost from the items.
            if seq == 1:
                if items:
                    payload['items'] = items
            else:
                payload['declared_cost_eur'] = '0'
                payload['description'] = (
                    f'Part {seq} of {len(units)} of order {order.id}, '
                    f'contents declared on {order.id}-1')
            _post_shipment(order, seq, shipment_order_id, payload,
                           api_url, base_url, api_key)

        return (order.params or {}).get(URL_PARAM, '')

    @staticmethod
    def delete_shipments(order, config=None):
        '''Delete every Eurocargo shipment of *order*.

        References of the shipments are removed from the order params.  A
        shipment Eurocargo doesn't know (404) counts as deleted.  Any other
        failure is logged and the token is kept as
        ``eurocargo.delete_failed.<token>`` for a later retry; it never raises.
        '''
        if config is None:
            config = current_app.config
        api_url = config.get('EUROCARGO_API_URL', 'http://localhost:8000')
        api_key = config.get('EUROCARGO_API_KEY', 'supersecretkey')

        for token in _shipment_tokens(order):
            try:
                response = requests.delete(
                    f'{api_url}/api/v1/shipments/{token}',
                    headers={'X-API-Key': api_key},
                    timeout=10,
                )
                logger.info('Eurocargo delete response for %s (order %s): %s %s',
                            token, order.id, response.status_code, response.text)
                if response.status_code == 404:
                    logger.warning('Eurocargo shipment %s of order %s not found, '
                                   'treating as deleted', token, order.id)
                else:
                    response.raise_for_status()
                    logger.info('Deleted eurocargo shipment %s of order %s',
                                token, order.id)
            except Exception as exc:
                logger.error('Failed to delete eurocargo shipment %s of order %s: %s',
                             token, order.id, exc)
                order.params[f'{DELETE_FAILED_PARAM_PREFIX}{token}'] = order.id

        for name in [n for n in order.params
                     if n == URL_PARAM or n.startswith(TOKEN_PARAM_PREFIX)]:
            order.params.pop(name)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _post_shipment(order, seq, shipment_order_id, payload, api_url, base_url, api_key):
    '''POST one shipment and store its token (and URL for the first box).'''
    try:
        response = requests.post(
            f'{api_url}/api/v1/shipments',
            json=payload,
            headers={'X-API-Key': api_key},
            timeout=10,
        )
        logger.info('Eurocargo response for %s: %s %s',
                    shipment_order_id, response.status_code, response.text)
        response.raise_for_status()
        data = response.json()
        shipment_url = data.get('shipment_url') or \
            f'{base_url}/shipments/{data["token"]}'
        token = data.get('token') or shipment_url.rstrip('/').rsplit('/', 1)[-1]
        order.params[f'{TOKEN_PARAM_PREFIX}{seq}'] = token
        if seq == 1:
            order.params[URL_PARAM] = shipment_url
        logger.info('Created eurocargo shipment %s: %s', shipment_order_id, shipment_url)
    except Exception as exc:
        logger.error('Failed to create eurocargo shipment %s: %s', shipment_order_id, exc)


def _shipment_tokens(order) -> list[str]:
    '''Tokens of all shipments of *order*, unique, in box order.  For orders
    shipped before tokens were stored the token is taken from the URL.'''
    params = order.params or {}
    names = sorted((n for n in params if n.startswith(TOKEN_PARAM_PREFIX)),
                   key=lambda n: int(n[len(TOKEN_PARAM_PREFIX):]))
    tokens = [params[n] for n in names]
    if not tokens and params.get(URL_PARAM):
        tokens = [params[URL_PARAM].rstrip('/').rsplit('/', 1)[-1]]
    return list(dict.fromkeys(tokens))


def _single_line(value: Optional[str]) -> str:
    '''Eurocargo takes the address as one line: join line breaks with ", ".'''
    return _LINE_BREAKS.sub(', ', (value or '').strip()).strip(', ')


def _volumetric_kg(box):
    '''Return volumetric weight in kg for a single box unit: L × W × H / 5000.'''
    if box.length and box.width and box.height:
        return box.length * box.width * box.height / 5000
    return 0


def _box_units(boxes):
    '''Expand box list into individual (box, seq) tuples, one per physical unit.

    A box with quantity=3 yields three entries with the same box object.
    seq is 1-based and increments across all box entries.
    '''
    seq = 0
    for box in boxes:
        for _ in range(box.quantity):
            seq += 1
            yield box, seq


def _common_fields(order) -> dict:
    '''Return the recipient fields shared by every shipment payload.

    ``shipment_type_code`` is intentionally omitted: the carrier is chosen
    by the customer on the Eurocargo payment page, not at creation time.
    '''
    return {
        'customer_name': order.customer_name,
        'email': order.email,
        'address': _single_line(str(order.address)),
        'city': order.city_eng or '',
        'country': order.country_id or '',
        'zip': order.zip or '',
        'phone': order.phone or None,
        'tracking_code': order.tracking_id,
        'container_id': f'CNT-{order.invoice and order.invoice.export_id or order.invoice_id or order.id}',
    }


def _eur_rate(order) -> Optional[float]:
    '''Base currency → EUR rate valid when the order was created, or None.'''
    from app.currencies.models.currency import Currency
    eur = db.session.get(Currency, 'EUR')
    return eur.get_rate(order.when_created) if eur else None


def _items(order) -> list[dict]:
    '''Build the Eurocargo inventory from the order's shipped products.

    Lines of the same product at the same price are merged.  Lines beyond
    Eurocargo's limit are folded into one "Other items" line.
    '''
    from app.orders.models.order_product import OrderProductStatus

    ops = [op for op in order.order_products
           if op.status != OrderProductStatus.unavailable]
    if not ops:
        return []
    rate = _eur_rate(order)
    if rate is None:
        logger.error('Eurocargo items for order %s not sent: no EUR rate', order.id)
        return []
    rate = Decimal(str(rate))

    lines: dict[tuple, dict] = {}
    for op in ops:
        key = (op.product_id, op.price)
        if key in lines:
            lines[key]['quantity'] += op.quantity
            continue
        product = op.product
        lines[key] = {
            'name': (product.name_english or product.name or op.product_id)[:256],
            'weight_kg': (Decimal(product.weight or 0) / 1000).quantize(_GRAMS),
            'price_eur': (Decimal(op.price) * rate).quantize(_CENTS, ROUND_HALF_UP),
            'quantity': op.quantity,
        }
    items = list(lines.values())

    if len(items) > MAX_ITEMS:
        kept, rest = items[:MAX_ITEMS - 1], items[MAX_ITEMS - 1:]
        items = kept + [{
            'name': 'Other items',
            'weight_kg': sum(i['weight_kg'] * i['quantity'] for i in rest),
            'price_eur': sum(i['price_eur'] * i['quantity'] for i in rest),
            'quantity': 1,
        }]

    return [{**i, 'weight_kg': str(i['weight_kg']), 'price_eur': str(i['price_eur'])}
            for i in items]
