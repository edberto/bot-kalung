"""Apply a folder scan to the database (folder-scan tracker).

`scanner.scan` decides *what* to do; this module *does* it: it reads each new
shipment's fields from its workbook, inserts the `shipments` row, and records the
`scanned_shipments` registry so the next scan skips it. Kept separate from the
pure scanner so the discovery/gate rules stay testable without a database, and
separate from the UI so the whole import is testable without Qt (the workbook
read and the BL page reader are both injectable).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ..core.constants import DEFAULT_QUARANTINE_COUNTRIES
from ..core.db import Database, new_id
from . import buyer_docs, doc_checks, doc_status, excel, naming, permits, scanner, workbook
from .action_items import ActionItems
from .containers import Containers
from .shipments import Shipments
from .vessel_monitor import MonitoredVessels


ISO_EXPORTERS = {"HAI", "JMI"}   # their folder names say "iso" for ISO-tank shipments


def _vessel_key(name) -> str:
    """A vessel name for comparing: "HUA XIN-678" == "Hua Xin 678"."""
    return re.sub(r"[^A-Z0-9]", "", str(name or "").upper())


def _ensure_vessel_monitored(vessels: MonitoredVessels, name: str | None,
                             voyage: str | None) -> None:
    """Auto-monitor a shipment's vessel+voyage on the Monitor Kapal board, unless
    an existing monitored voyage already covers it (matched fuzzily like BNCT).
    A shipment with no vessel/voyage yet is skipped.
    """
    if not name or not voyage:
        return
    from .bnct import _name_matches, _voyage_matches

    for row in vessels.all():
        if (_name_matches(name, row["vessel_name"] or "")
                and _voyage_matches(voyage, row["voyage"] or "")):
            return
    vessels.add_vessel(name, voyage)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _recode_from_folder(shipments: Shipments, by_key: dict, result) -> None:
    """A shipment whose own folder now carries a different exporter code — its
    workbook was renamed, e.g. imported from a temporary "AAAAAMJ35-…" sheet,
    now "AMJ35-…" — takes the folder's code, keeping its items and history.
    Only the code: a renumbered folder is handled by the rescan's re-pointing.
    Skipped when another shipment already has that code+number; a leftover
    registry entry without a shipment (a deleted one) doesn't block it."""
    db = shipments.db
    by_ref = {_folder_ref(c.folder): key for key, c in by_key.items()}
    for row in shipments.active():
        key = by_ref.get(row["folder_path"] or "")
        if not key or key[1] != row["sequence_number"] or key[0] == row["exporter_code"]:
            continue
        key = key[:2]
        if db.query_one("SELECT 1 FROM shipments WHERE exporter_code=? AND sequence_number=?", key):
            continue
        reg = db.query_one("SELECT shipment_id FROM scanned_shipments WHERE exporter_code=? "
                           "AND sequence_number=?", key)
        if reg and reg["shipment_id"] and reg["shipment_id"] != row["id"]:
            continue
        old = f"{row['exporter_code']}{row['sequence_number']}"
        db.execute("DELETE FROM scanned_shipments WHERE exporter_code=? AND sequence_number=? "
                   "AND shipment_id IS NULL", key)
        db.execute("UPDATE scanned_shipments SET exporter_code=? WHERE exporter_code=? "
                   "AND sequence_number=?", (key[0], row["exporter_code"], row["sequence_number"]))
        db.execute("UPDATE shipments SET exporter_code=? WHERE id=?", (key[0], row["id"]))
        result.report.append(f"{old}: kode diganti → {key[0]}{key[1]} (nama workbook berubah)")


BASE_YEAR = 2026


def _key(row) -> tuple[str, int, int]:
    """A shipment's (code, seq, series year) — the scan's by_key key. Shipments
    imported before series years were kept all came from 2026 folders."""
    return row["exporter_code"], row["sequence_number"], row["series_year"] or BASE_YEAR


def _folder_ref(folder) -> str:
    """The re-openable reference stored as shipments.folder_path: a filesystem
    path for a local scan, or 'drive:{id}' for a Drive-API scan (a Drive node
    exposes it as `.ref`)."""
    ref = getattr(folder, "ref", None)
    return ref if ref is not None else str(folder)


class ScannedRegistry:
    """The `scanned_shipments` table — what the tracker has already handled."""

    def __init__(self, db: Database):
        self.db = db

    def registered_keys(self, recheck_days: int = 30) -> set[tuple[str, int]]:
        """The (code, seq) a scan skips. A folder judged done WITHOUT being
        imported in the last `recheck_days` is looked at again: NIT22 looked
        finished on its first scan (its Dok kirim already had an export doc)
        and was never imported. ponytail: older verdicts stay final, so a scan
        doesn't re-read every old finished folder."""
        cutoff = (datetime.now() - timedelta(days=recheck_days)).isoformat(timespec="seconds")
        rows = self.db.query(
            "SELECT exporter_code, sequence_number FROM scanned_shipments "
            "WHERE NOT (done=1 AND shipment_id IS NULL AND imported_at >= ?)", (cutoff,))
        return {(r["exporter_code"], r["sequence_number"]) for r in rows}

    def orphans(self) -> dict[tuple[str, int], str]:
        """Entries no active shipment holds -> the folder they were for: a deleted
        shipment, a completed one, or a folder judged done. Each blocks only its
        own folder, so next year's folder with the same number (CKJ1 of 2027
        after CKJ1 of 2026) is read; an active shipment's number still waits."""
        # the shipment's own folder when it has one: a renumbered folder was
        # re-pointed on the shipment, not on this entry (AMJ36, NIT25)
        return {(r["exporter_code"], r["sequence_number"]): r["folder"] or ""
                for r in self.db.query(
                    "SELECT r.exporter_code, r.sequence_number, "
                    "COALESCE(s.folder_path, r.folder_path) AS folder "
                    "FROM scanned_shipments r LEFT JOIN shipments s ON s.id=r.shipment_id "
                    "WHERE s.id IS NULL OR s.status<>'active'")}

    def record(self, code: str, sequence: int, folder_path: str | None,
               *, done: bool, shipment_id: str | None = None) -> None:
        # Upsert on the (code, seq) unique key: a re-checked "done" folder that
        # turns out not to be finished is imported and its row updated.
        self.db.execute(
            "INSERT INTO scanned_shipments "
            "(id, exporter_code, sequence_number, folder_path, done, "
            " shipment_id, imported_at) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT (exporter_code, sequence_number) DO UPDATE SET "
            "folder_path=excluded.folder_path, done=excluded.done, "
            "shipment_id=excluded.shipment_id, "
            # still done: keep the first date, so the re-check window ages out
            "imported_at=CASE WHEN scanned_shipments.done=1 AND excluded.done=1 "
            "THEN scanned_shipments.imported_at ELSE excluded.imported_at END",
            (new_id(), code, sequence, folder_path,
             1 if done else 0, shipment_id, _now()))

    def rows(self) -> list:
        return self.db.query(
            "SELECT * FROM scanned_shipments "
            "ORDER BY exporter_code, sequence_number")


@dataclass
class ScanApplyResult:
    imported: list[str] = field(default_factory=list)    # {code}{seq} labels
    completed: list[str] = field(default_factory=list)   # recorded as done
    vessel_changes: list[str] = field(default_factory=list)  # "NIT16: A 1N → B 2N"
    report: list[str] = field(default_factory=list)      # discovery notes
    warnings: list[str] = field(default_factory=list)    # per-shipment read issues

    @property
    def summary(self) -> str:
        parts = [f"{len(self.imported)} pengiriman baru"]
        if self.completed:
            parts.append(f"{len(self.completed)} sudah selesai")
        if self.vessel_changes:
            parts.append(f"{len(self.vessel_changes)} perubahan kapal")
        return ", ".join(parts)


def _detect_vessel_voyage_changes(shipments: Shipments, vessels: MonitoredVessels,
                                  containers: Containers, reread_fields,
                                  skip_ids: set[str], result: ScanApplyResult,
                                  by_key: dict | None = None,
                                  mtime_cache: dict | None = None,
                                  folder_resolver=None, quarantine=None) -> None:
    """Re-read active shipments' workbooks to (a) re-point any whose Drive folder
    was renumbered after import — `{code}{seq}` follows the folder that now carries
    that number, not the frozen import-time one — (b) update a vessel/voyage that
    moved, and (c) reconcile containers to the VGM (its source of truth), so a typo
    fix, a partial fill being completed, or numbers entered after import propagate.

    Container sync is safe: it no-ops on an empty/failed VGM read (never wipes),
    keeps unchanged numbers so their live BNCT status survives, and only adds/drops
    the difference. Changes land in `result.vessel_changes` / `result.report`. An
    unreadable workbook (e.g. an old .xls the headless reader can't open) reads as
    no vessel and is left untouched, never overwritten with a blank.

    `by_key` maps `(code, seq)` -> the folder that currently carries that number
    (from the scan's discovery). `folder_resolver` maps a stored folder_path to a
    folder handle for shipments not in `by_key`. Only a filesystem folder is
    mtime-gated (`mtime_cache`) — a Drive folder re-reads each scan.
    """
    by_key = by_key or {}
    for row in shipments.active():
        if row["id"] in skip_ids:
            continue
        # Prefer the folder that CURRENTLY carries this (code, seq): if it was
        # renumbered on Drive after import, re-point the shipment so its number
        # follows the folder. Otherwise fall back to the stored folder_path.
        current = by_key.get(_key(row))
        if current is not None:
            folder = current.folder
            current_ref = _folder_ref(folder)
            if current_ref != (row["folder_path"] or ""):
                shipments.set_folder_path(row["id"], current_ref)
                result.report.append(
                    f"{row['exporter_code']}{row['sequence_number']}: "
                    "folder dipetakan ulang (nomor folder berubah)")
        elif row["folder_path"]:
            folder = (folder_resolver(row["folder_path"]) if folder_resolver
                      else row["folder_path"])
        else:
            continue
        if mtime_cache is not None and not hasattr(folder, "ref"):  # local path, not a Drive node
            wb = excel.find_main_workbook(folder)
            if wb is not None:
                try:
                    mtime = os.path.getmtime(wb)
                except OSError:
                    mtime = None
                if mtime is not None:
                    if mtime_cache.get(row["id"]) == mtime:
                        continue          # unchanged since last scan
                    mtime_cache[row["id"]] = mtime
        try:
            fields = buyer_docs.apply(shipments.db, folder, row["exporter_code"],
                                      reread_fields(folder))
        except Exception:      # noqa: BLE001 - one bad workbook must not stop the scan
            continue

        # Reconcile containers to the VGM on every scan — it is the source of
        # truth, so a typo fix, a partial fill completing, numbers entered after
        # import, or a cleared VGM (e.g. a shipment copied from another) all
        # propagate. Gated on vgm_containers_read: a failed/absent read never
        # wipes, but a genuinely empty container table reconciles the DB to 0.
        if fields.vgm_containers_read and containers.sync(
                row["id"], fields.containers, size=fields.container_size_short):
            if fields.container_quantity:
                shipments.set_party(row["id"], fields.container_quantity,
                                    fields.container_size_short)
            result.report.append(
                f"{row['exporter_code']}{row['sequence_number']}: "
                f"kontainer disinkronkan dari VGM ({len(fields.containers)})")
        # The SI "Ket"/"tarik" columns per container follow the sheet.
        if fields.container_si:
            containers.set_si_columns(row["id"], fields.container_si)

        _refresh_workbook_fields(shipments, row, fields, quarantine, result)
        _store_si_checks(shipments.db, row["id"], row["exporter_code"], fields,
                         row["sequence_number"],
                         getattr(folder, "name", None) or os.path.basename(str(folder)),
                         folder)

        new_vessel, new_voyage = fields.vessel_name, fields.voyage
        if not new_vessel:
            continue           # unreadable / empty — don't overwrite

        old_vessel = (row["vessel_name"] or "").strip().upper()
        old_voyage = (row["voyage"] or "").strip().upper()
        if not new_voyage:
            # The workbook names a vessel but no voyage ("HUA XIN-678"). Same
            # vessel: keep the stored voyage (it may have been entered by hand).
            # A different vessel: the old voyage belonged to the old one — clear it.
            if _vessel_key(new_vessel) == _vessel_key(row["vessel_name"]):
                continue
            shipments.set_vessel_voyage(row["id"], new_vessel, None)
            label = f"{row['exporter_code']}{row['sequence_number']}"
            was = f"{row['vessel_name'] or '?'} {row['voyage'] or '?'}".strip()
            result.vessel_changes.append(
                f"{label}: {was} → {new_vessel} (voyage belum ada di workbook)")
            continue
        if (new_vessel.strip().upper() == old_vessel
                and new_voyage.strip().upper() == old_voyage):
            continue           # no change

        shipments.set_vessel_voyage(row["id"], new_vessel, new_voyage)
        _ensure_vessel_monitored(vessels, new_vessel, new_voyage)
        label = f"{row['exporter_code']}{row['sequence_number']}"
        was = f"{row['vessel_name'] or '?'} {row['voyage'] or '?'}".strip()
        result.vessel_changes.append(f"{label}: {was} → {new_vessel} {new_voyage}")


def _store_si_checks(db, shipment_id: str, exporter_code: str | None, fields,
                     folder_seq: int | None, folder_name: str | None = None,
                     folder=None, content: bool = True) -> None:
    """The SI/VGM checklist (si_checks) onto the shipment's "SI / VGM / INV / PL"
    item, only from a successful workbook read. Containers + dates are not for
    AMI/PMA/CKJ; the document-number check is for everyone, against the
    shipment's sequence: the folder number, except AMI/PMA (buyer's ordering),
    whose sequence is the code number in the folder name ("1.PMA02-..." -> 2;
    the workbook's code number if the name isn't known). With the `folder`, the
    AI-read checks follow (doc_checks): DO and BL (not AMI/PMA/CKJ), container
    photos (not HAI/JMI)."""
    import re as _re
    from .drive import main_workbook_sequence
    from .si_checks import OWN_ORDER_EXPORTERS, SKIP_EXPORTERS, numbers_check

    ex = (exporter_code or "").upper()
    if ex in ISO_EXPORTERS and folder_name:   # HAI/JMI: "40.CP26167B-1 iso-Nhava-…" -> ISO tag
        iso = 1 if _re.search(r"(?i)(?<![a-z])iso(?![a-z])", folder_name) else 0
        db.execute("UPDATE shipments SET iso=? WHERE id=? AND (iso IS NULL OR iso<>?)",
                   (iso, shipment_id, iso))
    checks = [] if ex in SKIP_EXPORTERS else list(fields.si_checks or [])
    if fields.doc_numbers is not None:
        seq = folder_seq
        if ex in OWN_ORDER_EXPORTERS:
            m = _re.match(r"^\s*\d+\.\s*[A-Za-z]+-?(\d+)", folder_name or "")
            seq = int(m.group(1)) if m else main_workbook_sequence(fields.workbook or "")
            if seq is not None:     # the number their emails use ("AMI035") — mail_inbox
                db.execute("UPDATE shipments SET doc_seq=? WHERE id=? AND "
                           "(doc_seq IS NULL OR doc_seq<>?)", (seq, shipment_id, seq))
        checks.append(numbers_check(fields.doc_numbers, {seq} if seq is not None else set()))
    if folder is not None and fields.si_checks is not None:
        import json
        row = db.query_one("SELECT checks FROM action_items WHERE shipment_id=? "
                           "AND code='si_vgm'", (shipment_id,))
        try:
            previous = {c["key"]: c for c in json.loads((row and row["checks"]) or "[]")}
        except ValueError:
            previous = {}
        checks += doc_checks.compute(db, folder, fields, previous, ex)
        if content:
            doc_checks.content_checks(db, folder, fields, ex,
                                      {"id": shipment_id, "sequence_number": folder_seq})
    if checks:
        ActionItems(db).set_checks(shipment_id, "si_vgm", checks)


def check_items(db, shipment_id: str, codes: set, folder_resolver=None,
                read_fields=workbook.read_shipment_fields) -> bool:
    """The PWA's check buttons (🔍 on one document, or "Cek semua"): re-read the
    shipment's folder and workbook now and redo just those items — their
    statuses and checks (the SI/VGM checklist, the documents' content checks).
    Files that haven't changed come from the AI cache. False if the shipment or
    its folder can't be found."""
    row = db.query_one("SELECT * FROM shipments WHERE id=?", (shipment_id,))
    if not row or not row["folder_path"]:
        return False
    folder = folder_resolver(row["folder_path"]) if folder_resolver else row["folder_path"]
    doc_checks.new_scan()
    doc_status.sync_shipment(ActionItems(db), row, folder, codes=codes)
    fields = buyer_docs.apply(db, folder, row["exporter_code"], read_fields(folder))
    if "si_vgm" in codes:
        _store_si_checks(db, row["id"], row["exporter_code"], fields, row["sequence_number"],
                         getattr(folder, "name", None) or os.path.basename(str(folder)),
                         folder, content=False)
    if codes & set(doc_checks.CONTENT_DOCS):
        doc_checks.content_checks(db, folder, fields, row["exporter_code"] or "", row,
                                  codes=codes)
    return True


def _refresh_workbook_fields(shipments: Shipments, row, fields, quarantine,
                             result: ScanApplyResult) -> None:
    """Keep destination, booking and party in step with the workbook, like
    containers — they were read only at import, so a shipment re-pointed to a
    different folder (NIT20 first imported from the folder that became INDO1)
    or a corrected SI kept stale values. A blank read never overwrites, and ETD
    is left alone: BNCT / manual edits own it after import."""
    changes = {}
    new_dest = (fields.destination_port, fields.destination_country)
    if fields.destination_port and new_dest != (row["destination_port"],
                                                row["destination_country"]):
        changes.update(
            destination_port=fields.destination_port,
            destination_country=fields.destination_country,
            quarantine_required=1 if naming.is_quarantine_required(
                fields.destination_country,
                quarantine or DEFAULT_QUARANTINE_COUNTRIES) else 0)
    if fields.booking_number and fields.booking_number != row["booking_number"]:
        changes["booking_number"] = fields.booking_number
    new_party = (fields.container_quantity, fields.container_size_short)
    if fields.container_quantity and new_party != (row["container_quantity"],
                                                   row["container_size_short"]):
        changes.update(container_quantity=fields.container_quantity,
                       container_size_short=fields.container_size_short)
    if changes:
        shipments.set_workbook_fields(row["id"], changes)
        if "destination_port" in changes:
            # The country-dependent items (Phyto, COO) were decided from the
            # destination known at import; a corrected destination adds any now
            # required. Only on a change, so a deliberate deletion isn't undone.
            added = ActionItems(shipments.db).seed(
                row["id"], row["exporter_code"], fields.destination_country,
                fields.destination_port)
            if added:
                result.report.append(
                    f"{row['exporter_code']}{row['sequence_number']}: item ditambahkan "
                    f"untuk tujuan baru ({', '.join(added)})")
        names = {"destination_port": "tujuan", "booking_number": "booking",
                 "container_quantity": "party"}
        result.report.append(
            f"{row['exporter_code']}{row['sequence_number']}: diperbarui dari "
            f"workbook ({', '.join(v for k, v in names.items() if k in changes)})")


def _sync_doc_statuses(shipments: Shipments, action_items: ActionItems, by_key: dict,
                       folder_resolver, result: ScanApplyResult) -> None:
    """Infer every active shipment's action-item statuses from its Drive folder
    (doc_status). Reuses the scan's own folder node when it is the shipment's
    current folder; one shipment failing never stops the scan."""
    for row in shipments.active():
        cand = by_key.get(_key(row))
        if cand is not None and _folder_ref(cand.folder) == row["folder_path"]:
            folder = cand.folder
        elif row["folder_path"]:
            folder = (folder_resolver(row["folder_path"]) if folder_resolver
                      else row["folder_path"])
        else:
            continue
        try:
            result.report += doc_status.sync_shipment(action_items, row, folder)
            result.report += permits.sync_folder(   # "CKJ / 2027" -> exporter folder "CKJ"
                shipments.db, row, folder, cand.series_label.split(" / ")[0] if cand else None)
            _auto_complete(shipments, row, folder, result)
        except Exception as exc:      # noqa: BLE001 - a bad folder must not stop the scan
            result.warnings.append(
                f"{row['exporter_code']}{row['sequence_number']}: "
                f"status dokumen gagal ({exc})")


def _auto_complete(shipments: Shipments, row, folder, result: ScanApplyResult) -> None:
    """Mark the shipment done when its folder shows it finished (doc_status.
    done_evidence: the bank's tanda terima, or the DHL airway bill) — the same
    as "Tandai Selesai" (audit log), plus an in-app notification naming the file."""
    from ..core.settings import Settings
    from . import ntfy
    from .notifications import NotificationStore

    if row["autocomplete_off"]:          # re-opened by hand: only a person completes it now
        return
    f = doc_status.done_evidence(doc_status.list_files(folder), row["created_at"])
    if f is None:
        return
    shipments.mark_complete(row["id"])
    label = f"{row['exporter_code']}{row['sequence_number']}"
    title, body = f"{label}: selesai otomatis", f"Bukti: {f.name}"
    NotificationStore(shipments.db).add("done", row["id"], title, body,
                                        created_at=datetime.now().isoformat(timespec="seconds"))
    ntfy.publish(Settings(shipments.db), title, body, kind="done")   # never raises
    result.completed.append(label)
    result.report.append(f"{label}: selesai otomatis ({f.name})")


def _dedupe_shared_folders(shipments: Shipments, by_key: dict,
                           result: ScanApplyResult) -> None:
    """Enforce one folder -> one shipment. If a folder is re-coded to a brand-new
    (code, seq) — imported as a new shipment while the old one lingers on the same
    folder (e.g. a folder renamed from NIT20 to INDO1) — two active shipments end
    up sharing a folder_path. Keep the one whose (code, seq) matches the folder's
    CURRENT identity and remove the stale duplicate. Acts only when the folder is
    discovered this scan and exactly matches one of them, so a transient discovery
    miss never deletes anything.
    """
    ident_by_ref = {_folder_ref(cand.folder): key for key, cand in by_key.items()}
    by_folder: dict[str, list] = {}
    for row in shipments.active():
        if row["folder_path"]:
            by_folder.setdefault(row["folder_path"], []).append(row)
    for folder_ref, rows in by_folder.items():
        if len(rows) < 2:
            continue
        current = ident_by_ref.get(folder_ref)
        if current is None:
            continue                       # folder not discovered now — don't guess
        keep = next((r for r in rows if _key(r) == current), None)
        if keep is None:
            continue                       # none matches the live identity — ambiguous
        for row in rows:
            if row["id"] == keep["id"]:
                continue
            shipments.delete(row["id"])
            result.report.append(
                f"{row['exporter_code']}{row['sequence_number']}: duplikat folder "
                f"dihapus (folder kini {keep['exporter_code']}{keep['sequence_number']})")


def run_scan(db: Database, drive_root, *, year: int | list[int] | None = None, settings=None,
             read_fields=workbook.read_shipment_fields,
             reread_fields=workbook.read_shipment_fields,
             mtime_cache: dict | None = None,
             folder_resolver=None) -> ScanApplyResult:
    """Scan the Drive and import every newly-eligible shipment.

    Both `read_fields` (import) and `reread_fields` (the vessel/voyage re-read)
    default to the headless workbook reader (openpyxl/xlrd), so a scan needs no
    Excel/COM. Both are injectable so the whole import can be driven in tests, and
    `excel.read_shipment_fields` (Excel/COM) can be passed in where Excel is
    preferred. Never raises for a single bad shipment — its problem lands in
    `warnings` and the scan continues.
    """
    # This year's folders and next year's: an exporter opens its 2027 folder in
    # December. From January the old year's actives are still re-read through
    # their stored folder.
    years = ([year] if isinstance(year, int) else list(year)) if year \
        else [date.today().year, date.today().year + 1]
    doc_checks.new_scan()
    registry = ScannedRegistry(db)
    shipments = Shipments(db)
    action_items = ActionItems(db)
    containers = Containers(db)
    vessels = MonitoredVessels(db)
    quarantine = (settings.get("quarantine_countries") if settings else None) \
        or DEFAULT_QUARANTINE_COUNTRIES

    plan = scanner.scan(drive_root, years, registry.registered_keys(), settings,
                        registry.orphans())
    result = ScanApplyResult(report=plan.report)
    _recode_from_folder(shipments, plan.by_key, result)

    # Every shipment already in the DB, keyed by (code, seq). If the registry
    # drifted (a folder rename, a DB reset), a folder we re-discover may already
    # have a shipment — re-register it so the next scan skips it, but NEVER create
    # a duplicate and never modify the existing shipment row.
    # Only an active shipment holds its number: a completed one (last year's
    # CKJ1) doesn't stop this year's CKJ1 folder.
    active_years = {(r["exporter_code"], r["sequence_number"]): r["series_year"] or BASE_YEAR
                    for r in shipments.active()}
    known_folders = {r["folder_path"] for r in db.query(
        "SELECT folder_path FROM shipments WHERE folder_path IS NOT NULL")}
    imported_ids: set[str] = set()   # skip re-reading what we just imported

    for candidate in plan.to_import:
        ref = _folder_ref(candidate.folder)
        held = active_years.get((candidate.code, candidate.sequence))
        if held is not None and held != candidate.year:
            result.report.append(f"{candidate.label} ({candidate.year}): nomornya masih dipakai "
                                 f"{candidate.label} ({held}) yang aktif, menunggu sampai selesai")
            continue
        if held is not None or ref in known_folders:     # the same shipment (registry drift)
            registry.record(candidate.code, candidate.sequence, ref, done=False, shipment_id=None)
            result.report.append(f"{candidate.label}: sudah ada, dilewati")
            continue

        try:
            fields = buyer_docs.apply(db, candidate.folder, candidate.code,
                                      read_fields(candidate.folder))
        except Exception as exc:      # noqa: BLE001 - one bad workbook, keep going
            result.warnings.append(f"{candidate.label}: gagal membaca Excel ({exc})")
            fields = excel.ShipmentFields()
        # A pending folder still holds a workbook copied from the previous shipment
        # (MFK03 carried MFK02's DO). Wait — unregistered, so a later scan retries —
        # until it has its own DO, instead of importing a copy someone then deletes.
        if fields.booking_number and db.query(
                "SELECT 1 FROM shipments WHERE exporter_code=? AND booking_number=?",
                (candidate.code, fields.booking_number)):
            result.report.append(f"{candidate.label}: DO {fields.booking_number} sama dengan "
                                 f"pengiriman lain, menunggu DO sendiri")
            continue
        result.warnings += [f"{candidate.label}: {w}" for w in fields.warnings]

        shipment_id = shipments.create({
            "exporter_code": candidate.code,
            "sequence_number": candidate.sequence,
            "series_year": candidate.year,
            "folder_path": _folder_ref(candidate.folder),
            "destination_port": fields.destination_port,
            "destination_country": fields.destination_country,
            "etd_belawan": fields.etd.isoformat() if fields.etd else None,
            "vessel_name": fields.vessel_name,
            "voyage": fields.voyage,
            "etd_source": "si" if fields.etd else None,
            "booking_number": fields.booking_number,
            "container_quantity": fields.container_quantity,
            "container_size_short": fields.container_size_short,
            "quarantine_required": naming.is_quarantine_required(
                fields.destination_country, quarantine),
        }, seed_steps=False)
        action_items.seed(shipment_id, candidate.code, fields.destination_country,
                          fields.destination_port)
        containers.populate(shipment_id, fields.containers,
                            size=fields.container_size_short)
        if fields.container_si:
            containers.set_si_columns(shipment_id, fields.container_si)
        _store_si_checks(db, shipment_id, candidate.code, fields, candidate.sequence,
                         candidate.folder.name, candidate.folder)
        _ensure_vessel_monitored(vessels, fields.vessel_name, fields.voyage)
        registry.record(candidate.code, candidate.sequence, _folder_ref(candidate.folder),
                        done=False, shipment_id=shipment_id)
        imported_ids.add(shipment_id)
        result.imported.append(candidate.label)

    for candidate in plan.done:
        registry.record(candidate.code, candidate.sequence, _folder_ref(candidate.folder),
                        done=True)
        result.completed.append(candidate.label)

    # After importing, re-read the active shipments to catch a vessel/voyage that
    # moved after import (the folder scan otherwise never revisits them).
    _detect_vessel_voyage_changes(shipments, vessels, containers, reread_fields,
                                  imported_ids, result, plan.by_key, mtime_cache,
                                  folder_resolver, quarantine)
    # A folder re-coded to a new (code, seq) leaves the old shipment stranded on
    # the same folder — drop the stale duplicate once the folder's live identity
    # is known. Runs after re-pointing so folder_path reflects the current scan.
    _dedupe_shared_folders(shipments, plan.by_key, result)
    # Action-item statuses follow the files in each shipment folder.
    _sync_doc_statuses(shipments, action_items, plan.by_key, folder_resolver, result)
    return result
