"""
PDF -> CSV for price lists (PO, PR) and registers of transactions (RT), with
fallbacks.

convert_pdf() tries, in order, and stops at the first step whose CSV holds
what the PDF's text holds (page_check.csv_complete):

  1. tabula          Tabula as the weekly job always ran it (stream, guess on),
                     now with a time limit (90 s, more for long files). A file that converts here gets
                     exactly the CSV it always got.
  2. reader_text     Price lists only: the word-position reader (one checked row
                     per price, a different layout from Tabula's). Accepted when
                     it rejects few rows and leaves no price without a unit.
  3. tabula_noguess  Tabula with the table-guessing step off. That step renders
                     the page and is what crashes or runs for minutes on some
                     files. (For registers this is the second step.)
  4. text_tables     Registers only: PyMuPDF's table finder (raw grid).

If no step is complete, the first CSV that any step produced is kept (as the
job did before) and the record says status "review". Pages with no readable
text are counted. For a price list they are then read by OCR:
  reader_ocr         The price list reader with the textless pages read by
                     tesseract and the rest from the text layer. An OCR row is
                     written only when two independent reads of its floor and
                     unit agree; the others go to the rejects.
  register_ocr       Registers with no readable page at all: the ruled table
                     is read by tesseract (register_reader). A row is written
                     only when the reads of its dates, price, block, floor and
                     unit agree; columns (F), (G), (H) are left empty. The file
                     is never "ok": "review" when every row was written,
                     "needs_ocr" when some were left out.
Files that OCR could not read in full are reported as "needs_ocr".

Nothing here talks to Google. convert_pdf() returns a record (dict) for the
conversion log; see LOG_FIELDS.

Switches (environment):
  HKRE_CONVERT_FALLBACK=0   old behaviour: step 1 only, no time limit, no checks
  HKRE_OCR=0                no OCR
  HKRE_OCR_MAX_PAGES=N      most pages OCR'd in one file (default 80)
  HKRE_OCR_PAGE_TIMEOUT=N   seconds per tesseract call (default 120)
  HKRE_OCR_BUDGET_MIN=N     minutes of OCR per run (default 45)
  HKRE_TABULA_TIMEOUT=N            seconds per Tabula attempt (default 90) ...
  HKRE_TABULA_TIMEOUT_PER_PAGE=N   ... or this many seconds per page if larger (default 2) ...
  HKRE_TABULA_TIMEOUT_MAX=N        ... but never more than this (default 900)
"""
import os
import shutil
import subprocess
import time

from . import page_check
from .wrapper import convert_into

LOG_FIELDS = [
    "file", "doc_type", "status", "method", "pages", "n_good", "n_scanned",
    "n_unreadable", "n_blank", "expected", "found", "rows_kept",
    "rows_rejected", "ocr_pages", "seconds", "note",
]

# status values
OK = "ok"                  # a step produced a complete CSV and every page had readable text
NEEDS_OCR = "needs_ocr"    # some pages have no readable text; the CSV (if any) covers the rest
REVIEW = "review"          # a CSV was produced but it is short of the PDF, or rows were rejected
FAILED = "failed"          # no CSV


def fallback_enabled():
    return os.getenv("HKRE_CONVERT_FALLBACK", "1").strip().lower() not in ("0", "false", "no")


def _env_num(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


_OCR_SPENT = [0.0]  # seconds of OCR used so far in this run (one process = one weekly run)


def ocr_enabled():
    return os.getenv("HKRE_OCR", "1").strip().lower() not in ("0", "false", "no")


def ocr_budget_left():
    """Seconds of OCR still allowed in this run (HKRE_OCR_BUDGET_MIN, default 45 minutes)."""
    return _env_num("HKRE_OCR_BUDGET_MIN", "45") * 60 - _OCR_SPENT[0]


def tabula_timeout(pages=0):
    """
    Seconds allowed for one Tabula attempt: a base, or a per-page allowance for
    long files, whichever is larger, up to a cap. Long registers (hundreds of
    pages) legitimately take minutes with the guessing step on, and must keep
    converting as they always did.
    """
    def env(name, default):
        try:
            return float(os.getenv(name, default))
        except ValueError:
            return float(default)

    base = env("HKRE_TABULA_TIMEOUT", "90")
    per_page = env("HKRE_TABULA_TIMEOUT_PER_PAGE", "2")
    cap = env("HKRE_TABULA_TIMEOUT_MAX", "900")
    try:
        pages = int(pages or 0)
    except (TypeError, ValueError):
        pages = 0
    return min(max(base, per_page * pages), max(cap, base))


def _fmt(d):
    return " ".join(f"{k}={v}" for k, v in d.items())


def _tabula(pdf_path, out_path, guess, timeout):
    """Run Tabula once. Returns '' on success or a short reason."""
    if os.path.exists(out_path):
        os.remove(out_path)
    try:
        convert_into(pdf_path, out_path, pages="all", stream=True, guess=guess, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:.0f}s"
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        # the first line that names an exception or an error is the reason
        reason = next((l for l in err if "Exception" in l or "Error" in l), err[-1] if err else str(exc))
        return reason.strip()[:160]
    except Exception as exc:  # Java missing etc.
        return f"{type(exc).__name__}: {exc}"[:160]
    if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        return "no output produced"
    return ""


def convert_pdf(pdf_path, csv_path, rejects_path=None):
    """
    Convert one PO / PR / RT PDF to csv_path. Never raises.

    Returns a record with the LOG_FIELDS keys. record["status"] != FAILED
    means csv_path exists. rejects_path (price lists read by the reader only)
    receives rejected unit records as JSON lines.
    """
    t0 = time.time()
    name = os.path.basename(pdf_path)
    rec = {k: "" for k in LOG_FIELDS}
    rec.update(file=name, doc_type=page_check.doc_type_of(name), status=FAILED, method="none")
    notes = []
    work = csv_path + ".work"
    kept = None  # (method, path) of the first CSV any step produced
    ocr_tried, ocr_settled = [], []  # OCR was attempted / found nothing to read on the textless pages

    def finish(status, method, note_extra=None):
        if note_extra:
            notes.append(note_extra)
        rec.update(status=status, method=method, seconds=round(time.time() - t0, 1),
                   note="; ".join(notes))
        for suffix in (".1", ".2", ".3", ".4"):
            if os.path.exists(work + suffix):
                os.remove(work + suffix)
        return rec

    # ---- old behaviour, on request
    if not fallback_enabled():
        try:
            convert_into(pdf_path, csv_path, pages="all", stream=True)
        except Exception as exc:
            return finish(FAILED, "none", f"tabula: {type(exc).__name__}")
        if not os.path.exists(csv_path):
            return finish(FAILED, "none", "tabula: no output produced")
        return finish(OK, "tabula", "checks off")

    # ---- page check
    try:
        check = page_check.check_pdf(pdf_path, rec["doc_type"])
    except Exception as exc:  # PyMuPDF missing or broken: convert anyway, unchecked
        check = {"doc_type": rec["doc_type"], "pages": "", "tokens": {}, "needs_ocr": [],
                 "text_ok": True, "error": f"{type(exc).__name__}: {exc}"[:160]}
    if check.get("error"):
        notes.append("page check: " + check["error"])
    checked = not check.get("error")
    rec.update(pages=check.get("pages", ""))
    for k in ("n_good", "n_scanned", "n_unreadable", "n_blank"):
        rec[k] = check.get(k, "")
    needs_ocr = len(check.get("needs_ocr", []))
    if needs_ocr:
        notes.append(f"{needs_ocr} page(s) without readable text")

    def complete(path):
        if not checked:
            return True
        ok, found, expected = page_check.csv_complete(path, check)
        rec.update(expected=_fmt(expected), found=_fmt(found))
        return ok

    def try_ocr(have_csv):
        """
        Price lists with pages that have no readable text: read those pages by
        OCR and the others from the text layer, into one reader CSV. Returns
        the finished record when that CSV is to be used, or None to carry on
        with what the earlier steps produced (have_csv says whether they
        produced anything). Runs at most once per file.
        """
        if ocr_tried or not needs_ocr or rec["doc_type"] not in ("PL", "RT"):
            return None
        if rec["doc_type"] == "RT" and (have_csv or check.get("n_good")):
            return None  # only registers with no readable page: OCR rows are not mixed into another step's grid
        ocr_tried.append(True)
        if not ocr_enabled():
            return None
        if not shutil.which("tesseract"):
            notes.append("OCR not run: tesseract is not installed")
            return None
        limit = int(_env_num("HKRE_OCR_MAX_PAGES", "80"))
        if needs_ocr > limit:
            notes.append(f"OCR not run: {needs_ocr} pages is over the limit of {limit}")
            return None
        left = ocr_budget_left()
        if left <= 0:
            notes.append("OCR not run: this run's OCR time is used up")
            return None
        if rec["doc_type"] == "RT":
            return register_ocr(left)
        t_ocr = time.time()
        try:
            from .price_list_reader import convert_price_list

            log = convert_price_list(pdf_path, work + ".4", mode="text", rejects_path=rejects_path,
                                     ocr_pages=check["needs_ocr"], deadline=t_ocr + left)
        except Exception as exc:
            notes.append(f"reader_ocr: {type(exc).__name__}: {exc}"[:160])
            return None
        finally:
            _OCR_SPENT[0] += time.time() - t_ocr
        rec.update(ocr_pages=log.get("ocr_pages", 0))
        unread = log.get("ocr_skipped", 0) + log.get("ocr_timeouts", 0)
        if log.get("err"):
            notes.append("reader_ocr: " + log["err"][:120])
            return None
        if unread:
            notes.append(f"reader_ocr: {unread} page(s) not read within the time limits")
        if not log.get("ocr_recs") and not log.get("ocr_area_tokens") and not unread and have_csv:
            # the pages without text hold no unit table (a scanned cover or notes page)
            notes.append("reader_ocr: no unit table on the page(s) without text")
            ocr_settled.append(True)
            return None
        if not log.get("written") or not os.path.exists(work + ".4"):
            notes.append("reader_ocr: no unit rows could be confirmed"
                         + (f" ({log.get('rej', 0)} rejected: {log.get('rej_why', '')})" if log.get("rej") else ""))
            return None
        rejected, found = log.get("rej", 0), log.get("recs", 0)
        rec.update(rows_kept=log.get("written", 0), rows_rejected=rejected, expected="", found="")
        if os.path.exists(csv_path):
            os.remove(csv_path)
        shutil.move(work + ".4", csv_path)
        notes.append(f"reader_ocr: {rec['ocr_pages']} page(s) read by OCR")
        if unread:
            return finish(NEEDS_OCR, "reader_ocr")
        why = []
        if rejected > max(1, 0.05 * found):
            why.append(f"{rejected} of {found} rows rejected ({log.get('rej_why', '')})")
        if log.get("lost", 0):
            why.append(f"{log['lost']} price(s) not matched to a unit")
        if log.get("lno_confirmed") is False:
            why.append("current price list number not confirmed (page footers and the revision dated as the file), left blank")
        if why:
            return finish(REVIEW, "reader_ocr", "; ".join(why))
        return finish(OK, "reader_ocr")

    def register_ocr(left):
        """A register with no readable page, read by OCR (register_reader). -> finished record or None."""
        t_ocr = time.time()
        try:
            from .register_reader import ocr_register

            log = ocr_register(pdf_path, work + ".4", check["needs_ocr"], deadline=t_ocr + left)
        except Exception as exc:
            notes.append(f"register_ocr: {type(exc).__name__}: {exc}"[:160])
            return None
        finally:
            _OCR_SPENT[0] += time.time() - t_ocr
        rec.update(ocr_pages=log.get("ocr_pages", 0), rows_rejected=log.get("rejected", 0))
        if log.get("err"):
            notes.append("register_ocr: " + log["err"][:120])
            return None
        if not log.get("rows") or not os.path.exists(work + ".4"):
            notes.append("register_ocr: " + ("no table of transactions found" if not log.get("tables") else
                                              f"no row could be confirmed ({log.get('rejected', 0)} rejected)"))
            return None
        rec.update(rows_kept=log["rows"], expected="", found="")
        shutil.move(work + ".4", csv_path)
        notes.append(f"register_ocr: {rec['ocr_pages']} page(s) read by OCR; {log['rows']} row(s) written, "
                     f"{log['rejected']} left out because two reads did not agree; "
                     "columns (F), (G), (H) are left empty")
        # never "ok": rows may be missing and the text columns are empty
        return finish(NEEDS_OCR if log.get("skipped") or log.get("rejected") else REVIEW, "register_ocr")

    def done(method, path, complete_ok, extra=None):
        by_ocr = try_ocr(True)
        if by_ocr:
            return by_ocr
        shutil.move(path, csv_path)
        if ocr_settled and complete_ok:
            return finish(OK, method, extra)
        if not complete_ok:
            return finish(REVIEW, method, extra or "CSV is short of the PDF text")
        return finish(NEEDS_OCR if needs_ocr else OK, method, extra)

    timeout = tabula_timeout(check.get("pages"))

    # no page has readable text: Tabula has nothing to read
    if checked and check.get("pages") and not check.get("n_good"):
        by_ocr = try_ocr(False)
        if by_ocr:
            return by_ocr
        return finish(FAILED, "none", "needs OCR" if needs_ocr else "no text and no ink")

    # ---- step 1: Tabula as always
    why = _tabula(pdf_path, work + ".1", guess=True, timeout=timeout)
    if not why:
        kept = ("tabula", work + ".1")
        if complete(work + ".1"):
            return done("tabula", work + ".1", True)
        notes.append("tabula: short of the PDF text (" + rec["found"] + " of " + rec["expected"] + ")")
    else:
        notes.append("tabula: " + why)

    # ---- step 2, price lists: the reader. It comes before Tabula without guessing
    # because its rows survive cleaning (Tabula's lost the unit on a tenth of them)
    has_text = (not checked) or bool(check.get("n_good"))
    mostly_rejected = False  # the CSV kept so far is a reader CSV with many rows missing
    if has_text and rec["doc_type"] == "PL":
        try:
            from .price_list_reader import convert_price_list

            log = convert_price_list(pdf_path, work + ".3", mode="text", rejects_path=rejects_path)
            rec.update(rows_kept=log.get("written", 0), rows_rejected=log.get("rej", 0))
            if log.get("err"):
                notes.append("reader_text: " + log["err"][:120])
            elif not log.get("written"):
                notes.append("reader_text: no unit rows found")
            else:
                rejected, found = log.get("rej", 0), log.get("recs", 0)
                many = rejected > max(1, 0.05 * found)
                lost = log.get("lost", 0)
                if not many and not lost:
                    rec.update(expected="", found="")  # Tabula's counts; the reader leaves out balcony areas
                    return done("reader_text", work + ".3", True)
                if kept is None:
                    kept = ("reader_text", work + ".3")
                    mostly_rejected = many
                if many:
                    notes.append(f"reader_text: {rejected} of {found} rows rejected ({log.get('rej_why', '')})")
                if lost:
                    notes.append(f"reader_text: {lost} price(s) not matched to a unit")
        except Exception as exc:
            notes.append(f"reader_text: {type(exc).__name__}: {exc}"[:160])

    # ---- step 2 (registers) or 3 (price lists): Tabula without the guessing step
    why = _tabula(pdf_path, work + ".2", guess=False, timeout=timeout)
    if not why:
        if kept is None or mostly_rejected:
            kept = ("tabula_noguess", work + ".2")
        if complete(work + ".2"):
            rec.update(rows_kept="", rows_rejected="")  # the reader's counts, not this CSV's
            return done("tabula_noguess", work + ".2", True)
        notes.append("tabula_noguess: short of the PDF text")
    else:
        notes.append("tabula_noguess: " + why)

    # ---- last step, registers: table finder on the text layer
    if has_text and rec["doc_type"] == "RT":
        try:
            from .text_tables import tables_to_csv

            info = tables_to_csv(pdf_path, work + ".3")
            rec.update(rows_kept=info["rows"])
            if not info["rows"]:
                notes.append("text_tables: no table rows found")
            else:
                kept = kept or ("text_tables", work + ".3")
                if complete(work + ".3"):
                    return done("text_tables", work + ".3", True)
                notes.append("text_tables: short of the PDF text")
        except Exception as exc:
            notes.append(f"text_tables: {type(exc).__name__}: {exc}"[:160])

    # ---- nothing complete: keep the first CSV produced, flagged
    if kept:
        method, path = kept
        if checked:
            complete(path)  # record found / expected of the CSV that is kept
        return done(method, path, False)
    by_ocr = try_ocr(False)
    if by_ocr:
        return by_ocr
    return finish(FAILED, "none", "needs OCR" if needs_ocr and not check.get("n_good") else None)
