"""Import permit expiry reminder: once a day at 09:00 WIB, one notification
(in-app + ntfy) for each permit whose valid_until is a month away or less and
hasn't been reminded about for that date yet."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone

from . import ntfy
from .notifications import NotificationStore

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
