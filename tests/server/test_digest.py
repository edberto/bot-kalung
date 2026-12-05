"""Morning digest: which shipments it lists, and that it sends once a day."""

import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/ (for sandbox)

import sandbox  # noqa: F401 - keeps the real bootstrap pointer untouched

from bot_kalung.core.db import Database, db_path_for
from bot_kalung.core.settings import Settings
from bot_kalung.services import digest

failures = []


def check(label, cond):
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        failures.append(label)


NOW = datetime(2026, 12, 5, 0, 30, tzinfo=timezone.utc)    # 07:30 WIB, Sat 5 Dec

with tempfile.TemporaryDirectory() as tmp:
    db = Database(db_path_for(Path(tmp)))
    db.initialize()
    ship = lambda sid, seq, vessel, voy, etd: db.execute(   # noqa: E731
        "INSERT INTO shipments (id, exporter_code, sequence_number, vessel_name, voyage, "
        "etd_belawan, status, created_at) VALUES (?, 'AMJ', ?, ?, ?, ?, 'active', '2026-11-01')",
        (sid, seq, vessel, voy, etd))
    item = lambda sid, code, status: db.execute(            # noqa: E731
        "INSERT INTO action_items (id, shipment_id, code, title, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, '2026-11-01')", (f"{sid}-{code}", sid, code, code.upper(), status))
    mv = lambda vid, vessel, voy, state, reading: db.execute(  # noqa: E731
        "INSERT INTO monitored_vessels (id, vessel_name, voyage, created_at, state, last_reading) "
        "VALUES (?, ?, ?, '2026-11-01', ?, ?)", (vid, vessel, voy, state, json.dumps(reading)))

    ship("a", 1, "INTEGRA", "196E", "2026-12-08")            # BNCT says 6 Dec 03:00, no containers
    mv("m1", "INTEGRA", "196E", "scheduled",
       {"found": True, "phase": "schedule", "departing": False, "etd": "06/12/2026 03:00"})
    ship("b", 2, "MAO GANG", "028N", "2026-12-06")           # departed, one doc still open
    mv("m2", "MAO GANG", "028N", "departed", {"found": False})
    item("b", "coo", "pending")
    item("b", "bl", "final")
    ship("c", 3, "WAN HAI 101", "101N", "2026-12-20")        # far away; a PEB draft unanswered 2 days
    item("c", "peb_npe", "draft_received")
    db.execute("INSERT INTO mail_queue (id, created_at, message_id, shipment_id, doc_type, stage, "
               "status, decided_at) VALUES ('q', '2026-12-03', 'x', 'c', 'peb', 'draft', 'saved', "
               "'2026-12-03T00:00:00')")
    ship("d", 4, "WAN HAI 101", "102N", "2026-12-25")        # nothing wrong -> not listed
    db.execute("INSERT INTO containers (id, shipment_id, container_no) VALUES ('k', 'd', 'ABCU1234567')")

    title, body = digest.build(db, NOW)
    lines = body.splitlines()
    check("three shipments listed, the healthy one left out", title.startswith("Ringkasan pagi: 3 ") and "AMJ4" not in body)
    check("BNCT's ETD time is used, sorted soonest first",
          lines[0] == "AMJ1 · INTEGRA 196E · ETD Min 6 Des 03:00 (besok)")
    check("no container numbers with the ETD near", lines[1].strip() == "📦 Belum ada nomor kontainer")
    check("departed with an open document, no ETD shown",
          "AMJ2 · MAO GANG 028N" in body and "1 dokumen belum selesai" in body and "ETD Min" not in lines[2])
    check("an unanswered draft older than a day", "PEB_NPE: draft belum ditanggapi > 1 hari" in body)

    settings = Settings(db)
    sent = []
    digest.ntfy.publish = lambda s, t, b, kind: sent.append(kind) or True
    check("nothing before 07:00 WIB", not digest.maybe_send(db, settings, datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)))
    check("sent at 07:30 WIB", digest.maybe_send(db, settings, NOW) and sent == ["digest"])
    check("...only once that day", not digest.maybe_send(db, settings, NOW) and len(sent) == 1)

print()
if failures:
    print(f"{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("Digest OK - all checks passed.")
