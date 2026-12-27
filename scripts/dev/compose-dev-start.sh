#!/bin/bash
# Container start command for docker-compose-dev.yml only. The servers start
# with /srv/run-manage-py.sh, which this does not replace.
#
# It differs from run-manage-py.sh in two ways:
#
# - It does not source caper/config.sh. The checkout is bind-mounted over /srv,
#   so a config.sh there would override the database URI compose sets and point
#   the container somewhere other than the compose mongodb service. Everything
#   comes from .env and the compose file instead.
#
# - It runs migrate, which the server image runs at build time. A compose build
#   cannot (MANAGE_PY_AT_BUILD=false), because the mongodb service does not exist
#   yet while the image builds, and the caper.sqlite3 it wrote into the image
#   would be hidden by the bind mount anyway.
set -euo pipefail

source /opt/venv/bin/activate
cd /srv/caper
mkdir -p /srv/logs

# Refuse anything but the compose mongodb service, so a stray DB_URI_SECRET can
# never point a local container at a shared database.
case "${DB_URI_SECRET:-}" in
    mongodb://mongodb:27017*) ;;
    *) echo "compose-dev-start: DB_URI_SECRET is not the compose mongodb service; refusing to start" >&2
       exit 1 ;;
esac

# Creates or updates caper/caper.sqlite3 in the checkout (gitignored).
python manage.py migrate --run-syncdb --noinput
# The other two build-time steps are skipped. makemigrations only writes
# Mezzanine's AutoField-to-BigAutoField migrations into /opt/venv, which this
# user cannot write and SQLite does not need. collectstatic is not needed with
# S3_STATIC_FILES off: STATIC_ROOT is then caper/static itself, which is
# committed and served from there (caper/caper/urls.py).

exec gunicorn caper.wsgi:application \
    --config /srv/gunicorn_config.py \
    --log-file /srv/logs/gunicorn.log
