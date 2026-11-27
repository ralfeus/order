''' Who changes data, and within which request — for the audit trail.

``get_audit_context()`` returns ``(request_id, actor, actor_type)``:

    HTTP request  request_id  generated per request, returned as X-Request-ID
                  actor       username of the logged-in user, or 'anonymous'
                  actor_type  admin | user | anonymous
    Celery task   request_id  the task id;  actor = task name;  actor_type = task
    otherwise     request_id  None;         actor = 'system'; actor_type = system
                  (scripts, flask shell, migrations)

In a request the actor is read at call time, so changes made by the login
request itself are attributed to the user who just logged in.
'''
from __future__ import annotations

import uuid
from contextvars import ContextVar
from typing import NamedTuple, Optional

from celery.signals import task_postrun, task_prerun
from flask import Flask, g, has_request_context


class AuditContext(NamedTuple):
    request_id: Optional[str]
    actor: str
    actor_type: str


SYSTEM_CONTEXT = AuditContext(None, 'system', 'system')

_task_context: ContextVar[AuditContext] = ContextVar('audit_task_context',
                                                     default=SYSTEM_CONTEXT)


def _request_context() -> AuditContext:
    from flask_security import current_user
    request_id = g.get('audit_request_id')
    if current_user and current_user.is_authenticated:
        actor_type = 'admin' if current_user.has_role('admin') else 'user'
        return AuditContext(request_id, current_user.username, actor_type)
    return AuditContext(request_id, 'anonymous', 'anonymous')


def get_audit_context() -> AuditContext:
    if has_request_context():
        return _request_context()
    return _task_context.get()


def init_audit(app: Flask) -> None:
    ''' Give every request an id, returned to the client as X-Request-ID.
    A client-supplied X-Request-ID is ignored: ids must not be forgeable. '''

    @app.before_request
    def _bind_request_id():
        g.audit_request_id = uuid.uuid4().hex

    @app.after_request
    def _send_request_id(response):
        request_id = g.get('audit_request_id')
        if request_id:
            response.headers['X-Request-ID'] = request_id
        return response


_task_tokens: dict = {}


@task_prerun.connect
def _bind_task(sender=None, task_id=None, task=None, **_):
    name = getattr(task or sender, 'name', None) or 'task'
    request_id = task_id.replace('-', '') if task_id else None
    _task_tokens[task_id] = _task_context.set(AuditContext(request_id, name, 'task'))


@task_postrun.connect
def _unbind_task(sender=None, task_id=None, **_):
    token = _task_tokens.pop(task_id, None)
    if token is not None:
        _task_context.reset(token)
