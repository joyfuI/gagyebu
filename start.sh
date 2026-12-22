#!/bin/bash
set -eu

python manage.py migrate --noinput
python manage.py collectstatic --noinput --clear

python -m config.backup --schedule &
scheduler=$!
uvicorn config.asgi:application --host 0.0.0.0 --port 8000 --no-access-log --lifespan off &
web=$!

# 한 프로세스가 종료되면 다른 쪽도 정리하고 컨테이너의 재시작 정책을 따른다.
stop_services() {
    kill -TERM "$scheduler" "$web" 2>/dev/null || true
    wait
}
trap stop_services EXIT
trap 'exit 0' TERM INT
wait -n
