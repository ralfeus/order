#!/bin/bash
set -e

if [ "$CELERY" = "1" ]; then
    # AtomyQuick connects to the shared browser service, so the worker needs
    # no local X server.
    exec celery -A app.worker worker --loglevel=INFO --concurrency ${CELERY_WORKERS:-1} -E -B \
         --schedule-filename /tmp/celerybeat-schedule \
         --queues "$CELERY_QUEUE"
else
    # Fail fast: never serve requests against an outdated schema.
    # An empty (new tenant) database first gets the schema of the models,
    # stamped as migrated: the migration history doesn't start from empty.
    FLASK_APP=app flask bootstrap-db
    FLASK_APP=app flask db upgrade
    exec gunicorn --bind 0.0.0.0:5000 \
        -w "${GUNICORN_WORKERS:-5}" \
        --limit-request-line 8190 \
        --statsd-host statsd:8125 \
        --statsd-prefix tenant \
        "app:create_app()"
fi
