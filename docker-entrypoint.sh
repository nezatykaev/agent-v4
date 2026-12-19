#!/bin/sh
set -eu

cd /app
python -m alembic -c /app/alembic.ini upgrade head
exec uvicorn visual_driver.web_panel:app --host 0.0.0.0 --port 8080 --no-access-log
