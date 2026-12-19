#!/bin/sh
set -eu
exec celery -A app.core.celery_app.celery worker --loglevel=INFO --concurrency=1
