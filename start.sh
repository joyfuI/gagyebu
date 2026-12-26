#!/bin/bash
set -eu

echo "가계부 실행 UID=$(id -u) GID=$(id -g)"
for path in "$(dirname "$DJANGO_DB_PATH")" "$DJANGO_DB_PATH" /app/backups; do
    if [[ -e $path && ( ! -r $path || ! -w $path || ( -d $path && ! -x $path ) ) ]]; then
        echo "$path 읽기·쓰기 권한이 없습니다. PUID, PGID와 마운트 권한을 확인하세요." >&2
        # 백업 폴더만 문제인 경우 기존 스케줄러가 계속 재시도한다.
        [[ $path == /app/backups ]] || exit 1
    fi
done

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
