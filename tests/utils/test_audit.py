''' Tests of the audit context: who changes data, in which request (app/utils/audit.py) '''
import contextvars
import re

from celery.signals import task_postrun, task_prerun
from flask import g
from flask_security import login_user, logout_user

from tests import BaseTestCase, db
from app.users.models.role import Role
from app.users.models.user import User
from app.utils.audit import SYSTEM_CONTEXT, AuditContext, get_audit_context

_REQUEST_ID = re.compile(r'^[0-9a-f]{32}$')


class _Task:
    ''' Stands in for a Celery task: signal senders must be hashable '''
    def __init__(self, name):
        self.name = name


class TestRequestId(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

    def test_response_carries_request_id(self):
        res = self.client.get('/no-such-page')
        self.assertRegex(res.headers['X-Request-ID'], _REQUEST_ID)

    def test_each_request_gets_its_own_id(self):
        first = self.client.get('/no-such-page').headers['X-Request-ID']
        second = self.client.get('/no-such-page').headers['X-Request-ID']
        self.assertNotEqual(first, second)

    def test_client_supplied_id_is_ignored(self):
        ''' A caller must not be able to forge or collide request ids '''
        res = self.client.get('/no-such-page', headers={'X-Request-ID': 'f' * 32})
        self.assertNotEqual(res.headers['X-Request-ID'], 'f' * 32)


class TestActorInRequest(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()
        admin_role = Role(name='admin')
        self.admin = User(username='root_admin', email='a@x.cz', password_hash='x',
                          enabled=True, roles=[admin_role])
        self.user = User(username='jane', email='j@x.cz', password_hash='x', enabled=True)
        self.try_add_entities([admin_role, self.admin, self.user])

    def _context_in_request(self, user=None):
        with self.app.test_request_context('/'):
            self.app.preprocess_request()
            if user:
                login_user(user)
            ctx = get_audit_context()
            request_id = g.audit_request_id
            if user:
                logout_user()
        return ctx, request_id

    def test_anonymous(self):
        ctx, request_id = self._context_in_request()
        self.assertEqual(ctx, AuditContext(request_id, 'anonymous', 'anonymous'))
        self.assertRegex(ctx.request_id, _REQUEST_ID)

    def test_customer(self):
        ctx, _ = self._context_in_request(self.user)
        self.assertEqual((ctx.actor, ctx.actor_type), ('jane', 'user'))

    def test_admin(self):
        ctx, _ = self._context_in_request(self.admin)
        self.assertEqual((ctx.actor, ctx.actor_type), ('root_admin', 'admin'))

    def test_actor_follows_login_within_request(self):
        ''' The login request itself is attributed to the user who logged in '''
        with self.app.test_request_context('/'):
            self.app.preprocess_request()
            before = get_audit_context()
            login_user(self.user)
            after = get_audit_context()
            logout_user()
        self.assertEqual(before.actor, 'anonymous')
        self.assertEqual(after.actor, 'jane')
        self.assertEqual(before.request_id, after.request_id)


class TestActorOutsideRequest(BaseTestCase):
    ''' Run in a fresh context: no request context, as in a Celery worker or script
    (other tests may leave request contexts pushed) '''
    @staticmethod
    def _outside_request(fn):
        return contextvars.Context().run(fn)

    def test_system_by_default(self):
        ''' Scripts, flask shell, migrations '''
        self.assertEqual(self._outside_request(get_audit_context), SYSTEM_CONTEXT)
        self.assertEqual((SYSTEM_CONTEXT.actor, SYSTEM_CONTEXT.actor_type),
                         ('system', 'system'))
        self.assertIsNone(SYSTEM_CONTEXT.request_id)

    def test_celery_task_is_the_actor(self):
        task = _Task('app.jobs.import_products')
        task_id = '1b4e28ba-2fa1-11d2-883f-0016d3cca427'

        def run():
            task_prerun.send(sender=task, task_id=task_id, task=task)
            inside = get_audit_context()
            task_postrun.send(sender=task, task_id=task_id, task=task)
            return inside, get_audit_context()
        inside, after = self._outside_request(run)
        self.assertEqual(inside, AuditContext('1b4e28ba2fa111d2883f0016d3cca427',
                                              'app.jobs.import_products', 'task'))
        self.assertEqual(after, SYSTEM_CONTEXT)

    def test_task_without_id(self):
        task = _Task('t')

        def run():
            task_prerun.send(sender=task, task_id=None, task=task)
            inside = get_audit_context()
            task_postrun.send(sender=task, task_id=None, task=task)
            return inside
        self.assertEqual(self._outside_request(run), AuditContext(None, 't', 'task'))

    def test_request_wins_over_task_context(self):
        ''' A task running code under a test/request context still sees the request '''
        task = _Task('t')
        task_prerun.send(sender=task, task_id='x', task=task)
        try:
            with self.app.test_request_context('/'):
                self.app.preprocess_request()
                ctx = get_audit_context()
        finally:
            task_postrun.send(sender=task, task_id='x', task=task)
        self.assertEqual(ctx.actor_type, 'anonymous')
