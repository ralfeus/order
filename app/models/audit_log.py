''' Audit trail of data changes: one row per changed entity per transaction.

Rows are written by the ORM hook in the same transaction as the change, so a
rolled-back change leaves no row and a committed one always has its row.

    action=created  snapshot={every column}
    action=updated  changes={column: [old, new]}
    action=deleted  snapshot={every column}

``related`` holds business ids of referenced rows. ``actor``/``request_id``
are empty for changes made outside an HTTP request or Celery task.

The table is append-only: the ORM refuses to update or delete its rows.
'''
from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Column, DateTime, Index, Integer, String, event
from sqlalchemy.dialects import mysql

from app import db


class AuditLogImmutable(Exception):
    ''' An attempt to change or delete an audit row '''


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AuditLog(db.Model):
    ''' One audited data change '''
    __tablename__ = 'audit_log'
    __table_args__ = (
        Index('ix_audit_log_entity', 'entity', 'entity_id'),
    )

    # SQLite autoincrements only an INTEGER primary key
    id = Column(BigInteger().with_variant(Integer, 'sqlite'), primary_key=True)
    created_at = Column(DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql'),
                        nullable=False, default=_utcnow, index=True)
    request_id = Column(String(32), index=True)
    actor = Column(String(128))
    actor_type = Column(String(16))
    entity = Column(String(64), nullable=False)
    entity_id = Column(String(128))
    action = Column(String(16), nullable=False)
    snapshot = Column(JSON)
    changes = Column(JSON)
    related = Column(JSON)

    def __init__(self, **kwargs):
        if kwargs.get('entity_id') is not None:
            kwargs['entity_id'] = str(kwargs['entity_id'])
        super().__init__(**kwargs)

    def __repr__(self):
        return f'<AuditLog {self.id}: {self.action} {self.entity} {self.entity_id}>'


@event.listens_for(AuditLog, 'before_update')
def _refuse_update(mapper, connection, target):
    raise AuditLogImmutable(f'{target!r} cannot be changed')


@event.listens_for(AuditLog, 'before_delete')
def _refuse_delete(mapper, connection, target):
    raise AuditLogImmutable(f'{target!r} cannot be deleted')
