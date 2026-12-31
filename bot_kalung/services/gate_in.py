"""Gate-in proof: a screenshot of the BNCT Container Search window (the card,
its details and the Handling History), saved into the container's photo folder.

The poll's HTTP read says a container is in (status 50+), but that window only
exists in a browser, so a headless Chromium (Playwright) drives the portal the
way a person would. Saved under Foto/<the container's subfolder>, or loose in
Foto/ when the photos aren't split per container. `containers.gate_in_ref`
marks it done, so a failed try (portal down, no Foto folder yet) retries on the
next poll and a saved one is never taken twice.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from . import bnct, drive_api

log = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))
PREFIX = "GATE IN"           # doc_checks' photo check skips these files
MAX_PER_POLL = 5             # ponytail: 1-CPU VM, a backlog drains over a few polls
_CARD = '#container-list [onclick^="containerDetail"]'


def _norm(value) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def target_folder(shipment_folder, container_no):
    """The container's Foto subfolder, else Foto/ itself, else None (no Foto yet)."""
    foto = next((c for c in shipment_folder.iterdir()
                 if c.is_dir() and c.name.strip().lower() == "foto"), None)
    if foto is None:
        return None
    number = _norm(container_no)
    return next((d for d in foto.iterdir()
                 if d.is_dir() and number and number in _norm(d.name)), foto)


def file_name(container_no: str, now: datetime) -> str:
    return f"{PREFIX} {container_no} {now.astimezone(WIB):%d-%m-%Y}.png"


def capture(page, container_no, site, vessel, voyage) -> bytes:
    """Search the container on `page` and return the window as a PNG — the
    header and body, cropped to what a person would screenshot."""
    page.goto(bnct.LOGIN_URL, wait_until="networkidle")
    page.evaluate("containerSearch()")
    page.wait_for_selector("#containerNo")
    if site == "TPKB":
        page.evaluate("changeSiteContainerSearch('TPKB')")
    page.fill("#containerNo", container_no)
    page.evaluate("searchContainer()")
    page.wait_for_selector(_CARD)
    cards = bnct.parse_containers(page.inner_html("#container-list"), site)
    pick = bnct.match_container(cards, vessel, voyage) or cards[0]
    page.locator(_CARD).nth(cards.index(pick)).click()
    page.wait_for_selector("#handling-list *")
    page.wait_for_function("document.querySelector('#btn-handling').innerHTML === ''")
    page.mouse.move(0, 0)            # no hover highlight on the cards
    head = page.locator(".bootbox .modal-header").bounding_box()
    body = page.locator(".bootbox .modal-body").bounding_box()
    return page.screenshot(clip={"x": head["x"], "y": head["y"], "width": head["width"],
                                 "height": body["y"] + body["height"] - head["y"]})


def _upload(drive, folder, container_no: str, name: str, png: bytes) -> str:
    """Into `folder` as the signed-in user; an existing copy (a save whose DB write
    failed) is reused instead of duplicated."""
    from googleapiclient.http import MediaInMemoryUpload

    there = drive.files().list(
        q=f"'{folder.id}' in parents and trashed=false and name contains '{PREFIX}'",
        fields="files(id,name)", supportsAllDrives=True,
        includeItemsFromAllDrives=True).execute().get("files", [])
    same = next((f for f in there if container_no in f["name"]), None)
    if same:
        return f"{drive_api.REF_PREFIX}{same['id']}"
    made = drive.files().create(
        body={"name": name, "parents": [folder.id]},
        media_body=MediaInMemoryUpload(png, mimetype="image/png"),
        fields="id", supportsAllDrives=True).execute()
    return f"{drive_api.REF_PREFIX}{made['id']}"


def save_pending(db, container_ids, resolver, drive, now=None, open_page=None) -> list[str]:
    """Screenshot + save each of `container_ids` that is in (status 50+) and has no
    gate_in_ref yet. Returns report lines. `open_page` (tests) is a context
    manager yielding a page; by default a headless Chromium."""
    if not container_ids:
        return []
    marks = ",".join("?" * len(container_ids))
    rows = [r for r in db.query(
        "SELECT c.id, c.container_no, c.last_site, c.last_status_code, "
        "       s.folder_path, s.vessel_name, s.voyage "
        "FROM containers c JOIN shipments s ON s.id = c.shipment_id "
        f"WHERE c.gate_in_ref IS NULL AND c.id IN ({marks})", tuple(container_ids))
        if bnct.is_container_done(r["last_status_code"]) and r["folder_path"]]
    # The folder first: no Foto yet means no browser launch at all.
    todo = []
    for r in rows:
        try:
            folder = target_folder(resolver(r["folder_path"]), r["container_no"])
        except Exception:      # noqa: BLE001 - one bad folder must not stop the rest
            log.exception("gate-in: folder lookup failed for %s", r["container_no"])
            continue
        if folder is not None:
            todo.append((r, folder))
    todo = todo[:MAX_PER_POLL]
    if not todo:
        return []
    now = now or datetime.now(timezone.utc)
    report = []
    with (open_page or _BrowserPage)() as page:
        for r, folder in todo:
            try:
                png = capture(page, r["container_no"], r["last_site"] or "PTP",
                              r["vessel_name"] or "", r["voyage"] or "")
                name = file_name(r["container_no"], now)
                ref = _upload(drive, folder, r["container_no"], name, png)
                db.execute("UPDATE containers SET gate_in_ref=?, gate_in_error=NULL WHERE id=?",
                           (ref, r["id"]))
                report.append(f"{folder.name}/{name}")
            except Exception as exc:      # noqa: BLE001 - retried next poll
                log.warning("gate-in: %s not saved, retrying next poll (%s)",
                            r["container_no"], exc)
                db.execute("UPDATE containers SET gate_in_error=? WHERE id=?",
                           (str(exc)[:300] or type(exc).__name__, r["id"]))
    return report


class _BrowserPage:
    """A headless Chromium page for one batch, closed afterwards."""

    def __enter__(self):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()
        page = self._browser.new_page(viewport={"width": 1680, "height": 970})
        page.set_default_timeout(45_000)      # 1-CPU VM
        return page

    def __exit__(self, *exc):
        self._browser.close()
        self._pw.stop()
