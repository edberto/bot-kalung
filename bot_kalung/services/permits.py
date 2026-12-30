"""Import permits.

* Each scan reads an active shipment folder's permits (cached per file in
  ai_reads): PERMIT-*/IP-* PDFs (Pakistan's NAFSA form, parsed as text) and
  any image at the folder's top level (CKJ's "Green 2027.png", a Philippine
  BOC importer registration), which Claude classifies and reads. Per consignee
  the newest one counts. The soonest-ending one goes on the shipment (the PWA's
  "Izin impor habis" label), and import_permits gets each shipper -> consignee
  pair (the exporter the permit names, else the exporter's folder name), renewed when a
  file shows a later end date.
* Once a day at 09:00 WIB, one notification (in-app + ntfy) for each permit
  whose valid_until is a month away or less, once per valid_until.
"""

from __future__ import annotations

import base64
import calendar
import json
import re
from datetime import date, datetime, timedelta, timezone

from . import doc_checks, doc_status, ntfy
from .notifications import NotificationStore

_PERMIT_PDF = re.compile(r"(?i)(^|[^a-z])(permit|ip)(?![a-z]).*\.pdf$")
_IMAGE = re.compile(r"(?i)\.(png|jpe?g)$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALIDITY = re.compile(r"Validity Period:\s*(\d\d)-(\d\d)-(\d{4})\D+?(\d\d)-(\d\d)-(\d{4})")

_PROMPT = """This file is in an Indonesian exporter's shipment folder. Is it the
importer's import permit, or an importer registration/accreditation that has an
expiry date (e.g. a Philippine Bureau of Customs Certificate of Registration)?
Read:
- is_permit: true only for such a permit/registration
- consignee: the importer / business name it is issued to
- shipper: the exporter / consignor it names, if any
- valid_from, valid_until: issue/registration date and expiry date, YYYY-MM-DD
Null for anything not shown."""

_SCHEMA = {
    "type": "object",
    "properties": {"is_permit": {"type": "boolean"},
                   **{k: {"type": ["string", "null"]}
                      for k in ("consignee", "shipper", "valid_from", "valid_until")}},
    "required": ["is_permit", "consignee", "shipper", "valid_from", "valid_until"],
    "additionalProperties": False,
}


def parse(pdf: bytes) -> dict | None:
    """Pakistan's NAFSA import permit (text PDF): validity "DD-MM-YYYY to
    DD-MM-YYYY", importer (consignee) in the left column, exporter (shipper) in
    the right. None when it isn't one."""
    import io

    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        page = doc.pages[0]
        m = _VALIDITY.search(page.extract_text() or "")
        if not m:
            return None
        d, mo, y, d2, mo2, y2 = m.groups()

        def after(half, label):          # the line under the column heading
            lines = (page.crop(half).extract_text() or "").splitlines()
            i = next((n for n, line in enumerate(lines) if label in line), None)
            return lines[i + 1].strip() if i is not None and i + 1 < len(lines) else None
        w, h = page.width, page.height
        return {"is_permit": True, "consignee": after((0, 0, w / 2, h), "(Consignee)"),
                "shipper": after((w / 2, 0, w, h), "(Consignor)"),
                "valid_from": f"{y}-{mo}-{d}", "valid_until": f"{y2}-{mo2}-{d2}"}


def ask(data: bytes, image: bool) -> dict:
    """Claude reads a permit image (or a permit PDF in another format)."""
    import anthropic

    block = ({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
              "data": base64.standard_b64encode(doc_checks._jpeg(data)).decode()}} if image else
             {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
              "data": base64.standard_b64encode(data).decode()}})
    resp = anthropic.Anthropic().beta.messages.create(
        model=doc_checks.MODEL,
        max_tokens=2000,
        betas=["server-side-fallback-2026-06-01"],
        fallbacks=[{"model": "claude-opus-4-8"}],
        output_config={"effort": "low",
                       "format": {"type": "json_schema", "schema": _SCHEMA}},
        messages=[{"role": "user", "content": [block, {"type": "text", "text": _PROMPT}]}],
    )
    if resp.stop_reason != "end_turn":
        raise RuntimeError(f"AI read stopped: {resp.stop_reason}")
    return json.loads(next(b.text for b in resp.content if b.type == "text"))


def _name(s: str) -> str:
    # ponytail: dots/commas/spacing only ("PT. X" = "PT X"); a typo still makes a second row
    return " ".join(re.sub(r"[.,]", " ", s or "").upper().split())


def sync_folder(db, shipment, folder, exporter=None, fetch=None, read=parse,
                ask=ask) -> list[str]:
    """Read the folder's permits, store the soonest-ending one on the shipment,
    and add/renew import_permits rows. `exporter`: the exporter's top Drive folder
    name, the shipper when a permit names none. Returns report lines for changed rows."""
    fetch = fetch or doc_status._fetcher(folder)
    newest: dict[tuple, dict] = {}          # (shipper, consignee) -> its latest permit here
    for f in doc_status.list_files(folder):
        image = bool(_IMAGE.search(f.name))
        if f.folder != "root" or not f.ref or not (image or _PERMIT_PDF.search(f.name)):
            continue

        def produce(f=f, image=image):
            data = fetch(f.ref)
            if len(data) > doc_checks._MAX_PDF_BYTES:
                return None
            # cached even when it's no permit (is_permit false), so an image is read once
            return (None if image else read(data)) or ask(data, image)
        # ponytail: shares the scan's AI-read budget (20); later scans hit the cache
        data = doc_checks._cached(db, "permit:" + f.ref, f.modified, produce, False)
        consignee = _name((data or {}).get("consignee"))
        # reads cached before is_permit existed were NAFSA parses: permits
        if data and data.get("is_permit", True) and consignee \
                and _DATE.match(data.get("valid_until") or ""):
            # the exporter it names, else the exporter's folder (CKJ's BOC certificate names none)
            pair = (_name(data.get("shipper")) or _name(exporter) or shipment["exporter_code"],
                    consignee)
            if data["valid_until"] > newest.get(pair, {}).get("valid_until", ""):
                newest[pair] = data
    if not newest:
        return []
    soonest = min(newest, key=lambda k: newest[k]["valid_until"])
    if (newest[soonest]["valid_until"], soonest[1]) != (shipment["permit_until"],
                                                        shipment["permit_consignee"]):
        db.execute("UPDATE shipments SET permit_until=?, permit_consignee=? WHERE id=?",
                   (newest[soonest]["valid_until"], soonest[1], shipment["id"]))
    lines = []
    for (shipper, consignee), r in newest.items():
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
