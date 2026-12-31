"""Gate-in screenshot: into the container's Foto subfolder (else loose in Foto/),
once per container, retried when it fails, and skipped by the photo check."""

import contextlib
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ (for sandbox)

import sandbox  # noqa: F401 - keeps the real bootstrap pointer untouched

from bot_kalung.core.db import Database, db_path_for
from bot_kalung.services import doc_checks, gate_in

failures = []


def check(label, cond):
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        failures.append(label)


class Node:
    def __init__(self, name, children=None, id=None):
        self.name, self.children, self.id = name, children, id or name

    def is_dir(self):
        return self.children is not None

    def iterdir(self):
        return self.children

    def __lt__(self, other):
        return self.name < other.name


class Drive:                                   # files().list / files().create
    def __init__(self):
        self.made, self.existing = [], []

    def files(self):
        return self

    def list(self, **kw):
        self._result = {"files": self.existing}
        return self

    def create(self, body, **kw):
        self.made.append((body["parents"][0], body["name"]))
        self._result = {"id": f"new{len(self.made)}"}
        return self

    def execute(self):
        return self._result


split = Node("AMJ40", [Node("Foto", [Node("1.TIDU5227478-galang", []), Node("2.ONEU1111111", [])])])
loose = Node("AMJ41", [Node("Foto", [Node("a.jpg")])])
bare = Node("AMJ42", [Node("Dok kirim", [])])
folders = {"drive:split": split, "drive:loose": loose, "drive:bare": bare}

shots, fail = [], set()


def fake_capture(page, no, site, vessel, voyage):
    shots.append((no, site, vessel))
    if no in fail:
        raise RuntimeError("portal down")
    return b"png"


gate_in.capture = fake_capture
pages = contextlib.nullcontext
now = datetime(2026, 12, 31, 4, 17, tzinfo=timezone.utc)      # 11:17 WIB

with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    ids = []
    for sid, folder, no, code in [("s1", "drive:split", "TIDU5227478", "51"),
                                  ("s2", "drive:loose", "MSKU2222222", "50"),
                                  ("s3", "drive:bare", "TGHU3333333", "51"),
                                  ("s1", "drive:split", "ONEU1111111", "30")]:   # not in yet
        db.execute("INSERT OR IGNORE INTO shipments (id, exporter_code, sequence_number, vessel_name, "
                   "voyage, folder_path, status, created_at) VALUES (?,?,?,?,?,?,?,?)",
                   (sid, "AMJ", 40, "SMC WEIFANG", "2601W", folder, "active", "2026-12-01"))
        cid = f"c{len(ids)}"
        ids.append(cid)
        db.execute("INSERT INTO containers (id, shipment_id, container_no, last_site, last_status_code) "
                   "VALUES (?,?,?,?,?)", (cid, sid, no, "PTP", code))

    drive = Drive()
    fail.add("MSKU2222222")
    out = gate_in.save_pending(db, ids, folders.get, drive, now, pages)
    check("saved into the container's subfolder, WIB date",
          drive.made == [("1.TIDU5227478-galang", "GATE IN TIDU5227478 31-12-2026.png")])
    check("reported", out == ["1.TIDU5227478-galang/GATE IN TIDU5227478 31-12-2026.png"])
    check("no Foto folder, not in yet: no browser work", {s[0] for s in shots} == {"TIDU5227478", "MSKU2222222"})
    check("ref stored", db.query_one("SELECT gate_in_ref FROM containers WHERE id='c0'")[0] == "drive:new1")

    check("failure noted for the app", db.query_one(
        "SELECT gate_in_error FROM containers WHERE id='c1'")[0] == "portal down")
    fail.clear()
    shots.clear()
    gate_in.save_pending(db, ids, folders.get, drive, now, pages)
    check("failed one retried, saved one not taken again", [s[0] for s in shots] == ["MSKU2222222"])
    check("cleared once saved", db.query_one(
        "SELECT gate_in_error FROM containers WHERE id='c1'")[0] is None)
    check("loose photos: straight into Foto/", drive.made[-1] == ("Foto", "GATE IN MSKU2222222 31-12-2026.png"))

    db.execute("UPDATE containers SET gate_in_ref=NULL WHERE id='c0'")
    drive.existing = [{"id": "old", "name": "GATE IN TIDU5227478 30-12-2026.png"}]
    made = len(drive.made)
    gate_in.save_pending(db, ["c0"], folders.get, drive, now, pages)
    check("existing copy reused, no duplicate", len(drive.made) == made
          and db.query_one("SELECT gate_in_ref FROM containers WHERE id='c0'")[0] == "drive:old")

# the photo check never reads the screenshot as a container photo
foto = Node("x", [Node("Foto", [Node("GATE IN MSKU2222222 31-12-2026.png"), Node("door.jpg")])])
sets, _ = doc_checks._photo_sets(foto, ["MSKU2222222"])
check("photo check skips GATE IN", [f.name for f in sets["MSKU2222222"]] == ["door.jpg"])

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
