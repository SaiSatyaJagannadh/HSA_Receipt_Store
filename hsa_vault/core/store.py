"""Thin app-facing layer: builds the Google clients once, reads through to Sheets,
mirrors into SQLite. Every page uses this instead of touching clients directly.
"""

import functools
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import streamlit as st
from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx

from . import cache, config, ledger
from .drive import DriveClient
from .models import (
    Contribution,
    Receipt,
    Reimbursement,
)
from .sheets import SheetsClient
from .util import audit, short_hash, slugify


# Namespaced so a cache key can never collide with a widget key. st.form("settings")
# against a bare st.session_state["settings"] raised
# StreamlitValueAssignmentNotAllowedError and took out the whole Settings page.
_SETTINGS = "_hsa_settings"
_CACHES = ("_hsa_receipts", "_hsa_reimbursements", "_hsa_contributions")


def settings() -> config.Settings:
    if _SETTINGS not in st.session_state:
        st.session_state[_SETTINGS] = config.load_settings()
    return st.session_state[_SETTINGS]


def reload_settings() -> config.Settings:
    st.session_state[_SETTINGS] = config.load_settings()
    clear()
    return st.session_state[_SETTINGS]


@st.cache_resource(show_spinner=False)
def _clients(credentials_json: str, sheet_id: str, folder_id: str):
    creds = config.build_credentials(credentials_json)
    return SheetsClient(sheet_id, creds), DriveClient(folder_id, creds)


def clients() -> tuple[SheetsClient, DriveClient]:
    s = settings()
    missing = s.ready()
    if missing:
        raise RuntimeError("Not configured yet — missing: " + ", ".join(missing))
    return _clients(s.google_credentials_json, s.sheet_id, s.drive_folder_id)


def connected() -> bool:
    return not settings().ready()


def clear() -> None:
    for key in _CACHES:
        st.session_state.pop(key, None)


_FLASH = "_hsa_flash"
_OFFLINE = "_hsa_offline_reason"


def offline_reason() -> str | None:
    """Why the receipts in hand came from the local cache, or None if they're live.

    Read, never popped: the banner has to survive every rerun that serves the same
    cached list, or the app silently presents stale data as current.
    """
    return st.session_state.get(_OFFLINE)


def flash(message: str) -> None:
    """Queue a confirmation to render *after* the next st.rerun().

    st.success() called immediately before st.rerun() never reaches the browser:
    the rerun discards the page mid-render. Every save therefore looked like a
    no-op, and pressing Save a second time then reported "Nothing changed",
    which read as the edit being rejected.
    """
    st.session_state[_FLASH] = message


def show_flash() -> None:
    if message := st.session_state.pop(_FLASH, None):
        st.success(message)


def show_offline() -> None:
    """Say so when the receipts on screen came from the cache instead of Sheets.

    Every page that reads receipts must call this. Only the dashboard did, so a
    dead token rendered the Receipts page as a plain "No receipts yet." — byte
    for byte what a brand-new empty vault looks like, on the one page you would
    open to check whether your receipts were still there. An empty read and a
    failed read must never look the same.
    """
    reason = offline_reason()
    if not reason:
        return
    # invalid_grant is not a network failure: Google was reached and refused the
    # stored token. Nothing recovers on its own and no save will go through, so
    # it needs a different instruction from "try again later".
    if "invalid_grant" in reason:
        st.error(
            "**Google sign-in has expired.** Google answered — it rejected the saved "
            "token — so nothing below is live, and saving will fail until it is "
            "renewed.\n\n"
            "Renew it: `python -m scripts.bootstrap_sheet`, then "
            "`python -m scripts.export_deploy_secrets` and paste the `[google_token]` "
            "block into the deployed app's secrets.\n\n"
            "If this comes back roughly every week, the cause is the Google Cloud "
            "OAuth consent screen still being in **Testing** — Google expires refresh "
            "tokens from a testing app after 7 days. Publishing the app to production "
            "is the actual fix; re-minting alone just restarts the clock."
        )
    else:
        st.error(f"Could not reach Google Sheets — showing the local cache. ({reason})")


# --- reads -----------------------------------------------------------------


def receipts(refresh: bool = False) -> list[Receipt]:
    """Sheets is authoritative. On failure, fall back to the local cache and say so."""
    if refresh:
        st.session_state.pop("_hsa_receipts", None)
    if "_hsa_receipts" in st.session_state:
        return st.session_state["_hsa_receipts"]
    try:
        sheets, _ = clients()
        rows = sheets.read_tab("receipts")
        items = [Receipt.from_row(r) for r in rows]
        # Describes the data now held, so a recovered read must retract the banner.
        st.session_state.pop(_OFFLINE, None)
    except Exception as exc:  # noqa: BLE001
        audit("store.read_failed", error=str(exc)[:300])
        items = cache.load(config.CACHE_PATH)
        st.session_state[_OFFLINE] = str(exc)
    else:
        # Mirroring is deliberately outside the try. Sheets already answered, so
        # these rows are live and authoritative; a failure writing the disposable
        # copy must not discard them and claim the app is offline. It did exactly
        # that when a new column outgrew the cache's table, hiding a receipt that
        # had in fact saved perfectly.
        try:
            cache.rebuild(config.CACHE_PATH, items)
        except Exception as exc:  # noqa: BLE001
            audit("cache.rebuild_failed", error=str(exc)[:300])
    st.session_state["_hsa_receipts"] = items
    return items


def reimbursements(refresh: bool = False) -> list[Reimbursement]:
    if refresh:
        st.session_state.pop("_hsa_reimbursements", None)
    if "_hsa_reimbursements" not in st.session_state:
        sheets, _ = clients()
        st.session_state["_hsa_reimbursements"] = [
            Reimbursement.from_row(r) for r in sheets.read_tab("reimbursements")
        ]
    return st.session_state["_hsa_reimbursements"]


def contributions(refresh: bool = False) -> list[Contribution]:
    if refresh:
        st.session_state.pop("_hsa_contributions", None)
    if "_hsa_contributions" not in st.session_state:
        sheets, _ = clients()
        st.session_state["_hsa_contributions"] = [
            Contribution.from_row(r) for r in sheets.read_tab("contributions")
        ]
    return st.session_state["_hsa_contributions"]


# --- writes ----------------------------------------------------------------

_write_lock = threading.Lock()


def _uninterrupted(fn):
    """Run a Drive-then-Sheets operation to completion once it has started.

    Streamlit stops a running script at its next session_state access whenever the
    user clicks anything else, closes the tab or double-clicks Save. `clients()`
    and `clear()` both touch session_state, so a stop landed between the upload and
    the row: files in Drive, nothing in the Sheet, and no error, because the stop is
    a BaseException. Streamlit only interrupts its own script thread, so the work
    happens on another one.

    The lock makes a second click wait for the first. Never call one decorated
    function from another: it would deadlock.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ctx = get_script_run_ctx(suppress_warning=True)

        def work():
            if ctx:
                add_script_run_ctx(ctx=ctx)
            with _write_lock:
                return fn(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(work).result()

    return wrapper


def _refuse_refiled(receipt: Receipt) -> None:
    """The page checked for duplicates before the lock; a double-click files the
    same receipt while this one waits, and two rows is the same dollars twice."""
    if ledger.is_duplicate(receipts(refresh=True), receipt.file_hash):
        raise ValueError(
            "this receipt was already filed, probably by an earlier click. "
            "Nothing was saved twice."
        )


def save_receipt(receipt: Receipt) -> None:
    sheets, _ = clients()
    sheets.upsert_row("receipts", receipt.to_row())
    clear()


def save_reimbursement(reimbursement: Reimbursement) -> None:
    sheets, _ = clients()
    sheets.upsert_row("reimbursements", reimbursement.to_row())
    st.session_state.pop("_hsa_reimbursements", None)


class PartialReimbursement(RuntimeError):
    """The withdrawal was recorded but not every receipt it covers was marked.

    Carries how far it got so the caller can say so instead of guessing.
    """

    def __init__(self, applied: int, total: int, cause: Exception):
        super().__init__(str(cause))
        self.applied = applied
        self.total = total
        self.cause = cause


def record_reimbursement(
    record: Reimbursement,
    allocations: list[tuple[Receipt, Decimal, bool]],
    when: date,
) -> int:
    """Write a withdrawal and mark the receipts it covers. Returns receipts marked.

    Sheets has no transaction, so a failure part-way through is always possible and
    the write order decides which half survives.

    The withdrawal row goes first on purpose. A crash after it leaves the money on
    record with some receipts not yet marked, so the claimable balance reads too
    high and the gap is visible in the withdrawal history. The reverse — receipts
    marked with no withdrawal row — drops the balance with nothing anywhere saying
    where the money went, and a later reimbursement run would happily claim the
    same dollars again.
    """
    save_reimbursement(record)
    applied = 0
    for receipt, amount, fully in allocations:
        # apply_allocation mutates in place, so a failed write would otherwise
        # leave an in-memory receipt claiming to be reimbursed when the Sheet says
        # it is not — and the session cache would serve that until the next
        # refresh, reading the balance too LOW. Undo the mutation on failure so
        # memory never gets ahead of what was actually persisted.
        before = (
            receipt.reimbursement_amount,
            receipt.reimbursement_date,
            receipt.reimbursed,
            receipt.edit_history,
        )
        try:
            ledger.apply_allocation(receipt, amount, fully, when)
            save_receipt(receipt)
        except Exception as exc:  # noqa: BLE001
            (
                receipt.reimbursement_amount,
                receipt.reimbursement_date,
                receipt.reimbursed,
                receipt.edit_history,
            ) = before
            clear()  # force the next read to come from Sheets, not this half-applied list
            raise PartialReimbursement(applied, len(allocations), exc) from exc
        applied += 1
    return applied


def save_contribution(contribution: Contribution) -> None:
    sheets, _ = clients()
    sheets.append_row("contributions", contribution.to_row())
    st.session_state.pop("_hsa_contributions", None)


def canonical_filename(receipt: Receipt, original_name: str) -> str:
    """YYYY-MM-DD__Provider__Amount__hash.ext"""
    ext = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else "bin"
    day = receipt.service_date.isoformat() if receipt.service_date else "undated"
    amount = f"{receipt.amount:.2f}" if receipt.amount is not None else "unknown"
    return f"{day}__{slugify(receipt.provider)}__{amount}__{short_hash(receipt.file_hash)}.{ext}"


@_uninterrupted
def commit_receipt(
    receipt: Receipt,
    original_bytes: bytes,
    original_name: str,
    extra_pages: list[tuple[bytes, str]] | None = None,
) -> Receipt:
    """Upload original bytes to Drive, then append the index row.

    `extra_pages` are the remaining photos of a receipt shot in several parts.
    Each is uploaded unmodified alongside the first and recorded on the same row,
    so one paper receipt stays one record instead of becoming N of them — and so
    a two-page receipt cannot be half-archived or half-counted.

    If the Sheets write fails after a successful upload, the Drive files are left
    in place and detected as orphans on next launch (see `find_orphans`).
    """
    _refuse_refiled(receipt)
    _, drive = clients()
    folder = _home_folder(drive, receipt)
    filename = canonical_filename(receipt, original_name)
    audit("commit.upload_start", receipt_id=receipt.receipt_id, filename=filename)
    uploaded = drive.upload(original_bytes, filename, folder)
    receipt.drive_file_id = uploaded["id"]
    receipt.drive_link = uploaded.get("webViewLink", "")
    # Uploaded before the row is written, same as page 1: a failure here leaves
    # orphans that Bulk Import can adopt, never a row pointing at files that do
    # not exist.
    receipt.extra_file_ids = [
        drive.upload(data, f"p{n}__{canonical_filename(receipt, name)}", folder)["id"]
        for n, (data, name) in enumerate(extra_pages or [], start=2)
    ]
    save_receipt(receipt)
    audit(
        "commit.done",
        receipt_id=receipt.receipt_id,
        drive_file_id=receipt.drive_file_id,
        extra_pages=len(receipt.extra_file_ids),
    )
    return receipt


def _all_file_ids(receipt: Receipt) -> list[str]:
    return [i for i in [receipt.drive_file_id, *receipt.extra_file_ids] if i]


@_uninterrupted
def attach_pages(receipt: Receipt, pages: list[tuple[bytes, str]], reason: str = "") -> Receipt:
    """Add more photos to a receipt that is already filed.

    You rarely notice the second half of a receipt is missing until you are
    looking at the record. Without this the only route was to archive and
    re-upload, which changes the receipt_id every withdrawal already points at.

    Uploads first, records after: a failure leaves an unindexed file that Bulk
    Import can adopt, never a row citing a file that was never stored.

    A receipt with no files at all — one typed in by hand on the Manual entry
    page — gets its first attachment as page *one*, not as an extra page.
    `drive_file_id` and `drive_link` back the Drive link, the packet's first
    image and the ZIP filename, so filing them under `extra_file_ids` would
    leave the receipt still reading as "no image" after its original had in
    fact been stored.
    """
    if not pages:
        return receipt
    _, drive = clients()
    folder = drive.archive_folder() if receipt.deleted else _home_folder(drive, receipt)
    new_ids = []
    for n, (data, name) in enumerate(pages, start=len(_all_file_ids(receipt)) + 1):
        canonical = canonical_filename(receipt, name)
        uploaded = drive.upload(data, canonical if n == 1 else f"p{n}__{canonical}", folder)
        if n == 1:
            receipt.drive_file_id = uploaded["id"]
            receipt.drive_link = uploaded.get("webViewLink", "")
        else:
            new_ids.append(uploaded["id"])
    receipt.extra_file_ids = [*receipt.extra_file_ids, *new_ids]
    receipt.record_edit(
        {"extra_file_ids": len(receipt.extra_file_ids)}, note=reason or "pages attached"
    )
    save_receipt(receipt)
    audit("receipt.pages_attached", receipt_id=receipt.receipt_id, added=len(new_ids))
    return receipt


class LastPage(ValueError):
    """Refusing to detach the only page a receipt has."""


@_uninterrupted
def detach_page(receipt: Receipt, file_id: str, reason: str = "") -> Receipt:
    """Remove one page from a receipt — for the photo that was simply wrong.

    Consistent with everything else here, the file is moved to `_archive/` and
    never hard-deleted, so a mis-click costs a move rather than the evidence.

    Removing page one promotes the next page in its place, since `drive_file_id`
    is what the Drive link, the audit packet's first image and the ZIP filename
    all key off. Detaching the *only* page is refused: a receipt with no document
    is exactly the state this vault exists to prevent, and archiving the whole
    receipt is the operation that was actually meant.
    """
    pages = _all_file_ids(receipt)
    if file_id not in pages:
        raise ValueError("that page does not belong to this receipt")
    if len(pages) == 1:
        raise LastPage(
            "This is the receipt's only page. Archive the whole receipt instead — "
            "a receipt with no document proves nothing."
        )

    _, drive = clients()
    drive.move(file_id, drive.archive_folder())

    if file_id == receipt.drive_file_id:
        promoted, *rest = receipt.extra_file_ids
        receipt.drive_file_id = promoted
        receipt.extra_file_ids = rest
        # The link is what the Receipts page and the packet's fallback text show;
        # leaving it pointing at the detached file is worse than having none.
        try:
            receipt.drive_link = drive.metadata(promoted).get("webViewLink", "")
        except Exception:  # noqa: BLE001
            receipt.drive_link = ""
    else:
        receipt.extra_file_ids = [i for i in receipt.extra_file_ids if i != file_id]

    receipt.record_edit(
        {"extra_file_ids": len(receipt.extra_file_ids)}, note=reason or "page detached"
    )
    save_receipt(receipt)
    audit("receipt.page_detached", receipt_id=receipt.receipt_id, file_id=file_id)
    return receipt


@_uninterrupted
def adopt_receipt(receipt: Receipt, drive_file_id: str, original_name: str) -> Receipt:
    """Index a file that is already in Drive: rename it canonically, move it into
    its year folder, then append the row. Used by Bulk Import and orphan repair —
    the bytes are never re-uploaded."""
    _refuse_refiled(receipt)
    _, drive = clients()
    filename = canonical_filename(receipt, original_name)
    updated = drive.rename(drive_file_id, filename)
    drive.move(drive_file_id, _home_folder(drive, receipt))
    receipt.drive_file_id = drive_file_id
    receipt.drive_link = updated.get("webViewLink", "")
    save_receipt(receipt)
    _forget_orphans()
    audit("adopt.done", receipt_id=receipt.receipt_id, drive_file_id=drive_file_id)
    return receipt


def _home_folder(drive: DriveClient, receipt: Receipt) -> str:
    year = receipt.tax_year or (receipt.service_date.year if receipt.service_date else 0) or 1970
    return drive.year_folder(year)


@_uninterrupted
def archive_receipt(receipt: Receipt, reason: str = "") -> Receipt:
    """Soft delete: flag the row and move the file to _archive. Never hard-deleted."""
    _, drive = clients()
    # Every page moves, or an archived two-page receipt leaves half its evidence
    # sitting in the year folder.
    for file_id in _all_file_ids(receipt):
        drive.move(file_id, drive.archive_folder())
    receipt.deleted = True
    receipt.record_edit({"deleted": True}, note=reason or "archived")
    save_receipt(receipt)
    audit("receipt.archived", receipt_id=receipt.receipt_id, reason=reason)
    return receipt


@_uninterrupted
def restore_receipt(receipt: Receipt, reason: str = "") -> Receipt:
    """Undo an archive: clear the flag and move the file back to its year folder.

    Archiving was always reversible in the data model — `deleted` is a flag and the
    file only moves to `_archive/` — but nothing exposed the reverse, so a mis-click
    was effectively permanent from inside the app.
    """
    _, drive = clients()
    for file_id in _all_file_ids(receipt):
        drive.move(file_id, _home_folder(drive, receipt))
    receipt.deleted = False
    receipt.record_edit({"deleted": False}, note=reason or "restored")
    save_receipt(receipt)
    audit("receipt.restored", receipt_id=receipt.receipt_id, reason=reason)
    return receipt


# --- integrity -------------------------------------------------------------


def _forget_orphans() -> None:
    """Make the dashboard look again instead of repeating a repaired warning."""
    st.session_state.pop("_hsa_orphans_checked", None)
    st.session_state.pop("_hsa_orphans", None)


def find_orphans() -> list[dict]:
    """Drive files with no matching row in the Sheet — i.e. a half-finished save.

    An orphan whose bytes match a filed document carries that document's name as
    `copy_of`. It is a leftover from a save that was retried, and importing it
    would claim the same expense twice.
    """
    _, drive = clients()
    # Extra pages are indexed too — otherwise page 2 of every multi-page
    # receipt is reported as an orphan on every launch, forever.
    indexed = {i for r in receipts() for i in _all_file_ids(r)}
    files = drive.list_all_receipt_files()
    filed = {f["md5Checksum"]: f["name"] for f in files if f["id"] in indexed and f.get("md5Checksum")}
    return [
        {**f, "copy_of": filed.get(f.get("md5Checksum"))} for f in files if f["id"] not in indexed
    ]


@_uninterrupted
def archive_orphan_copies() -> int:
    """Move orphans that duplicate a filed document to `_archive/`. Never deletes."""
    receipts(refresh=True)
    if reason := offline_reason():
        raise RuntimeError(f"could not read the live index ({reason})")
    copies = [f for f in find_orphans() if f["copy_of"]]
    _, drive = clients()
    for f in copies:
        drive.move(f["id"], drive.archive_folder())
    _forget_orphans()
    audit("orphans.copies_archived", count=len(copies))
    return len(copies)


def rebuild_cache() -> int:
    return cache.rebuild(config.CACHE_PATH, receipts(refresh=True))
