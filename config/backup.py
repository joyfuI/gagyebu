"""SQLite 온라인 백업. Django 설정이나 비밀키가 필요 없다."""

import argparse
import logging
import os
import signal
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from zoneinfo import ZoneInfo

SEOUL = ZoneInfo("Asia/Seoul")


@dataclass(frozen=True)
class BackupPolicy:
    at: time = time(3)
    daily: int = 7
    weekly: int = 4
    monthly: int = 12

    @classmethod
    def from_env(cls):
        value = os.environ.get("BACKUP_TIME", cls.at.strftime("%H:%M"))
        at = time.fromisoformat(value)
        if at.strftime("%H:%M") != value:
            raise ValueError("BACKUP_TIME은 HH:MM 형식으로 입력하세요.")
        policy = cls(
            at=at,
            daily=int(os.environ.get("BACKUP_KEEP_DAILY", cls.daily)),
            weekly=int(os.environ.get("BACKUP_KEEP_WEEKLY", cls.weekly)),
            monthly=int(os.environ.get("BACKUP_KEEP_MONTHLY", cls.monthly)),
        )
        if policy.daily < 1 or policy.weekly < 0 or policy.monthly < 0:
            raise ValueError("일간 보존 수는 1 이상, 주간·월간 보존 수는 0 이상이어야 합니다.")
        return policy

    def next_run(self, now: datetime) -> datetime:
        scheduled = datetime.combine(now.date(), self.at, SEOUL)
        return scheduled if scheduled > now else scheduled + timedelta(days=1)

    def expired(self, dates: Iterable[date], today: date) -> Iterator[date]:
        # 최신 날짜부터 살펴보면 각 주와 달에서 처음 만나는 사본이 가장 최근 사본이다.
        weeks = set()
        months = set()
        for day in sorted(dates, reverse=True):
            if day > today:
                continue
            age = (today - day).days
            week = (age + day.weekday()) // 7  # 해당 주 월요일부터 오늘까지 지난 주 수
            month = (today.year - day.year) * 12 + today.month - day.month
            if (
                age >= self.daily
                and (week >= self.weekly or week in weeks)
                and (month >= self.monthly or month in months)
            ):
                yield day
            weeks.add(week)
            months.add(month)


def _write_backup(database: Path, target: Path) -> None:
    uri = database.resolve().as_uri() + "?mode=ro"
    with TemporaryDirectory(dir=target.parent) as temporary:
        pending = Path(temporary) / target.name
        pending.touch(mode=0o600)
        with (
            closing(sqlite3.connect(uri, uri=True)) as source,
            closing(sqlite3.connect(pending)) as copy,
        ):
            if source.execute("PRAGMA page_count").fetchone()[0] == 0:
                raise sqlite3.DatabaseError("원본 DB가 비어 있습니다.")
            source.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise sqlite3.DatabaseError("백업 DB 무결성 검사에 실패했습니다.")
        # 검사에 통과한 뒤에만 기존 날짜의 사본을 원자적으로 교체한다.
        pending.replace(target)


def backup_database(
    database: Path,
    directory: Path,
    *,
    today: date | None = None,
    policy: BackupPolicy = BackupPolicy(),
    skip_existing: bool = False,
) -> Path:
    today = today or datetime.now(SEOUL).date()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"ledger-{today}.sqlite3"
    if skip_existing and target.is_file():
        return target
    _write_backup(database, target)
    logging.info("백업 완료 %s", target)
    snapshots = {}
    for path in directory.glob("ledger-????-??-??.sqlite3"):
        try:
            day = date.fromisoformat(path.stem.removeprefix("ledger-"))
        except ValueError:
            continue
        if path.name == f"ledger-{day}.sqlite3" and path.is_file() and not path.is_symlink():
            snapshots[day] = path
    for day in policy.expired(snapshots, today):
        snapshots[day].unlink(missing_ok=True)
    return target


def run_scheduler(database: Path, directory: Path, policy: BackupPolicy) -> None:
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    while not stop.is_set():
        try:
            backup_database(database, directory, policy=policy, skip_existing=True)
        except (OSError, sqlite3.Error):
            logging.exception("백업 작업 실패. 5분 후 다시 확인합니다.")
            stop.wait(300)
        else:
            now = datetime.now(SEOUL)
            stop.wait((policy.next_run(now) - now).total_seconds())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--schedule", action="store_true", help="시작 시와 매일 지정한 한국 시각에 자동 백업")
    directory = Path("backups")
    database = Path(os.environ.get("DJANGO_DB_PATH") or "db.sqlite3")
    policy = BackupPolicy.from_env()
    if parser.parse_args().schedule:
        logging.basicConfig(level=logging.INFO)
        run_scheduler(database, directory, policy)
    else:
        print(backup_database(database, directory, policy=policy))
