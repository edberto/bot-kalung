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
from bot_kalung.services.permits import _PERMIT_PDF

check("permit PDF names", all(_PERMIT_PDF.search(n) for n in
      ["PERMIT-NIT 2027.pdf", "IP-KHI-14AB68_2026.pdf", "Scan IP.pdf"])
      and not any(_PERMIT_PDF.search(n) for n in ["SHIPPING.pdf", "PERMIT-x.xlsx", "ZIP.pdf"]))

with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    folder = Path(tmp) / "12.TTJ12"
    folder.mkdir()
    (folder / "IP-KHI-1.pdf").write_bytes(b"pdf:shaheen-old")
    (folder / "SI TTJ12.pdf").write_bytes(b"pdf:si")              # not read
    db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at) "
               "VALUES ('s1', 'TTJ', 12, 'active', '2026-12-01')")
    shipment = lambda: db.query_one("SELECT * FROM shipments WHERE id='s1'")
    files = {   # what each file says
        b"pdf:shaheen-old": {"is_permit": True, "consignee": "Shaheen enterprises", "shipper": "CV. TASHA TRADING JAYA",
                             "valid_from": "2026-01-06", "valid_until": "2027-01-06"},
        b"pdf:shaheen-new": {"is_permit": True, "consignee": "Shaheen Enterprises.", "shipper": "CV TASHA TRADING JAYA",
                             "valid_from": "2026-12-05", "valid_until": "2027-06-05"},
        b"png:green": {"is_permit": True, "consignee": "GREENCOIL INDUSTRIES INC", "shipper": None,
                       "valid_from": "2026-12-29", "valid_until": "2027-12-29"},
        b"png:photo": {"is_permit": False, "consignee": None, "valid_from": None, "valid_until": None},
    }
    parsed, asked = [], []
    read = lambda data: parsed.append(data) or (files[data] if data.startswith(b"pdf") else None)
    ask = lambda data, image: asked.append(data) or files[data]
    sync = lambda: permits.sync_folder(db, shipment(), folder, "Tasha Folder", read=read, ask=ask)

    doc_checks.new_scan()
    lines = sync()
    check("only the permit PDF is read, as text", parsed == [b"pdf:shaheen-old"] and asked == [])
    check("its end date and consignee on the shipment",
          (shipment()["permit_until"], shipment()["permit_consignee"]) == ("2027-01-06", "SHAHEEN ENTERPRISES"))
    row = db.query_one("SELECT * FROM import_permits")
    check("row added under the exporter the permit names", row and (row["shipper"], row["consignee"],
          row["valid_until"]) == ("CV TASHA TRADING JAYA", "SHAHEEN ENTERPRISES", "2027-01-06")
          and len(lines) == 1)
    check("cached: no second read, no report", sync() == [] and len(parsed) == 1)

    # the renewal lands next to the old one: the newest per consignee counts
    (folder / "IP-KHI-2.pdf").write_bytes(b"pdf:shaheen-new")
    lines = sync()
    check("renewal updates row and shipment", len(lines) == 1
          and db.query_one("SELECT valid_until FROM import_permits")["valid_until"] == "2027-06-05"
          and shipment()["permit_until"] == "2027-06-05")

    # CKJ-style: an image permit for a second consignee, and a photo that isn't one
    (folder / "Green 2027.png").write_bytes(b"png:green")
    (folder / "foto.jpg").write_bytes(b"png:photo")
    lines = sync()
    check("images go to Claude", sorted(asked) == [b"png:green", b"png:photo"])
    check("second consignee gets its own row, shipper = exporter folder when unnamed",
          db.query_one("SELECT shipper FROM import_permits WHERE consignee='GREENCOIL INDUSTRIES INC'")
          ["shipper"] == "TASHA FOLDER" and len(db.query("SELECT 1 FROM import_permits")) == 2 and len(lines) == 1)
    check("shipment shows the soonest-ending consignee",
          (shipment()["permit_until"], shipment()["permit_consignee"]) == ("2027-06-05", "SHAHEEN ENTERPRISES"))
    check("the non-permit image is read once", sync() == [] and len(asked) == 2)

    # an older copied permit in another folder doesn't roll the row back
    old = Path(tmp) / "3.TTJ3"
    old.mkdir()
    (old / "IP-KHI-1.pdf").write_bytes(b"pdf:shaheen-old")
    check("older file leaves the row", permits.sync_folder(db, shipment(), old, read=read, ask=ask) == []
          and db.query_one("SELECT valid_until FROM import_permits WHERE consignee='SHAHEEN ENTERPRISES'")
          ["valid_until"] == "2027-06-05")

# ---- a permit file replaced in the folder -----------------------------------
with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    folder = Path(tmp) / "1.CKJ1"
    folder.mkdir()
    db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at) "
               "VALUES ('c1', 'CKJ', 1, 'active', '2026-12-01')")
    shipment = lambda: db.query_one("SELECT * FROM shipments WHERE id='c1'")
    says = {"is_permit": True, "consignee": "PHIL CO", "shipper": None,
            "valid_from": "2026-01-01", "valid_until": "2027-01-10"}
    ask = lambda data, image: dict(says)
    img = folder / "PHIL 2027.png"
    img.write_bytes(b"v1")
    doc_checks.new_scan()
    permits.sync_folder(db, shipment(), folder, "CKJ", ask=ask)
    check("image permit, shipper from the exporter folder",
          tuple(db.query_one("SELECT shipper, valid_until FROM import_permits")) == ("CKJ", "2027-01-10"))
    # overwritten in place (same file, new content): its modified time changes -> read again
    import os, time
    says.update(valid_from="2027-01-01", valid_until="2028-01-10")
    img.write_bytes(b"v2")
    os.utime(img, (time.time() + 5, time.time() + 5))
    permits.sync_folder(db, shipment(), folder, "CKJ", ask=ask)
    check("overwritten permit is re-read: row and label follow",
          db.query_one("SELECT valid_until FROM import_permits")["valid_until"] == "2028-01-10"
          and shipment()["permit_until"] == "2028-01-10")
    # deleted and replaced by a new file: the label follows what's in the folder now
    img.unlink()
    (folder / "PHIL 2028.png").write_bytes(b"v3")
    says.update(valid_until="2028-02-01")
    permits.sync_folder(db, shipment(), folder, "CKJ", ask=ask)
    check("replacement file is read", shipment()["permit_until"] == "2028-02-01")

sys.exit(1 if failures else 0)
