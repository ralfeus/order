''' Tests of the audit_log table model (app/models/audit_log.py) '''
from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, text

from tests import BaseTestCase, db
from app.models.audit_log import AuditLog, AuditLogImmutable


class TestAuditLogModel(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

    def _add(self, **kwargs):
        entry = AuditLog(**{'entity': 'order', 'entity_id': 'ORD-2026-11-0001',
                            'action': 'updated', **kwargs})
        db.session.add(entry)
        db.session.commit()
        return entry

    def test_round_trip_json_columns(self):
        entry = self._add(
            actor='admin', actor_type='admin', request_id='a' * 32,
            changes={'status': ['pending', 'shipped'], 'comment': [None, 'Привіт']},
            related={'user': 'jane'})
        db.session.expire_all()
        loaded = db.session.get(AuditLog, entry.id)
        self.assertEqual(loaded.changes, {'status': ['pending', 'shipped'],
                                          'comment': [None, 'Привіт']})
        self.assertEqual(loaded.related, {'user': 'jane'})
        self.assertIsNone(loaded.snapshot)
        self.assertEqual((loaded.actor, loaded.actor_type, loaded.request_id),
                         ('admin', 'admin', 'a' * 32))

    def test_created_at_defaults_to_utc_now(self):
        before = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        entry = self._add(action='created', snapshot={'id': 1})
        after = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=1)
        self.assertTrue(before <= entry.created_at <= after)

    def test_ids_increase(self):
        first, second = self._add(), self._add()
        self.assertGreater(second.id, first.id)

    def test_actor_and_request_optional(self):
        ''' Changes outside a request (celery, scripts) '''
        entry = self._add(action='deleted', snapshot={'id': 7})
        self.assertIsNone(entry.actor)
        self.assertIsNone(entry.request_id)

    def test_entity_id_stored_as_text(self):
        entry = self._add(entity_id=42)
        db.session.expire_all()
        self.assertEqual(db.session.get(AuditLog, entry.id).entity_id, '42')

    def test_update_is_refused(self):
        entry = self._add()
        entry.action = 'deleted'
        with self.assertRaises(AuditLogImmutable):
            db.session.commit()
        db.session.rollback()

    def test_delete_is_refused(self):
        entry = self._add()
        db.session.delete(entry)
        with self.assertRaises(AuditLogImmutable):
            db.session.commit()
        db.session.rollback()
        self.assertIsNotNone(db.session.get(AuditLog, entry.id))

    def test_indexes(self):
        indexes = {tuple(i['column_names'])
                   for i in inspect(db.engine).get_indexes('audit_log')}
        self.assertTrue({('created_at',), ('entity', 'entity_id'), ('request_id',)} <= indexes)

    def test_table_has_no_when_changed(self):
        ''' Append-only: no BaseModel bookkeeping columns '''
        columns = {row[1] for row in db.session.execute(text('pragma table_info(audit_log)'))}
        self.assertEqual(columns, {'id', 'created_at', 'request_id', 'actor', 'actor_type',
                                   'entity', 'entity_id', 'action', 'snapshot', 'changes',
                                   'related'})
