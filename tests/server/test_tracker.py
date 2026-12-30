"""The scan coordinator: imports shipments, populates fields, records the
registry, and rescans as a delta. Excel and PDF reads are injected, so this runs
with no COM and no real files beyond the folder tree.
"""

import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ (for sandbox)

import sandbox  # noqa: F401 - keeps the real bootstrap pointer untouched

from bot_kalung.core.db import Database, db_path_for
from bot_kalung.services import excel, tracker
from bot_kalung.services.shipments import Shipments

failures = []


def check(label, cond):
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        failures.append(label)


def make_shipment(parent: Path, folder_name: str, code_seq: str):
    folder = parent / folder_name
    folder.mkdir(parents=True)
    (folder / f"{code_seq}-Karachi-VGM,SI,Inv,PL.xlsx").write_text("x", encoding="utf-8")
    return folder


def mark_done(folder: Path) -> None:
    """Put an export document in the send folder so the shipment reads as done."""
    dok = folder / "Dok kirim"
    dok.mkdir(exist_ok=True)
    (dok / "NIT-Karachi-INV.pdf").write_text("x", encoding="utf-8")


def fake_fields(folder):
    """Stand-in for the Excel read — the same shape read_shipment_fields returns."""
    f = excel.ShipmentFields()
    f.destination_port = "Karachi"
    f.destination_country = "Pakistan"
    f.etd = date(2026, 1, 27)
    f.vessel_name = "INTEGRA"
    f.voyage = "162E"
    f.booking_number = "2318229000" if folder.name == "1.k" else f"BK-{folder.parent.parent.name}-{folder.name}"
    f.container_quantity = 5
    f.container_size_short = "40'HC"
    f.containers = ["TRHU5986693"]
    return f


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "Drive"

    amj = root / "AMJ" / "2026"
    amj1 = make_shipment(amj, "1.5x40-karachi", "AMJ01")
    make_shipment(amj, "2.5x40-karachi", "AMJ02")
    make_shipment(amj, "3.5x40-karachi", "AMJ03")
    mark_done(amj1)                              # AMJ1 has its export docs -> done
    make_shipment(root / "NMEHMOOD & CV.Hassan" / "2026", "1.k", "NIT01")

    db = Database(db_path_for(root))
    db.initialize()
    shipments = Shipments(db)

    result = tracker.run_scan(db, root, year=2026, read_fields=fake_fields)

    imported = set(result.imported)
    check("imports the in-run, not-done shipments",
          {"AMJ2", "AMJ3", "NIT1"} <= imported)
    check("does not import the done shipment", "AMJ1" not in imported)
    check("records the done shipment as completed", "AMJ1" in result.completed)

    active = db.query("SELECT * FROM shipments ORDER BY exporter_code, sequence_number")
    labels = {f"{r['exporter_code']}{r['sequence_number']}" for r in active}
    check("three shipments exist in the database", labels == {"AMJ2", "AMJ3", "NIT1"})

    amj2 = db.query_one(
        "SELECT * FROM shipments WHERE exporter_code='AMJ' AND sequence_number=2")
    check("destination was read onto the row", amj2["destination_port"] == "Karachi")
    check("ETD was read onto the row", amj2["etd_belawan"] == "2026-01-27")
    check("vessel + voyage were read onto the row",
          amj2["vessel_name"] == "INTEGRA" and amj2["voyage"] == "162E")
    check("container party size was read", amj2["container_quantity"] == 5)
    check("Pakistan flags quarantine required", amj2["quarantine_required"] == 1)
    check("folder_path points at the scanned folder",
          amj2["folder_path"].endswith("2.5x40-karachi"))

    # Scanned shipments do not seed the old A1..E6 workflow steps.
    steps = db.query("SELECT * FROM workflow_steps WHERE shipment_id=?",
                     (amj2["id"],))
    check("no legacy workflow steps are seeded", len(steps) == 0)

    # ...they seed action items instead (fake_fields -> Pakistan, so the
    # quarantine trio is present).
    item_codes = {r["code"] for r in db.query(
        "SELECT code FROM action_items WHERE shipment_id=?", (amj2["id"],))}
    check("import seeds action items",
          {"si_vgm", "fumi", "phyto", "coo", "bl"} <= item_codes
          and "dok_kirim" not in item_codes)

    # Registry holds every handled (code, seq): imported + done.
    keys = {(r["exporter_code"], r["sequence_number"])
            for r in db.query("SELECT exporter_code, sequence_number FROM scanned_shipments")}
    check("registry records imported and done alike",
          {("AMJ", 1), ("AMJ", 2), ("AMJ", 3), ("NIT", 1)} <= keys)

    # ---- vessel auto-link (Phase 3) --------------------------------------
    from bot_kalung.services.vessel_monitor import MonitoredVessels
    integra = [r for r in MonitoredVessels(db).all()
               if r["vessel_name"] == "INTEGRA"]
    voyages = {r["voyage"] for r in integra}
    check("import auto-adds the shipment's vessel to Monitor Kapal",
          "162E" in voyages)
    check("auto-add does NOT fill a window (auto-window off by default)",
          "163E" not in voyages and "164E" not in voyages)
    check("the vessel voyage is added once, not per shipment",
          sum(1 for r in integra if r["voyage"] == "162E") == 1)

    # display-time join: every active shipment on this voyage is matched.
    labels = {f"{m['exporter_code']}{m['sequence_number']}"
              for m in shipments.for_voyage("INTEGRA", "162E")}
    check("for_voyage joins active shipments to a voyage",
          {"AMJ2", "AMJ3", "NIT1"} <= labels)

    # containers populated from the VGM read (Phase 4)
    from bot_kalung.services.containers import Containers
    conts = Containers(db).for_shipment(amj2["id"])
    check("import populates the shipment's containers",
          any(c.container_no == "TRHU5986693" for c in conts))

    # ---- delta: a second scan imports nothing new -------------------------
    again = tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    check("a rescan imports nothing new", again.imported == [])
    check("a rescan does not duplicate rows",
          len(db.query("SELECT id FROM shipments")) == 3)

    # ---- a new in-sequence folder appears ---------------------------------
    make_shipment(amj, "4.5x40-karachi", "AMJ04")
    third = tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    check("a newly-added in-sequence folder is imported", third.imported == ["AMJ4"])

    # ---- a renamed folder must NOT duplicate the shipment ------------------
    # Rename AMJ2's folder and drop its registry row (simulating drift). The scan
    # re-discovers (AMJ,2); it must skip it — never create a duplicate and never
    # modify the existing shipment row.
    before = len(db.query("SELECT id FROM shipments"))
    (amj / "2.5x40-karachi").rename(amj / "2.5x40-karachi-Buyer-Renamed")
    db.execute("DELETE FROM scanned_shipments WHERE exporter_code='AMJ' "
               "AND sequence_number=2")
    rescan = tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    check("a renamed folder does not create a duplicate",
          rescan.imported == []
          and len(db.query("SELECT id FROM shipments")) == before)
    check("the re-discovered shipment is re-pointed at the current folder for its number",
          db.query_one("SELECT folder_path FROM shipments WHERE exporter_code='AMJ'"
                       " AND sequence_number=2")["folder_path"]
          .endswith("2.5x40-karachi-Buyer-Renamed"))
    check("the re-discovered key is re-registered so later scans skip it",
          ("AMJ", 2) in tracker.ScannedRegistry(db).registered_keys())

    # ---- vessel/voyage change detection -----------------------------------
    # NIT1 was imported on INTEGRA 162E. Its workbook now reports 163E; a rescan
    # must move it, re-point the Monitor Kapal link, and report the change.
    nit1 = db.query_one("SELECT * FROM shipments WHERE exporter_code='NIT' "
                        "AND sequence_number=1")

    def moved_fields(folder):
        f = fake_fields(folder)
        f.voyage = "163E"                       # same vessel, new voyage
        return f

    changed = tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                               reread_fields=moved_fields)
    nit1_after = db.query_one("SELECT * FROM shipments WHERE id=?", (nit1["id"],))
    check("a moved voyage is detected and updated on the row",
          nit1_after["voyage"] == "163E" and nit1_after["vessel_name"] == "INTEGRA")
    check("the change is listed in the scan report",
          any("NIT1" in c and "163E" in c for c in changed.vessel_changes))
    check("the new voyage is auto-monitored",
          any(r["vessel_name"] == "INTEGRA" and r["voyage"] == "163E"
              for r in MonitoredVessels(db).all()))

    steady = tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                              reread_fields=moved_fields)
    check("no change is reported once the row already matches",
          steady.vessel_changes == [])

    def blank_fields(folder):
        return excel.ShipmentFields()           # unreadable (e.g. .xls): no vessel

    tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                     reread_fields=blank_fields)
    nit1_blank = db.query_one("SELECT * FROM shipments WHERE id=?", (nit1["id"],))
    check("an unreadable workbook never blanks the stored vessel/voyage",
          nit1_blank["vessel_name"] == "INTEGRA" and nit1_blank["voyage"] == "163E")
    check("an unreadable workbook never blanks destination/booking/party",
          nit1_blank["destination_port"] == "Karachi"
          and nit1_blank["booking_number"] == "2318229000"
          and nit1_blank["container_quantity"] == 5)

    def vessel_only(name):
        def read(folder):
            f = fake_fields(folder)
            f.vessel_name, f.voyage = name, None    # a vessel, no voyage in the cell
            return f
        return read

    tracker.run_scan(db, root, year=2026, read_fields=fake_fields, reread_fields=vessel_only("Integra"))
    same = db.query_one("SELECT * FROM shipments WHERE id=?", (nit1["id"],))
    check("same vessel, no voyage in the workbook -> the stored voyage is kept",
          (same["vessel_name"], same["voyage"]) == ("INTEGRA", "163E"))
    moved = tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                             reread_fields=vessel_only("HUA XIN 678"))
    other = db.query_one("SELECT * FROM shipments WHERE id=?", (nit1["id"],))
    check("a different vessel with no voyage -> vessel updated, the old voyage cleared",
          (other["vessel_name"], other["voyage"]) == ("HUA XIN 678", None)
          and any("voyage belum ada" in c for c in moved.vessel_changes))

    # ---- header fields follow the workbook (NIT20: imported from the wrong
    # folder, later re-pointed — destination/booking must not stay stale) ----
    def corrected_fields(folder):
        f = moved_fields(folder)
        f.destination_port, f.destination_country = "Kattupalli", "India"
        f.booking_number = "MESG09660500"
        f.container_quantity, f.container_size_short = 4, "40'HC"
        return f

    fixed = tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                             reread_fields=corrected_fields)
    nit1_fixed = db.query_one("SELECT * FROM shipments WHERE id=?", (nit1["id"],))
    check("a changed destination is refreshed from the workbook",
          (nit1_fixed["destination_port"], nit1_fixed["destination_country"])
          == ("Kattupalli", "India"))
    check("quarantine is recomputed for the new country",
          nit1_fixed["quarantine_required"] == 0)
    check("a changed booking number is refreshed",
          nit1_fixed["booking_number"] == "MESG09660500")
    check("a changed party is refreshed",
          nit1_fixed["container_quantity"] == 4)
    check("the refresh is noted in the scan report",
          any("NIT1" in r and "tujuan" in r and "booking" in r for r in fixed.report))


# ---- mtime gating: the re-read skips unchanged workbooks -------------------
with tempfile.TemporaryDirectory() as tmp:
    import os as _os
    import time as _time

    root = Path(tmp) / "Drive"
    make_shipment(root / "NMEHMOOD & CV.Hassan" / "2026", "1.k", "NIT01")
    db = Database(db_path_for(root))
    db.initialize()

    reads: list[str] = []

    def counting(folder):
        reads.append(folder)
        return excel.ShipmentFields()          # no vessel: a read, not a change

    cache: dict = {}
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                     reread_fields=counting, mtime_cache=cache)   # imports NIT1
    reads.clear()
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                     reread_fields=counting, mtime_cache=cache)
    check("an existing shipment's workbook is re-read once", len(reads) == 1)
    reads.clear()
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                     reread_fields=counting, mtime_cache=cache)
    check("an unchanged workbook is skipped on the next scan", reads == [])

    wb = next((root / "NMEHMOOD & CV.Hassan" / "2026" / "1.k").glob("*.xlsx"))
    _os.utime(wb, (_time.time() + 100, _time.time() + 100))
    reads.clear()
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields,
                     reread_fields=counting, mtime_cache=cache)
    check("a modified workbook is re-read again", len(reads) == 1)


# ---- dedupe: a folder re-coded to a new (code, seq) drops the stale twin -----
# The NIT20 -> INDO1 class: a folder is renamed/re-coded to a new number and
# re-imported, but the old shipment still sits on the same folder_path. Once the
# folder's live identity is known, the stale twin must go — the real one stays.
with tempfile.TemporaryDirectory() as tmp:
    from bot_kalung.core.db import new_id as _new_id

    root = Path(tmp) / "Drive"
    folder = make_shipment(root / "NMEHMOOD & CV.Hassan" / "2026", "2.k", "NIT02")
    db = Database(db_path_for(root))
    db.initialize()

    tracker.run_scan(db, root, year=2026, read_fields=fake_fields)   # imports NIT2
    nit2 = db.query_one("SELECT * FROM shipments WHERE exporter_code='NIT' "
                        "AND sequence_number=2")

    # The folder's earlier life as NIT20: a stale active shipment never cleaned
    # up when the folder was re-coded, still pinned to the SAME folder_path.
    stale_id = _new_id()
    db.execute(
        "INSERT INTO shipments (id, exporter_code, sequence_number, status, "
        "folder_path, created_at) VALUES (?,?,?, 'active', ?, '2026-01-01')",
        (stale_id, "NIT", 20, nit2["folder_path"]))

    result = tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    check("the stale twin on the re-coded folder is removed",
          db.query_one("SELECT * FROM shipments WHERE id=?", (stale_id,)) is None)
    check("the shipment matching the folder's live identity is kept",
          db.query_one("SELECT * FROM shipments WHERE id=?", (nit2["id"],)) is not None)
    check("the dedupe is noted in the scan report",
          any("NIT20" in r and "duplikat" in r for r in result.report))

    # Safety: two twins on a folder NOT discovered this scan are BOTH left alone
    # — a transient discovery miss must never guess which to delete.
    ghost = root / "ghost-folder"
    ghost.mkdir()
    a, b = _new_id(), _new_id()
    for sid, seq in ((a, 1), (b, 2)):
        db.execute(
            "INSERT INTO shipments (id, exporter_code, sequence_number, status, "
            "folder_path, created_at) VALUES (?,?,?, 'active', ?, '2026-01-01')",
            (sid, "ZZ", seq, str(ghost)))
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    check("twins on an undiscovered folder are both left in place",
          db.query_one("SELECT * FROM shipments WHERE id=?", (a,)) is not None
          and db.query_one("SELECT * FROM shipments WHERE id=?", (b,)) is not None)


# ---- a pending folder with a copied workbook (same DO) waits for its own DO (MFK03)
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "Drive"
    mfk = root / "MFK" / "2026"
    make_shipment(mfk, "2.prev", "MFK02")
    make_shipment(mfk, "3.next", "MFK03")
    db = Database(db_path_for(root))
    db.initialize()
    own_do = {"2.prev": "WHL-1", "3.next": "WHL-1"}

    def copied(folder):
        f = fake_fields(folder)
        f.booking_number = own_do[folder.name]
        return f

    first = tracker.run_scan(db, root, year=2026, read_fields=copied)
    check("a folder whose DO copies another shipment's is not imported",
          first.imported == ["MFK2"] and any("MFK3" in r and "menunggu" in r for r in first.report))
    own_do["3.next"] = "CUL-265"
    check("...and is imported once it has its own DO",
          tracker.run_scan(db, root, year=2026, read_fields=copied).imported == ["MFK3"])


# ---- a deleted shipment's registry entry blocks only its own folder (AMJ37/38)
with tempfile.TemporaryDirectory() as tmp:
    import shutil

    root = Path(tmp) / "Drive"
    amj = root / "AMJ" / "2026"
    make_shipment(amj, "1.a", "AMJ01")
    old2 = make_shipment(amj, "2.old", "AMJ02")
    db = Database(db_path_for(root))
    db.initialize()
    sh = Shipments(db)
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    sh.delete(db.query_one("SELECT id FROM shipments WHERE sequence_number=2")["id"])
    db.execute("UPDATE scanned_shipments SET shipment_id=NULL WHERE sequence_number=2")  # FK SET NULL
    check("a shipment deleted by hand stays gone while its folder is unchanged",
          tracker.run_scan(db, root, year=2026, read_fields=fake_fields).imported == [])
    shutil.rmtree(old2)
    make_shipment(amj, "2.new", "AMJ02")          # folders renumbered: a new folder is now 2
    check("a different folder renumbered into the slot is imported",
          tracker.run_scan(db, root, year=2026, read_fields=fake_fields).imported == ["AMJ2"])


# ---- a shipment imported under a temporary workbook code takes the folder's code
with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    sh = Shipments(db)
    db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at, folder_path) "
               "VALUES ('x35', 'AAAAAMJ', 35, 'active', '2026-11-13', 'drive:F35')")
    db.execute("INSERT INTO scanned_shipments (id, exporter_code, sequence_number, folder_path, done, "
               "shipment_id, imported_at) VALUES ('r1', 'AAAAAMJ', 35, 'drive:F35', 0, 'x35', '2026-11-13')")
    db.execute("INSERT INTO scanned_shipments (id, exporter_code, sequence_number, folder_path, done, "
               "shipment_id, imported_at) VALUES ('r2', 'AMJ', 35, 'drive:OLD', 0, NULL, '2026-10-01')")

    class _C:
        def __init__(self, ref): self.folder = type("N", (), {"ref": ref})()
    res = tracker.ScanApplyResult(report=[])
    tracker._recode_from_folder(sh, {("AMJ", 35): _C("drive:F35")}, res)
    row = db.query_one("SELECT exporter_code, sequence_number FROM shipments WHERE id='x35'")
    regs = {(r["exporter_code"], r["shipment_id"]) for r in db.query("SELECT * FROM scanned_shipments")}
    check("AAAAAMJ35 whose folder's workbook is now AMJ35 becomes AMJ35 (a deleted AMJ35's leftover "
          "registry entry doesn't block it)",
          (row["exporter_code"], row["sequence_number"]) == ("AMJ", 35) and regs == {("AMJ", "x35")}
          and any("AAAAAMJ35" in r and "AMJ35" in r for r in res.report))

# ---- registry: a recent "done" verdict without an import is re-checked (NIT22)
with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    reg = tracker.ScannedRegistry(db)
    from datetime import datetime as _dt, timedelta as _td
    recent = (_dt.now() - _td(days=5)).isoformat(timespec="seconds")
    old = (_dt.now() - _td(days=90)).isoformat(timespec="seconds")
    for sid in ("s21", "s22"):
        db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at) "
                   "VALUES (?, 'NIT', ?, 'active', '2026-10-01')", (sid, int(sid[1:])))
    for seq, done, sid, at in ((22, 1, None, recent), (12, 1, None, old), (21, 0, "s21", recent)):
        db.execute("INSERT INTO scanned_shipments (id, exporter_code, sequence_number, folder_path, "
                   "done, shipment_id, imported_at) VALUES (?, 'NIT', ?, 'f', ?, ?, ?)",
                   (f"r{seq}", seq, done, sid, at))
    check("a folder judged done without import in the last 30 days is re-checked; older ones aren't",
          reg.registered_keys() == {("NIT", 12), ("NIT", 21)})
    reg.record("NIT", 22, "f", done=True)
    check("re-recording a still-done folder keeps its first date (the re-check window ages out)",
          db.query_one("SELECT imported_at FROM scanned_shipments WHERE sequence_number=22")["imported_at"]
          == recent)
    reg.record("NIT", 22, "f", done=False, shipment_id="s22")
    row = db.query_one("SELECT done, shipment_id FROM scanned_shipments WHERE sequence_number=22")
    check("importing it updates the registry row (no duplicate on the next scan)",
          (row["done"], row["shipment_id"]) == (0, "s22") and ("NIT", 22) in reg.registered_keys())

# ---- next year's folders: CKJ 2026 ran 23-32, CKJ 2027 restarts at 1 ----------
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp) / "Drive"
    make_shipment(root / "CKJ" / "2026", "1.old", "CKJ01")        # 2026 CKJ1: completed
    c26 = make_shipment(root / "CKJ" / "2026", "2.live", "CKJ02")  # 2026 CKJ2: still active
    c27a = make_shipment(root / "CKJ" / "2027", "1.new", "CKJ01")
    make_shipment(root / "CKJ" / "2027", "2.new", "CKJ02")
    make_shipment(root / "AMJ" / "2025", "1.ancient", "AMJ01")     # AMJ has no 2027 folder yet
    make_shipment(root / "AMJ" / "2026", "1.k", "AMJ01")
    db = Database(db_path_for(root))
    db.initialize()
    tracker.run_scan(db, root, year=2026, read_fields=fake_fields)
    db.execute("UPDATE shipments SET status='completed' WHERE exporter_code='CKJ' AND sequence_number=1")
    two = tracker.run_scan(db, root, year=[2026, 2027], read_fields=fake_fields)
    rows = db.query("SELECT exporter_code, sequence_number, series_year, status, folder_path "
                    "FROM shipments ORDER BY exporter_code, sequence_number, series_year")
    ckj1_27 = [r for r in rows if (r["exporter_code"], r["sequence_number"], r["series_year"]) == ("CKJ", 1, 2027)]
    check("2027's CKJ1 is imported although 2026's CKJ1 (completed) had the number",
          len(ckj1_27) == 1 and ckj1_27[0]["folder_path"] == str(c27a))
    check("2027's CKJ2 waits while 2026's CKJ2 is still active",
          not any(r["series_year"] == 2027 and r["sequence_number"] == 2 for r in rows))
    check("...and the active 2026 CKJ2 keeps its own folder",
          db.query_one("SELECT folder_path FROM shipments WHERE exporter_code='CKJ' AND sequence_number=2"
                       " AND status='active'")["folder_path"] == str(c26))
    from bot_kalung.services import drive as _drive
    check("an exporter with no 2027 folder: its 2025/2026 folders are not scanned as 2027",
          [x.label for x in _drive.discover_series(root, 2027)] == ["CKJ / 2027"])
    db.execute("UPDATE shipments SET status='completed' WHERE exporter_code='CKJ' AND sequence_number=2")
    tracker.run_scan(db, root, year=[2026, 2027], read_fields=fake_fields)
    check("once 2026's CKJ2 is completed, 2027's CKJ2 comes in",
          db.query_one("SELECT 1 FROM shipments WHERE exporter_code='CKJ' AND sequence_number=2 "
                       "AND series_year=2027") is not None)

# ABG keeps its own document count: folder "1.1x40-…" holds ABG05, mailed as "ABG05"
with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    db.execute("INSERT INTO shipments (id, exporter_code, sequence_number, status, created_at) "
               "VALUES ('abg', 'ABG', 1, 'active', '2026-12-09')")
    f = excel.ShipmentFields()
    f.workbook, f.doc_numbers = "ABG05-Karachi-VGM,SI,INV,PL.xlsx", {}
    tracker._store_si_checks(db, "abg", "ABG", f, 1, "1.1x40-karachi-integra196E")
    check("ABG's document number comes from its workbook (ABG05), not the folder (1)",
          db.query_one("SELECT doc_seq FROM shipments WHERE id='abg'")["doc_seq"] == 5)
    from bot_kalung.services import mail_inbox
    check("...so 'Re: ABG05-1x40' finds it", (mail_inbox.match_shipment(db, "Re: ABG05-1x40")[0] or {})["id"] == "abg")

print()
if failures:
    print(f"{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("Tracker OK - all checks passed.")
