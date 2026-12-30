import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from runpy import run_module
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import Client, override_settings

from .backup import SEOUL, BackupPolicy, backup_database


class ProductionSettingsTests(TestCase):
    @override_settings(ALLOWED_HOSTS=["one.test", "two.test"])
    def test_mcp_resource_uses_verified_origin(self):
        path = "/.well-known/oauth-protected-resource/mcp"
        client = Client()
        for host in ("one.test", "two.test:8443"):
            data = client.get(path, secure=True, HTTP_HOST=host, HTTP_X_FORWARDED_HOST="other.test").json()
            self.assertEqual(data["resource"], f"https://{host}/mcp")
            self.assertEqual(data["authorization_servers"], [f"https://{host}"])
        with self.assertLogs("django.security.DisallowedHost", level="ERROR"):
            self.assertEqual(client.get(path, secure=True, HTTP_HOST="other.test").status_code, 400)

    def test_allowed_hosts(self):
        with patch.dict(os.environ, {"DJANGO_SECRET_KEY": "abcde12345" * 6}, clear=True):
            self.assertEqual(run_module("config.production")["ALLOWED_HOSTS"], ["*"])
            for value, expected in [
                ("", ["*"]), ("  ", ["*"]),
                ("one.test", ["one.test"]),
                (" one.test, , two.test ", ["one.test", "two.test"]),
            ]:
                with self.subTest(value=value):
                    os.environ["DJANGO_ALLOWED_HOSTS"] = value
                    self.assertEqual(run_module("config.production")["ALLOWED_HOSTS"], expected)
            for value in [",", "*", "one.test,*"]:
                with self.subTest(value=value), self.assertRaises(ImproperlyConfigured):
                    os.environ["DJANGO_ALLOWED_HOSTS"] = value
                    run_module("config.production")


class BackupPolicyTests(TestCase):
    def test_default_retention_across_year_boundary(self):
        today = date(2027, 1, 5)
        dates = {today - timedelta(days=i) for i in range(400)}
        retained = dates - set(BackupPolicy().expired(dates, today))
        daily = {today - timedelta(days=i) for i in range(7)}
        # 1월 3일과 12월 31일은 이미 일간 백업에 포함된다.
        weekly = {date(2026, 12, 27), date(2026, 12, 20)}
        monthly = {date(2026, month, 1) - timedelta(days=1) for month in range(3, 13)}
        self.assertEqual(retained, daily | weekly | monthly)

    def test_latest_available_day_per_period_and_future_dates(self):
        today = date(2026, 3, 2)  # 월요일
        days = [date(2026, 2, 5), date(2026, 2, 26), date(2026, 3, 1), today,
                date(2026, 3, 3)]
        policy = BackupPolicy(daily=1, weekly=2, monthly=2)
        self.assertEqual(list(policy.expired(days, today)), [date(2026, 2, 5)])

    def test_schedule_uses_korean_calendar_time(self):
        policy = BackupPolicy()
        scheduled = datetime(2026, 12, 31, 3, tzinfo=SEOUL)
        self.assertEqual(policy.next_run(scheduled - timedelta(seconds=1)), scheduled)
        self.assertEqual(policy.next_run(scheduled), datetime(2027, 1, 1, 3, tzinfo=SEOUL))

    def test_environment(self):
        settings = {
            "BACKUP_TIME": "23:40", "BACKUP_KEEP_DAILY": "3",
            "BACKUP_KEEP_WEEKLY": "0", "BACKUP_KEEP_MONTHLY": "0",
        }
        with patch.dict(os.environ, settings):
            self.assertEqual(BackupPolicy.from_env(), BackupPolicy(time(23, 40), 3, 0, 0))
            for name, value in [
                ("BACKUP_TIME", "25:00"), ("BACKUP_TIME", "0300"), ("BACKUP_KEEP_DAILY", "0"),
                ("BACKUP_KEEP_WEEKLY", "-1"), ("BACKUP_KEEP_MONTHLY", "bad"),
            ]:
                with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                    with self.assertRaises(ValueError):
                        BackupPolicy.from_env()


class BackupTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = self.root / "장부 #1.sqlite3"
        self.backups = self.root / "backups"
        self.backups.mkdir()

    def test_backup_while_open_contains_only_committed_data(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE entries (amount INTEGER)")
            db.execute("INSERT INTO entries VALUES (100)")
            db.commit()
            db.execute("INSERT INTO entries VALUES (200)")
            snapshot = backup_database(self.database, self.backups)
            db.commit()

        with closing(sqlite3.connect(snapshot)) as copy:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(copy.execute("SELECT amount FROM entries").fetchall(), [(100,)])
        self.assertEqual(list(self.backups.iterdir()), [snapshot])

    def test_missing_or_corrupt_database_leaves_no_backup(self):
        with self.assertRaises(sqlite3.OperationalError):
            backup_database(self.database, self.backups)
        self.assertFalse(self.database.exists())
        self.database.write_bytes(b"invalid database")
        with self.assertRaises(sqlite3.DatabaseError):
            backup_database(self.database, self.backups)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_one_snapshot_per_day_and_shared_retention(self):
        today = date(2026, 12, 14)
        policy = BackupPolicy(daily=1, weekly=0, monthly=0)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE entries (amount INTEGER)")
            snapshot = backup_database(self.database, self.backups, today=today, policy=policy)
            self.assertEqual(snapshot.name, "ledger-2026-12-14.sqlite3")
            db.execute("INSERT INTO entries VALUES (300)")
            db.commit()
        backup_database(self.database, self.backups, today=today, policy=policy, skip_existing=True)
        with closing(sqlite3.connect(snapshot)) as copy:
            self.assertEqual(copy.execute("SELECT count(*) FROM entries").fetchone(), (0,))
        refreshed = backup_database(self.database, self.backups, today=today, policy=policy)
        self.assertEqual(snapshot, refreshed)
        with closing(sqlite3.connect(refreshed)) as copy:
            self.assertEqual(copy.execute("SELECT amount FROM entries").fetchone(), (300,))
        tomorrow = today + timedelta(days=1)
        newer = backup_database(self.database, self.backups, today=tomorrow, policy=policy,
                                skip_existing=True)
        self.assertEqual(list(self.backups.iterdir()), [newer])

    def test_failed_refresh_preserves_today_and_expired_files(self):
        today = date(2026, 12, 14)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE entries (amount INTEGER)")
        snapshot = backup_database(self.database, self.backups, today=today)
        previous = snapshot.read_bytes()
        expired = self.backups / "ledger-2020-01-01.sqlite3"
        expired.write_bytes(previous)
        for content in [b"", b"invalid database"]:
            with self.subTest(content=content):
                self.database.write_bytes(content)
                with self.assertRaises(sqlite3.DatabaseError):
                    backup_database(self.database, self.backups, today=today)
                self.assertEqual(snapshot.read_bytes(), previous)
                self.assertEqual(expired.read_bytes(), previous)
                self.assertEqual(set(self.backups.iterdir()), {snapshot, expired})

    def test_cleanup_only_removes_valid_expired_snapshot_names(self):
        for name in ["ledger-2020-02-31.sqlite3", "other.sqlite3", "ledger-2020-01-01.sqlite3"]:
            (self.backups / name).touch()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE entries (amount INTEGER)")
        backup_database(self.database, self.backups, today=date(2026, 12, 14))
        self.assertEqual({p.name for p in self.backups.iterdir()}, {
            "ledger-2020-02-31.sqlite3", "other.sqlite3", "ledger-2026-12-14.sqlite3",
        })
