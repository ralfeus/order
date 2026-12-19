import logging
from operator import itemgetter

from flask import Response, abort, current_app, jsonify, request
from flask_login import login_required, current_user
from flask_security.decorators import roles_required

from sqlalchemy import or_

from app import db
from app.purchase import bp_api_admin
from app.tools import prepare_datatables_query, modify_object

from app.models.address import Address
from app.orders.models.order import Order
from app.orders.models.subcustomer import Subcustomer
from app.products.models.product import DEFAULT_VENDOR
from app.purchase.models import Company, PurchaseOrder, PurchaseOrderStatus
from app.purchase.validators.purchase_order import PurchaseOrderValidator
from app.purchase.po_manager import NoPurchaseOrderVendorError, create_purchase_orders, \
    get_default_vendor_id
from common.exceptions import PurchaseOrderError
from common.utils.atomy_login import validate_credentials

from app.purchase.models.vendor_manager import PurchaseOrderVendorManager

@bp_api_admin.route('/order', defaults={'po_id': None})
@bp_api_admin.route('/order/<po_id>')
@login_required
@roles_required('po-admin')
def get_purchase_orders(po_id):
    ''' Returns all or selected purchase orders in JSON '''
    purchase_orders: list[PurchaseOrder] = PurchaseOrder.query #type: ignore
    if po_id is not None:
        purchase_orders = purchase_orders.filter_by(id=po_id) #type: ignore
        if purchase_orders.count() == 1: #type: ignore
            return jsonify(purchase_orders.first().to_dict()) #type: ignore
    if request.args.get('status'):
        purchase_orders = purchase_orders.filter_by( #type: ignore
            status=PurchaseOrderStatus[request.args['status']].name)
    if request.args.get('draw') is not None: # Args were provided by DataTables
        purchase_orders, records_total, records_filtered = prepare_datatables_query(
            purchase_orders, request.values,
            or_(
                PurchaseOrder.id.like(f"%{request.values['search[value]']}%"), #type:ignore
                PurchaseOrder.customer.has( #type: ignore
                    Subcustomer.name.like(f"%{request.values['search[value]']}%")), #type:ignore
                PurchaseOrder.status.like(f'%{request.values["search[value]"]}%') #type:ignore
            )
        )
        return jsonify({
            'draw': request.values['draw'],
            'recordsTotal': records_total,
            'recordsFiltered': records_filtered,
            'data': [entry.to_dict() for entry in purchase_orders]
        })
    if purchase_orders.count() == 0: #type: ignore
        abort(Response("No purchase orders were found", status=404))
    else:
        return jsonify([entry.to_dict() for entry in purchase_orders])

@bp_api_admin.route('/order', methods=['POST'])
@login_required
@roles_required('po-admin')
def admin_create_purchase_orders():
    '''
    Creates purchase order.
    Accepts order details in payload
    Returns JSON
    '''
    with PurchaseOrderValidator(request) as validator:
        if not validator.validate():
            return jsonify({
                'data': [],
                'error': "Couldn't create a purchase order",
                'fieldErrors': [{'name': message.split(':')[0], 'status': message.split(':')[1]}
                                for message in validator.errors]
            })

    payload = request.get_json()
    if not payload:
        abort(Response("No purchase order data was provided", status=400))
    order: Order = db.session.get(Order, payload['order_id']) #type: ignore
    company: Company = db.session.get(Company, payload['company_id']) #type: ignore
    address: Address = db.session.get(Address, payload['address_id']) #type: ignore
    vendor_ids = [v.id for v in PurchaseOrderVendorManager.get_vendors(config=current_app.config)]
    vendors = payload.get('vendors') or {}
    for vendor_id in [payload.get('vendor'), *vendors.values()]:
        if vendor_id and vendor_id not in vendor_ids:
            abort(Response(f"No vendor <{vendor_id}> was found", status=400))
    vendor = PurchaseOrderVendorManager.get_vendor(payload['vendor'], config=current_app.config) \
        if payload.get('vendor') else None
    payload.pop('vendor', None)
    payload['purchase_restricted_products'] = payload.get('purchase_restricted_products', False)

    try:
        purchase_orders = create_purchase_orders(
            order, company, address, vendor, **payload
        )
    except NoPurchaseOrderVendorError as ex:
        abort(Response(str(ex), status=400))
    except PurchaseOrderError:
        return jsonify({
                'data': [],
                'error': f"Purchase orders for order {order.id} already exist",
                'status': 409
            })
    from app.purchase.jobs import post_purchase_orders
    try:
        task = post_purchase_orders.apply_async(retry=False, connect_timeout=1)
        current_app.logger.info("Post purchase orders task ID is %s", task.id)
    except Exception as ex:
        current_app.logger.warning("Created purchase orders but couldn't add background task")
        current_app.logger.warning(str(ex))

    return (jsonify({'data': [po.to_dict() for po in purchase_orders]}), 202)

@bp_api_admin.route('/order/<po_id>', methods=['POST'])
@login_required
@roles_required('po-admin')
def update_purchase_order(po_id):
    logger = logging.getLogger('update_purchase_order')
    po: PurchaseOrder = db.session.get(PurchaseOrder, po_id) #type: ignore
    if po is None:
        abort(Response("No purchase order <{po_id}> was found", status=404))

    from app.purchase.jobs import post_purchase_orders, update_purchase_orders_status
    payload: dict[str, Any] = request.get_json() #type: ignore
    try:
        if request.values.get('action') == 'repost':
            po.reset_status()
            db.session.commit() #type: ignore
            task = post_purchase_orders.apply_async(
                kwargs={'po_id': po.id}, retry=False, connect_timeout=1)
            # post_purchase_orders(po.id)
            logger.info("Reposting PO %s by %s", po_id, current_user)
            logger.info("Post purchase orders task ID is %s", task.id)
            result = jsonify({'data': [po.to_dict()]})
        elif request.values.get('action') == 'update_status':
            logger.info("Updating POs status")
            task = update_purchase_orders_status.apply_async(
                kwargs={'po_id': po_id}, retry=False, connect_timeout=1)
            logger.info("Update POs status task ID is %s", task.id)
            result = jsonify({'data': [po.to_dict()]})
        else:
            logger.info('Modifying purchase order %s by %s with data: %s',
                        po_id, current_user, payload)
            if not po.is_editable():
                return jsonify({
                    'data': po.to_dict(),
                    'error': f"The purchase order &lt;{po.id}&gt; isn't in editable state"
                })
            editable_attributes = ['customer_id', 'payment_account', 'purchase_date',
                'vendor', 'vendor_po_id']
            po = modify_object(po, payload, editable_attributes) #type: ignore
            if payload.get('status') is not None:
                po.set_status(payload['status'])
            result = jsonify({'data': [po.to_dict()]})
    except: # Exception as ex:
        logger.exception("Couldn't update PO %s", po_id)
        abort(Response(po_id, 500))
    db.session.commit() #type: ignore
    return result
    # task = post_purchase_orders() # For debug purposes only


@bp_api_admin.route('/company_list')
@login_required
@roles_required('po-admin')
def get_companies():
    companies = Company.query.filter_by(enabled=True)
    return jsonify(sorted(
        [entry.to_dict() for entry in companies],
        key=itemgetter('name')))

@bp_api_admin.route('/status')
@login_required
@roles_required('po-admin')
def get_statuses():
    return jsonify([i.name for i in PurchaseOrderStatus])

@bp_api_admin.route('/vendor')
@login_required
@roles_required('po-admin')
def get_vendors():
    vendor_mgmt = PurchaseOrderVendorManager()
    return jsonify([v.to_dict() for v in vendor_mgmt.get_vendors(config=current_app.config)])

@bp_api_admin.route('/vendor/default')
@login_required
@roles_required('po-admin')
def get_default_vendors():
    '''Returns default purchase order vendor ID for each product vendor'''
    from app.products.models.product import VENDORS
    return jsonify({product_vendor: get_default_vendor_id(product_vendor)
                    for product_vendor in VENDORS})

@bp_api_admin.route('/order/validate', methods=['POST'])
@login_required
@roles_required('po-admin')
def validate_po_input():
    payload = request.get_json()
    if payload is None:
        abort(400)
    error_subcustomers = []
    checked = 0
    order = db.session.get(Order, payload['order_id']) \
        if payload.get('order_id') else None
    if order is not None:
        # Suborders of other vendors are purchased with the company account
        for suborder in [s for s in order.suborders if s.vendor == DEFAULT_VENDOR]:
            subcustomer = suborder.subcustomer
            checked += 1
            error = validate_credentials(
                current_app.config.get('ATOMY_LOGIN_URL'),
                subcustomer.username, subcustomer.password,
                socks5_proxy=current_app.config.get('SOCKS5_PROXY'),
                logger=current_app.logger)
            if error:
                current_app.logger.info(
                    "Couldn't validate subcustomer %s: %s", subcustomer.username, error)
                error_subcustomers.append(subcustomer.username)
    # `checked` is the number of subcustomers whose credentials were checked
    if error_subcustomers:
        return jsonify({
            'status': 'error',
            'message': "Couldn't validate subcustomers: " + ','.join(error_subcustomers),
            'checked': checked,
        })
    return jsonify({'status': 'success', 'checked': checked})