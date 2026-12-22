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
text are counted and reported as "needs_ocr"; OCR itself is a later stage.

Nothing here talks to Google. convert_pdf() returns a record (dict) for the
conversion log; see LOG_FIELDS.

Switches (environment):
  HKRE_CONVERT_FALLBACK=0   old behaviour: step 1 only, no time limit, no checks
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
    "rows_rejected", "seconds", "note",
]

# status values
OK = "ok"                  # a step produced a complete CSV and every page had readable text
NEEDS_OCR = "needs_ocr"    # some pages have no readable text; the CSV (if any) covers the rest
REVIEW = "review"          # a CSV was produced but it is short of the PDF, or rows were rejected
FAILED = "failed"          # no CSV


def fallback_enabled():
    return os.getenv("HKRE_CONVERT_FALLBACK", "1").strip().lower() not in ("0", "false", "no")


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

    def finish(status, method, note_extra=None):
        if note_extra:
            notes.append(note_extra)
        rec.update(status=status, method=method, seconds=round(time.time() - t0, 1),
                   note="; ".join(notes))
        for suffix in (".1", ".2", ".3"):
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

    def done(method, path, complete_ok, extra=None):
        shutil.move(path, csv_path)
        if not complete_ok:
            return finish(REVIEW, method, extra or "CSV is short of the PDF text")
        return finish(NEEDS_OCR if needs_ocr else OK, method, extra)

    timeout = tabula_timeout(check.get("pages"))

    # no page has readable text: Tabula has nothing to read
    if checked and check.get("pages") and not check.get("n_good"):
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
    return finish(FAILED, "none", "needs OCR" if needs_ocr and not check.get("n_good") else None)
