from datetime import datetime
import math
from typing import Any, Callable, Optional
from flask.globals import current_app
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from flask import jsonify, request
from flask_security import current_user, login_required, login_user, roles_required

from app import db, security
from app.network.models.node import Node
from app.settings.models import Setting
from app.tools import modify_object
from app.users import bp_api_admin, bp_api_user
from app.users.models.user import Role, User
from app.users.validators.user import UserValidator, UserEditValidator

@bp_api_user.route('/disclaimer_consent', methods=['GET'])
@login_required
def get_disclaimer_consent():
    '''Get disclaimer text and current user's permanent consent status'''
    return jsonify({
        'text': Setting.get('order.new.disclaimer'),
        'permanent_consent': current_user.get_profile().get('disclaimer_permanent_consent', False)
    })

@bp_api_user.route('/disclaimer_consent', methods=['POST'])
@login_required
def set_disclaimer_consent():
    '''Store permanent disclaimer consent in current user's profile'''
    profile = current_user.get_profile()
    profile['disclaimer_permanent_consent'] = True
    current_user.set_profile(profile)
    db.session.commit()
    return jsonify({'permanent_consent': True})

@bp_api_user.route('/currency', methods=['POST'])
@login_required
def set_currency():
    '''Set the preferred currency for the current user'''
    from app.currencies.models import Currency
    code = (request.get_json() or {}).get('currency_code')
    if not code:
        return jsonify({'error': 'currency_code is required'}), 400
    currency = db.session.get(Currency, code)
    if not currency or not currency.enabled:
        return jsonify({'error': f'Unknown or disabled currency: {code}'}), 404
    current_user.currency_code = code
    db.session.commit()
    return jsonify({'currency_code': code})


def _validate_catalog_country(value) -> Optional[str]:
    from app.models import Country
    if not isinstance(value, str) or db.session.get(Country, value) is None:
        return f'Unknown country: {value}'
    return None

def _validate_catalog_markup(value) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
       or not math.isfinite(value) or value <= 0:
        return f'Markup must be a positive number: {value}'
    return None

def _validate_catalog_shipping(value) -> Optional[str]:
    from app.shipping.models.shipping import NoShipping, Shipping
    shipping = db.session.get(Shipping, value) \
        if isinstance(value, int) and not isinstance(value, bool) else None
    if shipping is None or not shipping.enabled or isinstance(shipping, NoShipping):
        return f'Unknown shipping method: {value}'
    return None

_preference_validators: dict[str, Callable[[Any], Optional[str]]] = {
    'catalog_country': _validate_catalog_country,
    'catalog_markup': _validate_catalog_markup,
    'catalog_shipping': _validate_catalog_shipping,
}

@bp_api_user.route('/preferences', methods=['POST'])
@login_required
def set_preferences():
    '''Store non-essential preferences (e.g. catalog calculation base)
    in current user's profile. Payload is applied only if all fields are valid'''
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload:
        return jsonify({'error': 'No preferences provided'}), 400
    errors = [
        _preference_validators[key](value) if key in _preference_validators
        else f'Unknown preference: {key}'
        for key, value in payload.items()
    ]
    errors = [error for error in errors if error]
    if errors:
        return jsonify({'error': '; '.join(errors)}), 400
    profile = current_user.get_profile()
    profile.update(payload)
    current_user.set_profile(profile)
    db.session.commit()
    return jsonify(payload)


@bp_api_user.route('/signup', methods=['POST'])
def signup():
    """
    User sign-up page.
    POST requests validate form & user creation.
    """
    logger = current_app.logger.getChild('signup')
    with UserValidator(request) as validator:
        if not validator.validate():
            return jsonify({
                'data': [],
                'error': "Couldn't create a user",
                'fieldErrors': [{'name': message.split(':')[0], 'status': message.split(':')[1]}
                                for message in validator.errors]
            }), 400
    payload: dict[str, Any] = request.get_json() # type: ignore
    existing_user = User.query. \
        filter_by(username=payload['username']).first()
    if existing_user is not None:
        logger.warning("Attempt to create user %s whilst %s exist", existing_user.username, existing_user)
        return jsonify({
            'data': [],
            'error': 'A user already exists.'
        }), 409
    user = security.datastore.create_user( #type: ignore
        username=payload['username'],
        password=payload['password'],
        email=payload.get('email'),
        phone=payload['phone'],
        atomy_id=payload['atomy_id'] if 'atomy_id' in payload and payload['atomy_id'] != '' else None,
        when_created=datetime.now(),
        active=False)
    if user.atomy_id and db.session.get(Node, user.atomy_id.strip()):
        user.enabled = True
    db.session.add(user) # type: ignore
    db.session.commit()  # type: ignore
    if user.enabled:
        login_user(user)  # Log in as newly created user
        return jsonify({
            'data': [user.to_dict()],
            'error': None
        }), 201
    else:
        logger.info("User %s has been created but not activated", user.username)
        return jsonify ({
            'data': [],
            'error': 'You have succesfully signed up. Wait till adminitrator will activate your account'
        }), 201


@bp_api_admin.route('', methods=['POST'])
@login_required
@roles_required('admin')
def create_user():
    '''Creates new user'''
    with UserValidator(request) as validator:
        if not validator.validate():
            return jsonify({
                'data': [],
                'error': "Couldn't create a user",
                'fieldErrors': [{'name': message.split(':')[0], 'status': message.split(':')[1]}
                                for message in validator.errors]
            }), 400
    payload: dict[str, Any] = request.get_json() #type: ignore
    user = User(
        username=payload['username'],
        email=payload['email'],
        phone=payload['phone'],
        atomy_id=payload['atomy_id'],
        enabled=True
    )
    user.set_password(payload['password'])
    db.session.add(user) #type: ignore
    db.session.commit() #type: ignore
    return jsonify({'data': [user.to_dict()]})


@bp_api_admin.route('/<user_ids>', methods=['DELETE'])
@login_required
@roles_required('admin')
def delete_user(user_ids):
    '''Deletes users by their comma-separated ids. Deleted through the ORM, so
    every deletion is audited and the users' role links go with them. Users
    still referenced by business records (orders, payments...) are not deleted.
    An admin can't delete themselves; as only admins can call this, that also
    keeps at least one admin.'''
    logger = current_app.logger.getChild('delete_user')
    result = None
    try:
        # Parsed, so '00' or ' 0' can't slip past the self-check below
        ids = [int(user_id) for user_id in user_ids.split(',')]
    except ValueError:
        result = jsonify({'error': f"Invalid user ids: {user_ids}"})
        result.status_code = 400
        return result
    if current_user.id in ids:
        result = jsonify({'error': "You can't delete yourself"})
        result.status_code = 409
        return result
    try:
        for user in User.query.filter(User.id.in_(ids)):
            db.session.delete(user) #type: ignore
        db.session.commit() #type: ignore
        result = jsonify({
            'status': 'success'
        })
    except IntegrityError:
        db.session.rollback() #type: ignore
        logger.warning("Can't delete user %s as it's used in some orders", user_ids)
        result = jsonify({
            'error': f"Can't delete user {user_ids} as it's used in some orders"
        })
        result.status_code = 409

    return result

@bp_api_admin.route('')
@login_required
@roles_required('admin')
def get_user():
    '''Returns list of products in JSON'''
    users = User.query

    if request.values.get('initialValue') is not None:
        user = users.get(request.values.get('value'))
        return jsonify(
            {'id': user.id, 'text': user.username} \
                if user is not None else {})
    if request.values.get('q') is not None:
        users = users.filter(User.username.like(f'%{request.values["q"]}%'))
    if request.values.get('page') is not None:
        page = int(request.values['page'])
        total_results = users.count()
        users = users.offset((page - 1) * 100).limit(page * 100)
        return jsonify({
            'results': [entry.to_dict() for entry in users],
            'pagination': {
                'more': total_results > page * 100
            }
        })

    return jsonify([user.to_dict() for user in users])


@bp_api_admin.route('/<int:user_id>', methods=['POST'])
@login_required
@roles_required('admin')
def save_user(user_id):
    with UserEditValidator(request) as validator:
        if not validator.validate():
            return jsonify({
                'data': [],
                'error': "Couldn't update a user",
                'fieldErrors': [{'name': message.split(':')[0], 'status': message.split(':')[1]}
                                for message in validator.errors]
            }), 400
    user = db.session.get(User, user_id)
    payload: dict[str, Any] = request.get_json() #type: ignore
    if 'roles' in payload.keys():
        user.roles = Role.query.filter(Role.id.in_(payload['roles'])).all()

    modify_object(user, payload, ['username', 'email', 'phone', 'atomy_id', 'enabled'])
    if 'password' in payload.keys() and payload['password'] != '':
        user.set_password(payload['password'])
    user.when_changed = datetime.now()
    db.session.commit() #type: ignore
    return jsonify({'data': [user.to_dict()]})
