"""Morning digest: one ntfy push at 07:00 WIB listing the active shipments that
need attention today — the same reminders the PWA shows on its cards:

* ETD 3 days away or less (BNCT's time when it lists the voyage)
* no container numbers with that ETD near
* the vessel has departed but documents are still open
* a draft saved from email with no OK / revisi after a day

ponytail: the PWA's voyage-vs-schedule checks (schedule passed, ETD gap, ship
running late, rhythm estimate) stay app-only; port them if the team asks.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from . import ntfy
from .bnct import _name_matches, _voyage_matches
from .vessel_monitor import state_of

WIB = timezone(timedelta(hours=7))
SEND_HOUR = 7                                          # WIB
DONE = ("final", "hardcopy_received")                  # PWA DONE_STATUSES
MAIL_DOC_CODE = {"peb": "peb_npe", "npe": "peb_npe", "coo": "coo", "phyto": "phyto",
                 "fumi": "fumi", "bl": "bl", "insurance": "insurance"}
_DAYS = ["Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _reading(mv) -> dict:
    try:
        return json.loads(mv["last_reading"] or "{}") or {}
    except (TypeError, ValueError):
        return {}


def _etd(date_iso, bnct_etd) -> datetime | None:
    """BNCT's "DD/MM/YYYY HH:MM" (WIB) when listed, else the workbook date at 23:59."""
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})", bnct_etd or "")
    try:
        if m:
            return datetime(int(m[3]), int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=WIB)
        if date_iso:
            return datetime.fromisoformat(date_iso[:10]).replace(hour=23, minute=59, tzinfo=WIB)
    except ValueError:
        pass
    return None


def _fmt(etd: datetime, has_time: bool, now: datetime) -> str:
    text = f"{_DAYS[etd.weekday()]} {etd.day} {_MONTHS[etd.month - 1]}" + (f" {etd:%H:%M}" if has_time else "")
    days = (etd.date() - now.date()).days
    return text + (" (lewat)" if etd < now else " (hari ini)" if days == 0
                   else " (besok)" if days == 1 else f" ({days} hari lagi)")


def build(db, now: datetime) -> tuple[str, str] | None:
    """(title, body) for the active shipments needing attention, soonest ETD
    first; None when there is nothing to say. `now` is timezone-aware."""
    now = now.astimezone(WIB)
    mvs = [m for m in db.query("SELECT * FROM monitored_vessels") if m["vessel_name"] and m["voyage"]]
    rows = []
    for s in db.query("SELECT * FROM shipments WHERE status='active'"):
        mv = next((m for m in mvs if s["vessel_name"] and s["voyage"]
                   and _name_matches(s["vessel_name"], m["vessel_name"])
                   and _voyage_matches(s["voyage"], m["voyage"])), None)
        r = _reading(mv) if mv else {}
        departed = bool(mv) and not r.get("found") and state_of(mv) == "departed"
        bnct_etd = r.get("etd") if r.get("found") else None
        etd = _etd(s["etd_belawan"], bnct_etd)
        soon = etd is not None and not departed and etd - now <= timedelta(days=3)
        notes = []
        items = db.query("SELECT code, title, status FROM action_items WHERE shipment_id=?", (s["id"],))
        open_docs = [i for i in items if i["status"] not in DONE]
        if etd and not departed and etd < now:
            notes.append("⚠ ETD sudah lewat, BNCT belum mencatat kapal berangkat — cek voyage")
        if departed and open_docs:
            notes.append(f"🚢 Kapal sudah berangkat — {len(open_docs)} dokumen belum selesai")
        if soon and not db.query("SELECT 1 FROM containers WHERE shipment_id=? "
                                 "AND TRIM(COALESCE(container_no,''))<>''", (s["id"],)):
            notes.append("📦 Belum ada nomor kontainer")
        newest = {}                                    # item code -> newest saved draft (UTC)
        for d in db.query("SELECT doc_type, decided_at FROM mail_queue WHERE shipment_id=? "
                          "AND status='saved' AND stage='draft'", (s["id"],)):
            code = MAIL_DOC_CODE.get(d["doc_type"])
            if code and d["decided_at"] and d["decided_at"] > newest.get(code, ""):
                newest[code] = d["decided_at"]
        for i in items:
            at = newest.get(i["code"])
            if i["status"] == "draft_received" and at:
                saved = datetime.fromisoformat(at.replace("Z", "")).replace(tzinfo=timezone.utc)
                if now - saved > timedelta(hours=24):
                    notes.append(f"⏰ {i['title']}: draft belum ditanggapi > 1 hari")
        if soon or notes:
            head = f"{s['exporter_code']}{s['sequence_number']}"
            if s["vessel_name"]:
                head += f" · {s['vessel_name']} {s['voyage'] or ''}".rstrip()
            if etd and not departed:
                head += f" · ETD {_fmt(etd, bool(bnct_etd), now)}"
            rows.append((etd or now + timedelta(days=999), head, notes))
    if not rows:
        return None
    rows.sort(key=lambda x: x[0])
    body = "\n".join(head + "".join(f"\n   {n}" for n in notes) for _, head, notes in rows)
    return f"Ringkasan pagi: {len(rows)} pengiriman perlu perhatian", body


def maybe_send(db, settings, now: datetime | None = None) -> bool:
    """Send today's digest once, at or after 07:00 WIB. Marked sent even when
    empty or ntfy is off, so a restart later in the day doesn't resend."""
    now = (now or datetime.now(timezone.utc)).astimezone(WIB)
    today = now.date().isoformat()
    if now.hour < SEND_HOUR or settings.get("digest_sent_on") == today:
        return False
    settings.set("digest_sent_on", today)
    msg = build(db, now)
    return bool(msg) and ntfy.publish(settings, *msg, kind="digest")
