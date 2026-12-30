"""Import permits.

* Each scan reads the PERMIT-*/IP-* PDFs in an active shipment's folder (text,
  cached per file in ai_reads), stores the end date on the shipment (the PWA's
  "Izin impor habis" label) and updates the shipper -> consignee row in
  import_permits when the file shows a newer validity.
* Once a day at 09:00 WIB, one notification (in-app + ntfy) for each permit
  whose valid_until is a month away or less, once per valid_until.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone

from . import doc_checks, doc_status, ntfy
from .notifications import NotificationStore

_PERMIT_FILE = re.compile(r"(?i)(^|[^a-z])(permit|ip)(?![a-z]).*\.pdf$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_VALIDITY = re.compile(r"Validity Period:\s*(\d\d)-(\d\d)-(\d{4})\D+?(\d\d)-(\d\d)-(\d{4})")


def parse(pdf: bytes) -> dict | None:
    """Pakistan's NAFSA import permit (text PDF): validity "DD-MM-YYYY to
    DD-MM-YYYY", importer (consignee) in the left column, exporter (shipper) in
    the right. None when it isn't one."""
    import io

    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        page = doc.pages[0]
        text = page.extract_text() or ""
        m = _VALIDITY.search(text)
        if not m:
            return None
        d, mo, y, d2, mo2, y2 = m.groups()

        def after(half, label):          # the line under the column heading
            lines = (page.crop(half).extract_text() or "").splitlines()
            i = next((n for n, line in enumerate(lines) if label in line), None)
            return lines[i + 1].strip() if i is not None and i + 1 < len(lines) else None
        w, h = page.width, page.height
        return {"consignee": after((0, 0, w / 2, h), "(Consignee)"),
                "shipper": after((w / 2, 0, w, h), "(Consignor)"),
                "valid_from": f"{y}-{mo}-{d}", "valid_until": f"{y2}-{mo2}-{d2}"}


def _name(s: str) -> str:
    # ponytail: dots/commas/spacing only ("PT. X" = "PT X"); a typo still makes a second row
    return " ".join(re.sub(r"[.,]", " ", s or "").upper().split())


def sync_folder(db, shipment, folder, fetch=None, read=parse) -> list[str]:
    """Read the folder's permit files, store the latest end date on the shipment,
    and add/renew import_permits rows. Returns report lines for changed rows."""
    fetch = fetch or doc_status._fetcher(folder)
    files = [f for f in doc_status.list_files(folder)
             if f.folder == "root" and f.ref and _PERMIT_FILE.search(f.name)]
    reads = []
    for f in files:
        def produce(f=f):
            pdf = fetch(f.ref)
            return read(pdf) if len(pdf) <= doc_checks._MAX_PDF_BYTES else None
        # ponytail: rides the AI-read cache (keyed by Drive modifiedTime), so a first scan
        # spends a few of its 20 reads on permits; later scans hit the cache.
        data = doc_checks._cached(db, "permit:" + f.ref, f.modified, produce, False)
        if data and _DATE.match(data.get("valid_until") or ""):
            reads.append(data)
    if not reads:
        return []
    latest = max(r["valid_until"] for r in reads)
    if latest != shipment["permit_until"]:
        db.execute("UPDATE shipments SET permit_until=? WHERE id=?", (latest, shipment["id"]))
    lines = []
    for r in reads:
        shipper, consignee = _name(r["shipper"]), _name(r["consignee"])
        if not shipper or not consignee:
            continue
        start = r["valid_from"] if _DATE.match(r.get("valid_from") or "") else None
        row = db.query_one("SELECT valid_until FROM import_permits WHERE shipper=? AND consignee=?",
                           (shipper, consignee))
        if row is None:
            db.execute("INSERT INTO import_permits (shipper, consignee, valid_from, valid_until) "
                       "VALUES (?,?,?,?)", (shipper, consignee, start, r["valid_until"]))
        elif r["valid_until"] > row["valid_until"]:
            db.execute("UPDATE import_permits SET valid_from=?, valid_until=? "
                       "WHERE shipper=? AND consignee=?",
                       (start, r["valid_until"], shipper, consignee))
        else:
            continue
        lines.append(f"Izin impor {shipper} → {consignee}: berlaku s/d {r['valid_until']}")
    return lines

WIB = timezone(timedelta(hours=7))
SEND_HOUR = 9                                          # WIB


def _month_after(d: date) -> date:
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return d.replace(year=y, month=m, day=min(d.day, calendar.monthrange(y, m)[1]))


def due(db, today: date) -> list:
    """Permits expiring within a month of today (or already expired), not yet reminded."""
    limit = _month_after(today).isoformat()
    return [r for r in db.query(
        "SELECT shipper, consignee, valid_until, reminded_for FROM import_permits "
        "WHERE valid_until <= ? ORDER BY valid_until", (limit,))
        if r["reminded_for"] != r["valid_until"]]


def maybe_send(db, settings, now: datetime | None = None) -> int:
    """Run once a day at or after 09:00 WIB. Returns how many permits it reminded about."""
    now = (now or datetime.now(timezone.utc)).astimezone(WIB)
    today = now.date()
    if now.hour < SEND_HOUR or settings.get("permits_checked_on") == today.isoformat():
        return 0
    settings.set("permits_checked_on", today.isoformat())
    rows = due(db, today)
    store = NotificationStore(db)
    stamp = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    for r in rows:
        until = date.fromisoformat(r["valid_until"])
        days = (until - today).days
        when = f"habis {until:%d/%m/%Y} ({days} hari lagi)" if days >= 0 \
            else f"sudah habis sejak {until:%d/%m/%Y}"
        title = f"Izin impor {r['shipper']} → {r['consignee']} {when}"
        store.add("permit", None, title, "", created_at=stamp)
        ntfy.publish(settings, title, "", kind="permit")
        db.execute("UPDATE import_permits SET reminded_for=? WHERE shipper=? AND consignee=?",
                   (r["valid_until"], r["shipper"], r["consignee"]))
    return len(rows)
