"""A click elsewhere, a closed tab or a double-click stops a running script at its next
session_state access. That used to land between the Drive upload and the Sheet write,
leaving files with no row and no error (the stop is a BaseException).
"""

import pytest
from streamlit.testing.v1 import AppTest

from core import config, store
from core.models import RECEIPT_COLUMNS

SCRIPT = """
from datetime import date, datetime, timezone
from decimal import Decimal
from core import store
from core.models import Receipt

r = Receipt(file_hash="h1", service_date=date(2026, 9, 11), provider="Quest",
            upload_date=datetime.now(timezone.utc), amount=Decimal("111.85"),
            category="Other", payment_method="out_of_pocket")
store.{call}
"""


class Sheets:
    def __init__(self):
        self.rows = []

    def read_tab(self, tab):
        return [dict(r) for r in self.rows]

    def upsert_row(self, tab, row):
        self.rows.append(dict(zip(RECEIPT_COLUMNS, row)))


class Drive:
    """Every Drive call asks Streamlit to stop the script, as a stray click would."""

    def __init__(self):
        self.files = []
        self.moved = []

    def _interrupt(self):
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        if ctx := get_script_run_ctx(suppress_warning=True):
            ctx.script_requests.request_stop()

    def year_folder(self, year):
        return str(year)

    def archive_folder(self):
        return "_archive"

    def upload(self, data, name, folder):
        self._interrupt()
        self.files.append({"id": f"f{len(self.files)}", "name": name})
        return self.files[-1]

    def rename(self, file_id, name):
        self._interrupt()
        return {}

    def move(self, file_id, folder):
        self.moved.append((file_id, folder))

    def list_all_receipt_files(self):
        return [dict(f) for f in self.files]


@pytest.fixture
def google(monkeypatch, tmp_path):
    sheets, drive = Sheets(), Drive()
    settings = config.Settings()
    monkeypatch.setattr(type(settings), "ready", lambda self: [])
    monkeypatch.setattr(config, "load_settings", lambda: settings)
    monkeypatch.setattr(config, "CACHE_PATH", tmp_path / "cache.sqlite")
    # Not store.clients: reading settings from session state is the interrupt point.
    monkeypatch.setattr(store, "_clients", lambda *a: (sheets, drive))
    return sheets, drive


def run(call):
    AppTest.from_string(SCRIPT.format(call=call), default_timeout=20).run()


@pytest.mark.parametrize(
    "call",
    [
        'commit_receipt(r, b"1", "a.jpg", extra_pages=[(b"2", "b.jpg")])',
        'attach_pages(r, [(b"1", "a.jpg")])',
        'adopt_receipt(r, "loose", "a.jpg")',
    ],
)
def test_an_interrupted_save_still_writes_its_row(google, call):
    sheets, _ = google
    run(call)
    assert len(sheets.rows) == 1


def test_a_second_click_files_nothing_twice(google):
    sheets, drive = google
    run('commit_receipt(r, b"1", "a.jpg")')
    run('commit_receipt(r, b"1", "a.jpg")')
    assert len(sheets.rows) == 1
    assert len(drive.files) == 1


def test_only_orphans_that_copy_a_filed_document_are_archived(google):
    _, drive = google
    run('commit_receipt(r, b"1", "a.jpg")')
    drive.files[0]["md5Checksum"] = "same"
    drive.files += [
        {"id": "copy", "name": "copy.jpg", "md5Checksum": "same"},
        {"id": "real", "name": "real.jpg", "md5Checksum": "other"},
        {"id": "unknown", "name": "unknown.jpg"},
    ]
    run("archive_orphan_copies()")
    assert drive.moved == [("copy", "_archive")]


def test_copies_stay_put_when_the_index_cannot_be_read(google, monkeypatch):
    sheets, drive = google
    run('commit_receipt(r, b"1", "a.jpg")')
    drive.files[0]["md5Checksum"] = "same"
    drive.files.append({"id": "copy", "name": "copy.jpg", "md5Checksum": "same"})
    monkeypatch.setattr(sheets, "read_tab", lambda tab: 1 / 0)
    run("archive_orphan_copies()")
    assert drive.moved == []
