"""
Sales Arrangement (SA) collection.

SRPE's Map API (getMapDevResultById) returns a ``salesArrangements`` list for
each development, next to the brochure / price list / transaction files. This
module keeps every SA PDF:

* Tracking lives in its own tab, ``sales arrangements``, of the devm
  spreadsheet: a long table, one row per SA file. The tab is created with a
  header row the first time it is needed. Existing rows are never edited.
* A file is "new" when its SRPE file id is not yet in that tab. New files are
  downloaded, uploaded to Drive (``Sales Arrangements/<development>`` under the
  run folder), and appended as rows.
* The devm sheets and the SB/RT/PO change detection are not touched.

Env:
  HKRE_COLLECT_SALES_ARRANGEMENTS=0   turn SA collection off (default on)
  HKRE_SA_MAX_FILES_PER_RUN=N         cap on SA downloads per run (default 500;
                                      0 = no cap). The local backfill script
                                      ignores this cap.
"""

import os
import time
from datetime import datetime
from pathlib import Path

import requests

from src.google_services import get_or_create_drive_folder, update_log, upload_file_to_gdrive
from src.scraping.diagnostics import get_logger
from src.scraping.file_download import upload_pdf_with_retry

_log = get_logger("sales_arrangements")

SA_TAB_NAME = "sales arrangements"
SA_HEADERS = [
    "dev_id",
    "version",
    "development_name",
    "phase_no",
    "phase_name",
    "sa_file_id",
    "serial_no",
    "file_name",
    "date_of_printing",
    "submission_time",
    "file_size_kb",
    "drive_file_id",
    "drive_link",
    "collected_date",
]
SA_FILE_ID_COL = SA_HEADERS.index("sa_file_id") + 1  # 1-based for gspread

_DOWNLOAD_HEADERS = {
    "Referer": "https://www.srpe.gov.hk/opip/selected_dev_all_development",
    "Origin": "https://www.srpe.gov.hk",
    "User-Agent": "Mozilla/5.0",
}

_FLUSH_EVERY = 25  # append to the sheet at least this often (resume safety)


def sa_collection_enabled() -> bool:
    v = os.getenv("HKRE_COLLECT_SALES_ARRANGEMENTS", "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def sa_max_files_per_run_from_env(default: int = 500):
    raw = os.getenv("HKRE_SA_MAX_FILES_PER_RUN", "").strip()
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        return default
    return None if n <= 0 else n


def _one_line(val) -> str:
    return " ".join(str(val or "").split())


def _date_only(val) -> str:
    """'2025-08-08T00:00:00.000+08:00' -> '2025-08-08'."""
    s = str(val or "").strip()
    return s[:10] if len(s) >= 10 else s


def _datetime_str(val) -> str:
    """'2025-08-08T13:34:02.000+08:00' -> '2025-08-08 13:34:02' (HKT as given)."""
    s = str(val or "").strip()
    if len(s) >= 19 and s[10] == "T":
        return f"{s[:10]} {s[11:19]}"
    return s


def _kb(size) -> str:
    try:
        return str(round(int(size) / 1024))
    except (TypeError, ValueError):
        return ""


class SalesArrangementCollector:
    """
    Collects new SA files for developments, one development at a time.

    spreadsheet  – gspread Spreadsheet (the devm spreadsheet)
    drive_service – Drive v3 service used for uploads
    docs         – Docs log handle (may be None)
    max_files    – cap on downloads for this collector's lifetime (None = no cap)
    keep_local   – keep downloaded PDFs under data/<version>/sales arrangements/
    dry_run      – only count what would be collected; no download/upload/sheet write
    deadline     – epoch seconds after which no further file is started (None = no limit)
    """

    def __init__(
        self,
        spreadsheet,
        drive_service,
        docs=None,
        max_files=None,
        keep_local=False,
        dry_run=False,
        download_sleep=2.0,
        deadline=None,
    ):
        self.spreadsheet = spreadsheet
        self.drive_service = drive_service
        self.docs = docs
        self.max_files = max_files
        self.keep_local = keep_local
        self.dry_run = dry_run
        self.download_sleep = download_sleep
        self.deadline = deadline

        self.version = "non-t18m"
        self._parent_folder_id = None
        self._sa_root_folder_id = None
        self._sa_csv_folder_id = None
        self._dev_folder_ids = {}
        self._csv_folder_name = "Sales Arrangements CSV"

        self.converted = 0
        self.convert_failed = 0
        self.downloaded = 0
        self.failed = 0
        self.cap_reached = False

        self.sheet = self._get_or_create_tab()
        self.known_ids = self._load_known_ids()
        _log.info("SA tab: %s file ids already collected", len(self.known_ids))

    # ------------------------------------------------------------------
    # Sheet
    # ------------------------------------------------------------------
    def _get_or_create_tab(self):
        try:
            return self.spreadsheet.worksheet(SA_TAB_NAME)
        except Exception as exc:  # gspread.WorksheetNotFound
            if exc.__class__.__name__ != "WorksheetNotFound":
                raise
        if self.dry_run:
            _log.info("SA tab '%s' does not exist yet (dry run: not creating it)", SA_TAB_NAME)
            return None
        ws = self.spreadsheet.add_worksheet(
            title=SA_TAB_NAME, rows=1000, cols=len(SA_HEADERS)
        )
        ws.update([SA_HEADERS], "A1", value_input_option="RAW")
        ws.freeze(rows=1)
        _log.info("Created SA tab '%s'", SA_TAB_NAME)
        return ws

    def _load_known_ids(self) -> set:
        if self.sheet is None:
            return set()
        col = self.sheet.col_values(SA_FILE_ID_COL)
        return {str(v).strip() for v in col[1:] if str(v).strip()}

    def _append(self, rows):
        if not rows or self.sheet is None:
            return
        for attempt in range(3):
            try:
                self.sheet.append_rows(rows, value_input_option="RAW")
                return
            except Exception as exc:
                _log.warning("SA sheet append failed (attempt %s): %s", attempt + 1, exc)
                time.sleep(2 ** (attempt + 2))
        raise RuntimeError(f"Could not append {len(rows)} SA rows to sheet")

    # ------------------------------------------------------------------
    # Drive
    # ------------------------------------------------------------------
    def set_run_context(self, version: str, parent_folder_id: str):
        """
        Parent folder of the uploads. PDFs go to <parent>/<folder_name>/ when
        collect() is given a folder name (the weekly job: the development's
        own folder, shared with its price lists and registers), otherwise to
        <parent>/Sales Arrangements/<development> [devId]/ (the backfill).
        """
        self.version = version
        if parent_folder_id != self._parent_folder_id:
            self._parent_folder_id = parent_folder_id
            self._sa_root_folder_id = None
            self._sa_csv_folder_id = None
            self._dev_folder_ids = {}

    def _dev_folder(self, dev_name: str, dev_id: str, folder_name: str = None) -> str:
        if folder_name:
            key = ("shared", folder_name)
            if key not in self._dev_folder_ids:
                self._dev_folder_ids[key] = get_or_create_drive_folder(
                    folder_name, self._parent_folder_id, self.drive_service
                )
            return self._dev_folder_ids[key]
        label = f"{dev_name} [{dev_id}]" if dev_name else f"devId {dev_id}"
        if label in self._dev_folder_ids:
            return self._dev_folder_ids[label]
        if self._sa_root_folder_id is None:
            self._sa_root_folder_id = get_or_create_drive_folder(
                "Sales Arrangements", self._parent_folder_id, self.drive_service
            )
        fid = get_or_create_drive_folder(label, self._sa_root_folder_id, self.drive_service)
        self._dev_folder_ids[label] = fid
        return fid

    def _convert_and_upload_csv(self, pdf_path, fname, dev_id):
        """
        Parse the SA PDF into <code>.csv and upload it to
        <run folder>/Sales Arrangements/ (flat, like Prices and
        Transactions; "Sales Arrangements CSV" in the backfill, where
        "Sales Arrangements" holds the PDFs). Never raises: a conversion
        problem must not stop the PDF collection.
        """
        if os.getenv("HKRE_SA_CONVERT", "1").strip() in ("0", "false", "no"):
            return False
        csv_path = Path(pdf_path).with_suffix(".csv")
        try:
            from src.converters.sales_arrangement_parser import convert_pdf_to_csv

            info = convert_pdf_to_csv(str(pdf_path), str(csv_path), dev_id=dev_id)
            how = (info or {}).get("text_method", "text")
            if how == "ocr":
                update_log(self.docs, f"SA CSV for {fname}: pages without text were read by OCR\n")
            elif how == "needs_ocr":
                update_log(self.docs, f"SA CSV for {fname}: pages without text could not be read (needs OCR)\n")
            if self._sa_csv_folder_id is None:
                self._sa_csv_folder_id = get_or_create_drive_folder(
                    self._csv_folder_name, self._parent_folder_id, self.drive_service
                )
            upload_file_to_gdrive(str(csv_path), csv_path.name, self.drive_service, self._sa_csv_folder_id)
            self.converted += 1
            return True
        except Exception as exc:
            self.convert_failed += 1
            _log.warning("SA CSV conversion failed for %s: %s", fname, exc)
            update_log(self.docs, f"SA CSV conversion failed for {fname}: {exc}\n")
            return False
        finally:
            try:
                if csv_path.exists():
                    csv_path.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Per development
    # ------------------------------------------------------------------
    def new_files(self, sa_files):
        return [
            f for f in (sa_files or [])
            if f.get("file_id") and str(f["file_id"]) not in self.known_ids
        ]

    def collect(self, dev_id, devm: dict, sa_files, folder_name: str = None) -> int:
        """
        Download, upload and record SA files of one development that are not
        yet in the SA tab. Returns the number of files collected.

        folder_name: name of the development's folder in the run folder, as
        used for its price lists and registers; the PDFs go there. Without it
        they go to Sales Arrangements/<development> [devId]/.
        """
        todo = self.new_files(sa_files)
        if not todo:
            return 0
        dev_name = _one_line(devm.get("name"))
        if self.dry_run:
            _log.info("[dry run] devId %s %s: %s new SA files", dev_id, dev_name, len(todo))
            for f in todo:
                self.known_ids.add(str(f["file_id"]))
            self.downloaded += len(todo)
            return len(todo)

        if self.max_files is not None and self.downloaded >= self.max_files:
            if not self.cap_reached:
                self.cap_reached = True
                update_log(
                    self.docs,
                    f"Sales arrangements: per-run cap of {self.max_files} files reached; "
                    "the rest will be collected next run.\n",
                )
            return 0

        update_log(self.docs, f"Sales arrangements: {len(todo)} new file(s)\n")
        folder_id = self._dev_folder(dev_name, str(dev_id), folder_name)
        csv_folder_name = "Sales Arrangements" if folder_name else "Sales Arrangements CSV"
        if csv_folder_name != self._csv_folder_name:
            self._csv_folder_name = csv_folder_name
            self._sa_csv_folder_id = None
        local_dir = Path(__file__).resolve().parents[2] / "data" / self.version / "sales arrangements"
        local_dir.mkdir(parents=True, exist_ok=True)

        pending_rows = []
        collected = 0
        for f in todo:
            if self.max_files is not None and self.downloaded >= self.max_files:
                break
            if self.deadline and time.time() >= self.deadline:
                break
            row = self._collect_one(dev_id, devm, f, folder_id, local_dir)
            if row is None:
                self.failed += 1
                continue
            pending_rows.append(row)
            self.known_ids.add(str(f["file_id"]))
            self.downloaded += 1
            collected += 1
            if len(pending_rows) >= _FLUSH_EVERY:
                self._append(pending_rows)
                pending_rows = []
            time.sleep(self.download_sleep)

        self._append(pending_rows)
        return collected

    def _collect_one(self, dev_id, devm, f, folder_id, local_dir):
        url = f.get("download_url")
        fname = f.get("file_name") or f"{f.get('file_id')}SA.pdf"
        if not url:
            update_log(self.docs, f"No download URL for SA {fname}; skipping.\n")
            return None
        path = local_dir / fname
        try:
            resp = requests.get(url, headers=_DOWNLOAD_HEADERS, timeout=120)
            resp.raise_for_status()
            if not resp.content.startswith(b"%PDF"):
                raise ValueError("response is not a PDF")
            path.write_bytes(resp.content)
        except Exception as exc:
            update_log(self.docs, f"SA download failed for {fname}: {exc}. Skipping.\n")
            return None

        drive_id = upload_pdf_with_retry(str(path), fname, self.drive_service, folder_id)
        if not drive_id:
            update_log(self.docs, f"SA upload failed for {fname}. Will retry next run.\n")
            return None
        drive_id = drive_id if isinstance(drive_id, str) else ""
        self._convert_and_upload_csv(path, fname, dev_id)

        if not self.keep_local:
            try:
                path.unlink()
            except OSError as exc:
                _log.warning("Could not remove %s: %s", path, exc)

        update_log(self.docs, f"Downloaded SA: {fname}\n")
        return [
            str(dev_id),
            self.version,
            _one_line(devm.get("name")),
            _one_line(devm.get("phas")),
            _one_line(devm.get("phasnm")),
            str(f.get("file_id")),
            str(f.get("serial_no") or ""),
            fname,
            _date_only(f.get("date_of_printing")),
            _datetime_str(f.get("submission_time")),
            _kb(f.get("file_size")),
            drive_id,
            f"https://drive.google.com/file/d/{drive_id}/view" if drive_id else "",
            datetime.now().strftime("%Y-%m-%d"),
        ]
