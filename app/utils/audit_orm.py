''' Automatic audit of every ORM data change into the audit_log table.

A Session listener collects inserts, updates and deletes of every mapped
entity at flush time and, just before commit, adds one AuditLog row per
entity to the same transaction — a rolled-back change leaves no row:

    action=created  snapshot={every column}
    action=updated  changes={column: [old, new]}            (net over all flushes)
                    changes={relation: {added: [], removed: []}} (many-to-many)
    action=deleted  snapshot={every column}

``related`` names the business ids of referenced rows already loaded in the
session, looked up without emitting SQL. Actor and request come from
``get_audit_context()``.

Credentials are masked; values are made JSON-safe. A model opts out with
``__audit__ = False``. Bulk ``query.update()`` / Core statements bypass the
ORM and are not captured; neither are changes rolled back to a savepoint.
'''
from __future__ import annotations

import enum
import re
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import ColumnProperty, InstanceState, Mapper, Session
from sqlalchemy.orm.interfaces import MANYTOMANY

from app.models.audit_log import AuditLog
from app.utils.audit import get_audit_context

_PENDING = 'audit_pending'

# Business id shown as entity_id instead of the primary key.
_ENTITY_ID_ATTRS = {
    'User': 'username',
    'Role': 'name',
}
_MASKED = re.compile(r'password|token|secret|api_?key|uniquifier', re.IGNORECASE)
_MASK = '***'
# Bumped on every write; noise in an update's changes.
_IGNORED_ON_UPDATE = {'when_changed'}


def _audited(state: InstanceState) -> bool:
    return state.class_ is not AuditLog and getattr(state.class_, '__audit__', True)


def _entity(state: InstanceState) -> str:
    name = state.mapper.base_mapper.class_.__name__
    return re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower()


def _entity_id(state: InstanceState) -> Any:
    attr = _ENTITY_ID_ATTRS.get(state.mapper.base_mapper.class_.__name__)
    if attr and state.dict.get(attr) is not None:
        return state.dict[attr]
    # From the loaded attributes: a just-inserted row may have no identity key
    # yet; an expired instance (deleted after a commit) still has its identity.
    mapper = state.mapper
    pk = [state.dict.get(mapper.get_property_by_column(col).key) for col in mapper.primary_key]
    if None in pk and state.identity:
        pk = list(state.identity)
    return pk[0] if len(pk) == 1 else ':'.join(str(v) for v in pk)


def _json_safe(prop: ColumnProperty, value: Any) -> Any:
    ''' The value as stored, in a form the JSON column accepts '''
    if value is None:
        return None
    if _MASKED.search(prop.key):
        return _MASK
    if isinstance(value, Decimal):
        scale = getattr(prop.columns[0].type, 'scale', None)
        return str(value.quantize(Decimal(1).scaleb(-scale)) if scale is not None else value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return value.name  # as an Enum column stores it
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f'<{len(value)} bytes>'
    if isinstance(value, (str, int, float, bool, list, dict)):
        return value
    return str(value)


def _snapshot(state: InstanceState) -> dict:
    ''' Loaded column values, read from the instance dict (never loads) '''
    return {prop.key: _json_safe(prop, state.dict[prop.key])
            for prop in state.mapper.column_attrs if prop.key in state.dict}


def _ids(objects) -> list:
    return [_entity_id(inspect(obj)) for obj in objects if obj is not None]


def _collection_changes(state: InstanceState) -> dict:
    ''' Many-to-many changes: their association rows are not entities '''
    changes = {}
    for rel in state.mapper.relationships:
        if rel.direction is not MANYTOMANY:
            continue
        history = state.attrs[rel.key].history
        if history.added or history.deleted:
            changes[rel.key] = {'added': _ids(history.added), 'removed': _ids(history.deleted)}
    return changes


def _changes(state: InstanceState) -> dict:
    changes = {}
    for prop in state.mapper.column_attrs:
        if prop.key in _IGNORED_ON_UPDATE:
            continue
        history = state.attrs[prop.key].history
        if not history.has_changes():
            continue
        old = history.deleted[0] if history.deleted else None
        new = history.added[0] if history.added else None
        changes[prop.key] = [_json_safe(prop, old), _json_safe(prop, new)]
    return {**changes, **_collection_changes(state)}


def _merge(earlier: dict, later: dict) -> dict:
    ''' Net changes of two flushes; a value changed back drops out '''
    merged = dict(earlier)
    for key, change in later.items():
        before = merged.get(key)
        if isinstance(change, dict):
            added = [i for i in (before or {}).get('added', []) if i not in change['removed']]
            removed = [i for i in (before or {}).get('removed', []) if i not in change['added']]
            added += [i for i in change['added'] if i not in removed and i not in added]
            removed += [i for i in change['removed'] if i not in added and i not in removed]
            merged[key] = {'added': added, 'removed': removed}
        else:
            merged[key] = [before[0] if before else change[0], change[1]]
    return {k: v for k, v in merged.items()
            if (isinstance(v, dict) and (v['added'] or v['removed']))
            or (isinstance(v, list) and v[0] != v[1])}


def _related(session: Session, state: InstanceState) -> dict:
    ''' Business ids of rows this one references by foreign key, when loaded '''
    related = {}
    registry = state.mapper.registry
    for prop in state.mapper.column_attrs:
        fk_value = state.dict.get(prop.key)
        if fk_value is None:
            continue
        for fk in prop.columns[0].foreign_keys:
            if not fk.column.primary_key:
                continue
            target = next((m for m in registry.mappers
                           if m.local_table is fk.column.table and m.inherits is None), None)
            if target is None or len(target.primary_key) != 1:
                continue
            obj = session.identity_map.get(target.identity_key_from_primary_key([fk_value]))
            if obj is not None:
                target_state = inspect(obj)
                related[_entity(target_state)] = _entity_id(target_state)
    return related


def _noop(target, value, oldvalue, initiator):
    return value


def _track_old_values(mapper: Mapper, class_) -> None:
    ''' Load the old value when an expired column is set (e.g. after a commit),
    so an update's changes show the real old value, not null. '''
    for prop in mapper.column_attrs:
        attr = getattr(class_, prop.key)
        if not event.contains(attr, 'set', _noop):
            event.listen(attr, 'set', _noop, active_history=True, retval=True)


event.listen(Mapper, 'mapper_configured', _track_old_values)


@event.listens_for(Session, 'after_flush')
def _collect(session: Session, flush_context) -> None:
    pending: dict = session.info.setdefault(_PENDING, {})
    touched = []
    for obj in session.new:
        state = inspect(obj)
        if not _audited(state):
            continue
        snapshot = _snapshot(state)
        snapshot.update({k: v['added'] for k, v in _collection_changes(state).items()})
        pending[state] = {'action': 'created', 'snapshot': snapshot}
        touched.append(state)
    for obj in session.dirty:
        state = inspect(obj)
        if not _audited(state):
            continue
        changes = _changes(state)
        if not changes:
            continue
        entry = pending.get(state)
        if entry is None:
            pending[state] = {'action': 'updated', 'changes': _merge({}, changes)}
        elif entry['action'] == 'created':
            entry['snapshot'].update({k: v[1] if isinstance(v, list) else v['added']
                                      for k, v in changes.items()})
        else:
            entry['changes'] = _merge(entry['changes'], changes)
        touched.append(state)
    for obj in session.deleted:
        state = inspect(obj)
        if not _audited(state):
            continue
        entry = pending.get(state)
        if entry is not None and entry['action'] == 'created':
            del pending[state]  # never existed outside this transaction
            continue
        pending[state] = {'action': 'deleted', 'snapshot': _snapshot(state)}
        touched.append(state)
    # Resolved now, while loaded: after commit the instances are expired.
    for state in touched:
        entry = pending.get(state)
        if entry is None:
            continue
        entry['entity'] = _entity(state)
        entry['entity_id'] = _entity_id(state)
        entry['related'] = {**entry.get('related', {}), **_related(session, state)}


@event.listens_for(Session, 'before_commit')
def _write(session: Session) -> None:
    ''' Add the collected changes as AuditLog rows to the committing transaction '''
    session.flush()  # the last changes reach _collect
    pending: dict = session.info.pop(_PENDING, None) or {}
    entries = [e for e in pending.values()
               if e['action'] != 'updated' or e['changes']]
    if not entries:
        return
    ctx = get_audit_context()
    session.add_all([
        AuditLog(request_id=ctx.request_id, actor=ctx.actor, actor_type=ctx.actor_type,
                 entity=e['entity'], entity_id=e['entity_id'], action=e['action'],
                 snapshot=e.get('snapshot'), changes=e.get('changes'),
                 related=e.get('related') or None)
        for e in entries])


def _plain(value: Any) -> Any:
    ''' A JSON-safe form of a value not tied to a column '''
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def audit_bulk(session: Session, entity: str, *, rows: int, changes: dict,
               entity_id: Any = None, related: dict | None = None,
               action: str = 'bulk_updated') -> None:
    ''' Audit a statement that bypasses the ORM (Core ``update()``/``delete()``):
    one row for the whole statement, added to the same transaction. ``rows`` is
    the statement's rowcount; nothing is written when it changed no rows. '''
    if not rows:
        return
    ctx = get_audit_context()
    session.add(AuditLog(
        request_id=ctx.request_id, actor=ctx.actor, actor_type=ctx.actor_type,
        entity=entity, entity_id=entity_id, action=action,
        snapshot={'rows': rows}, changes=_plain(changes),
        related=_plain(related) or None))


@event.listens_for(Session, 'after_transaction_end')
def _discard(session: Session, transaction) -> None:
    ''' Whatever was not committed (rollback, close) is not audited '''
    if transaction.parent is None:
        session.info.pop(_PENDING, None)
