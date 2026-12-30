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

# ---- the scan reads permit files into the table and onto the shipment --------
from bot_kalung.services import doc_checks
from bot_kalung.services.permits import _PERMIT_FILE

check("permit file names", all(_PERMIT_FILE.search(n) for n in
      ["PERMIT-NIT 2027.pdf", "IP-ABC.pdf", "Scan IP.pdf", "permit.pdf"])
      and not any(_PERMIT_FILE.search(n) for n in ["SHIPPING.pdf", "PERMIT-x.xlsx", "ZIP.pdf"]))

with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    folder = Path(tmp) / "12.NIT12"
    folder.mkdir()
    (folder / "PERMIT-ABC.pdf").write_bytes(b"pdf")
    (folder / "SI NIT12.pdf").write_bytes(b"pdf")
    db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at) "
               "VALUES ('s1', 'NIT', 12, 'active', '2026-12-01')")
    shipment = lambda: db.query_one("SELECT * FROM shipments WHERE id='s1'")
    reply = {"shipper": "PT. Nusa Indah", "consignee": "ABC Trading Co.",
             "valid_from": "2026-03-01", "valid_until": "2027-01-20"}
    asked = []
    ask = lambda pdf: asked.append(pdf) or dict(reply)

    doc_checks.new_scan()
    lines = permits.sync_folder(db, shipment(), folder, read=ask)
    check("only the permit file is read", len(asked) == 1)
    check("end date on the shipment", shipment()["permit_until"] == "2027-01-20")
    row = db.query_one("SELECT * FROM import_permits")
    check("row added, names tidied", row and (row["shipper"], row["consignee"], row["valid_until"])
          == ("PT NUSA INDAH", "ABC TRADING CO", "2027-01-20") and len(lines) == 1)
    check("cached: no second read, no report", permits.sync_folder(db, shipment(), folder, read=ask)
          == [] and len(asked) == 1)

    # an older permit in another folder doesn't roll the row back
    old = Path(tmp) / "3.NIT3"
    old.mkdir()
    (old / "IP-ABC.pdf").write_bytes(b"old")
    reply.update(valid_from="2025-03-01", valid_until="2026-02-20")
    check("older file leaves the row", permits.sync_folder(db, shipment(), old, read=ask) == []
          and db.query_one("SELECT valid_until FROM import_permits")["valid_until"] == "2027-01-20")

    # a renewed permit file replaces it
    (folder / "PERMIT-ABC 2027.pdf").write_bytes(b"new")
    reply.update(valid_from="2027-01-01", valid_until="2028-01-01")
    lines = permits.sync_folder(db, shipment(), folder, read=ask)
    check("renewal updates row and shipment", len(lines) == 1
          and db.query_one("SELECT valid_until FROM import_permits")["valid_until"] == "2028-01-01"
          and shipment()["permit_until"] == "2028-01-01")

sys.exit(1 if failures else 0)
