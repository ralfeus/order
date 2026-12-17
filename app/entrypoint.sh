#!/bin/bash
set -e

if [ "$CELERY" = "1" ]; then
    # Patchright launches a headed browser in the worker. Provide a virtual
    # X display so no physical display is required. Start Xvfb directly instead
    # of xvfb-run, whose readiness-signal handling can race and hang.
    export DISPLAY=:99
    # A restarted container keeps /tmp but gets a new PID namespace, so the old
    # lock file can appear to belong to the new Xvfb process and make it abort.
    mkdir -p /tmp/.X11-unix
    rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
    Xvfb "$DISPLAY" -screen 0 1920x1080x24 -nolisten tcp -ac >/tmp/xvfb.log 2>&1 &
    xvfb_pid=$!
    ready=0
    for _ in $(seq 1 100); do
        if ! kill -0 "$xvfb_pid" 2>/dev/null; then
            echo "Xvfb exited before display $DISPLAY became ready" >&2
            cat /tmp/xvfb.log >&2 || true
            exit 1
        fi
        if [ -S /tmp/.X11-unix/X99 ]; then
            ready=1
            break
        fi
        sleep 0.1
    done
    if [ "$ready" != "1" ] || ! kill -0 "$xvfb_pid" 2>/dev/null; then
        echo "Xvfb failed to start on display $DISPLAY" >&2
        cat /tmp/xvfb.log >&2 || true
        exit 1
    fi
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
