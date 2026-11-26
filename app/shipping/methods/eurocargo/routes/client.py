'''Admin client routes for EurocargoShipping'''
from io import BytesIO

from flask import Response, abort, render_template, request, send_file
from flask_security import login_required, roles_required

from app import db
from app.orders.models.order import Order

from .. import bp_client_admin
from ..models.eurocargo_shipping import EurocargoShipping


@bp_client_admin.route('/label')
@login_required
@roles_required('admin')
def admin_print_label():
    order_id = request.args.get('order_id')
    order: Order = Order.query.filter_by(id=order_id).first()
    if order is None:
        abort(404)
    if not isinstance(order.shipping, EurocargoShipping):
        return Response(f"The order {order.id} is not shipped by Eurocargo", status=400)
    try:
        pdf_bytes = order.shipping.print(order)
        return send_file(
            BytesIO(pdf_bytes),
            download_name=f'label-{order.id}.pdf',
            as_attachment=True,
            mimetype='application/pdf',
        )
    except Exception as e:
        return Response(str(e), status=400)


@bp_client_admin.route('/<int:shipping_id>')
@login_required
@roles_required('admin')
def admin_edit(shipping_id):
    shipping = db.session.get(EurocargoShipping, shipping_id)
    return render_template('admin_edit_eurocargo.html', shipping=shipping)
