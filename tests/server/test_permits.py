"""Import permit reminders: a month ahead, at 09:00 WIB, once per permit date."""

import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ (for sandbox)

import sandbox  # noqa: F401 - keeps the real bootstrap pointer untouched

from bot_kalung.core.db import Database, db_path_for
from bot_kalung.core.settings import Settings
from bot_kalung.services import ntfy, permits

failures = []


def check(label, cond):
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        failures.append(label)


pushed = []
ntfy.publish = lambda settings, title, body, kind=None: pushed.append(title) or True

with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    settings = Settings(db)
    for shipper, consignee, until in [("NIT", "A", "2027-01-30"),   # exactly a month on
                                      ("NIT", "B", "2027-01-31"),   # a day too far
                                      ("AMJ", "C", "2026-12-20")]:  # already expired
        db.execute("INSERT INTO import_permits (shipper, consignee, valid_from, valid_until) "
                   "VALUES (?,?,?,?)", (shipper, consignee, "2026-01-01", until))

    early = datetime(2026, 12, 30, 1, 59, tzinfo=timezone.utc)      # 08:59 WIB
    check("nothing before 09:00 WIB", permits.maybe_send(db, settings, early) == 0)
    nine = datetime(2026, 12, 30, 2, 0, tzinfo=timezone.utc)        # 09:00 WIB
    check("two due at 09:00", permits.maybe_send(db, settings, nine) == 2)
    check("expired one says so", any("C sudah habis" in t for t in pushed))
    check("days left shown", any("A habis 30/01/2027 (31 hari lagi)" in t for t in pushed))
    check("in the app too", len(db.query("SELECT 1 FROM notifications WHERE kind='permit'")) == 2)
    check("once a day", permits.maybe_send(db, settings, nine) == 0)

    next_day = datetime(2026, 12, 31, 3, 0, tzinfo=timezone.utc)
    check("B due next day, A not repeated", permits.maybe_send(db, settings, next_day) == 1)
    db.execute("UPDATE import_permits SET valid_until='2027-02-05' WHERE consignee='C'")
    check("renewed C is quiet until its month", permits.maybe_send(
        db, settings, datetime(2027, 1, 1, 3, 0, tzinfo=timezone.utc)) == 0)
    check("renewed C reminded again a month before", permits.maybe_send(
        db, settings, datetime(2027, 1, 5, 3, 0, tzinfo=timezone.utc)) == 1)

sys.exit(1 if failures else 0)
