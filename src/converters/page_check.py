"""
Page check and completeness check for SRPE PDFs (price lists, registers of
transactions, sales arrangements).

Two questions, both answered from the PDF's own text layer with PyMuPDF:

  1. Before conversion: which pages have text a converter can use?
     check_pdf() puts every page in one of four classes:
       good        readable text
       scanned     (almost) no text, but ink on the page: needs OCR
       unreadable  text is present but scrambled: needs OCR
       blank       (almost) no text and no ink
  2. After conversion: does the CSV hold what the PDF holds?
     csv_complete() counts the same tokens in the CSV as check_pdf() counted
     in the PDF text (3-decimal areas for price lists, prices before the
     remarks for registers). A CSV well short of the PDF is treated as a failed conversion.
     Tuned on 1,984 ordinary PDFs with their weekly-job CSVs (March 2026
     export): 99% of price lists and 95% of registers pass.

The completeness check sees missing content, not misplaced content: a CSV
whose columns are glued together still passes.

No OCR here. Nothing in this module writes files.
"""
import os
import re

MIN_CHARS = 50          # a page with fewer text characters has no usable text layer
MIN_READABLE = 0.70     # share of ordinary characters below which text is scrambled
MAX_GARBAGE = 0.01      # share of private-use / replacement characters above which it is scrambled
BLANK_INK = 0.002       # share of dark pixels below which a textless page is blank
COMPLETE_SHARE = 0.98   # CSV must hold this share of the PDF's tokens ...
COMPLETE_SLACK = 2      # ... give or take this many (a date or price in a page header or footnote)

# price with at least two comma groups: 5,123,000 / $10,740,000
PRICE = re.compile(r"(?<![\d,.])\$?\s?\d{1,3}(?:,\d{3}){2,}(?![\d,])")
# saleable-area style number, three decimals: 50.203 (also balcony areas etc.)
AREA3 = re.compile(r"(?<![\d.])\d{1,3}\.\d{3}(?!\d)")
# full area token: 50.203 (540)
AREA = re.compile(r"\d{1,3}\.\d{3}\s*\(\s*\d[\d,]{0,6}\s*\)")
DATE = re.compile(r"(?<!\d)\d{1,2}\s?[-/]\s?\d{1,2}\s?[-/]\s?\d{4}(?!\d)")

_ORDINARY = re.compile(r"[A-Za-z0-9\u3000-\u303f\u3400-\u9fff\uf900-\ufaff\uff00-\uffef%$.,()/:;\-&'\"#*+=\[\]!?@_<>~|\u2010-\u2027\u00b0-\u00b7]")
# characters and words found on every real page of these documents; a scrambled
# text layer made of ordinary-looking characters ("12,3*(4,-0") has none of them
_REAL_WORDS = re.compile(
    r"[價單单座樓的日期買賣合約訂金額層室台平元及或付款成交數量]"
    r"|[\u4e00-\u9fff]{3}"
    r"|\b(?:the|of|and|to|in|is|for|date|price|unit|floor|tower|block|purchaser|balcony|payment|area|phase|development|house|no)\b",
    re.I)
# registers: the remarks after the transaction table quote prices of their own
_RT_REMARKS = re.compile(r"第三部[份分]|Part\s*3\s*[:：]", re.I)
_DARK = bytes(1 if i < 200 else 0 for i in range(256))  # small render: thin strokes come out grey, not black


def doc_type_of(filename):
    """'PL' (price list / price revision), 'RT' (register of transactions), 'SA', or ''."""
    stem = os.path.splitext(os.path.basename(filename))[0].upper()
    if stem.endswith(("PO", "PR")):
        return "PL"
    if stem.endswith("RT"):
        return "RT"
    if stem.endswith("SA"):
        return "SA"
    return ""


def count_tokens(text):
    return {
        "prices": len(PRICE.findall(text)),
        "areas": len(AREA3.findall(text)),
        "dates": len(DATE.findall(text)),
    }


def _table_text(text, doc_type):
    """The part of a register before its remarks (Part 3); other documents whole."""
    if doc_type == "RT":
        m = _RT_REMARKS.search(text)
        if m:
            return text[:m.start()]
    return text


def _readable(text):
    t = re.sub(r"\s", "", text)
    if not t:
        return False
    garbage = sum(1 for ch in t if ch == "\ufffd" or 0xE000 <= ord(ch) <= 0xF8FF)
    if garbage / len(t) > MAX_GARBAGE:
        return False
    if len(_ORDINARY.findall(t)) / len(t) < MIN_READABLE:
        return False
    if len(re.findall(r"[^\W\d]", t)) < MIN_CHARS:
        return True  # figures only, no words to judge by
    return bool(_REAL_WORDS.search(text))


def _ink_share(page):
    """Share of dark pixels of the page rendered small and grey."""
    import fitz

    pix = page.get_pixmap(dpi=36, colorspace=fitz.csGRAY, alpha=False)
    samples = pix.samples
    if not samples:
        return 0.0
    return sum(samples.translate(_DARK)) / len(samples)


def classify_page(page, text=None):
    text = page.get_text() if text is None else text
    if len(text.strip()) >= MIN_CHARS:
        return "good" if _readable(text) else "unreadable"
    try:
        ink = _ink_share(page)
    except Exception:
        return "scanned"  # cannot render: let OCR (or the log) deal with it
    return "blank" if ink < BLANK_INK else "scanned"


def check_pdf(pdf_path, doc_type=None):
    """
    Classify every page and count tokens in the readable text.

    Returns a dict:
      doc_type, pages, classes (list, one per page), n_good, n_scanned,
      n_unreadable, n_blank, tokens {prices, areas, dates} (good pages only),
      needs_ocr (list of 0-based page numbers), text_ok (bool: no page needs
      OCR), error ('' or message when the PDF cannot be opened).

    A price list whose readable pages hold no area and no price at all is not
    readable in practice (scrambled text made of ordinary-looking characters):
    its text pages are reclassified as unreadable.
    """
    import fitz

    doc_type = doc_type or doc_type_of(pdf_path)
    out = {"doc_type": doc_type, "pages": 0, "classes": [], "tokens": count_tokens(""),
           "needs_ocr": [], "text_ok": False, "error": ""}
    try:
        with fitz.open(pdf_path) as doc:
            texts, classes = [], []
            for page in doc:
                t = page.get_text()
                texts.append(t)
                classes.append(classify_page(page, t))
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out

    good_text = "\n".join(t for t, c in zip(texts, classes) if c == "good")
    tokens = count_tokens(_table_text(good_text, doc_type))
    if doc_type == "PL" and "good" in classes and tokens["areas"] == 0 and tokens["prices"] == 0:
        classes = ["unreadable" if c == "good" else c for c in classes]
        tokens = count_tokens("")

    out.update(
        pages=len(classes),
        classes=classes,
        tokens=tokens,
        needs_ocr=[i for i, c in enumerate(classes) if c in ("scanned", "unreadable")],
    )
    for c in ("good", "scanned", "unreadable", "blank"):
        out["n_" + c] = classes.count(c)
    out["text_ok"] = bool(classes) and not out["needs_ocr"]
    return out


def _key_tokens(doc_type):
    """Which token counts a CSV of this type must reproduce."""
    if doc_type == "PL":
        return ("areas",)
    if doc_type == "RT":
        # not dates: the print date in the page header is outside the table
        return ("prices",)
    return ()


def csv_complete(csv_path, check, share=COMPLETE_SHARE):
    """
    Compare token counts in a converted CSV with those of the PDF's readable text.

    Returns (ok, found, expected): found / expected are dicts over the tokens
    that matter for the document type. ok is False when the CSV is missing or
    empty while the PDF has readable text, or when any key token falls below
    `share` of the PDF's count.
    """
    keys = _key_tokens(check.get("doc_type", ""))
    expected = {k: check["tokens"].get(k, 0) for k in keys}
    found = {k: 0 for k in keys}
    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        return (check.get("n_good", 0) == 0), found, expected
    with open(csv_path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    # a CSV writer quotes cells and doubles quotes; neither matters for the tokens
    counts = count_tokens(_table_text(text, check.get("doc_type", "")))
    found = {k: counts[k] for k in keys}
    ok = all(found[k] >= share * expected[k] - COMPLETE_SLACK for k in keys)
    return ok, found, expected
