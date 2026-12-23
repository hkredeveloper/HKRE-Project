"""Register of transactions, scanned pages -> CSV grid, by OCR.

Used by the weekly job for registers whose pages have no readable text
(src/converters/convert.py, method "register_ocr"). Entry point:
ocr_register().

A register is a ruled table. For each page the reader
  1. renders the page and turns it upright (scans are often sideways);
  2. finds the table rules in the image and from them the rows and columns;
  3. reads the page once with tesseract and puts each word in its cell;
  4. reads the date, price, block, floor and unit cells twice more, cut out
     of the image: stacked in one picture, and each cell alone, enlarged.
It writes one CSV row per transaction in the column order of the form, the
layout Tabula gives for an ordinary register:
  11 columns  (A) PASP date, (B) ASP date, (C) termination date, block,
              floor, unit, parking space, (E) price, (F), (G), (H)
              (a form drawn without the parking column gets it empty)
   9 columns  the same for houses: one house column instead of block, floor
              and unit.

Nothing in a register row can be checked by arithmetic, so a row is written
only when the reads agree on its dates, price, block, floor and unit, the
dates are real dates, the agreement for sale is not dated before the
preliminary one, and its unit is of the kind (letters or digits) most units in
the file are. Other rows are counted as rejected and never written. The
text columns (F) price revisions, (G) terms of payment and (H) related party
are left empty: they are free text, mostly Chinese, that no second read can
vouch for.
"""
import collections, csv, datetime, os, re, subprocess, tempfile, time

import fitz
import numpy as np

from .price_list_reader import ENV, clus, page_timeout, raster_rules, tess

R_DATE = re.compile(r"(\d{1,2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{4})")
R_PRICE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d\d)?")
EMPTY = re.compile(r"[-–—_.~\s]*")


def _png(a, path):
    fitz.Pixmap(fitz.csGRAY, a.shape[1], a.shape[0], np.ascontiguousarray(a).tobytes(), False).save(path)


def _dates(words):
    return len(R_DATE.findall(" ".join(w[4] for w in words)))


def upright(a, tmpdir):
    """The page image turned so that its text reads left to right, and the words tesseract reads on it."""
    png = os.path.join(tmpdir, "o.png")
    order = [0, 1, 3, 2]
    try:
        _png(a, png)
        r = subprocess.run(["tesseract", png, "stdout", "--psm", "0"], capture_output=True, env=ENV, timeout=page_timeout())
        m = re.search(r"Rotate:\s*(\d+)", r.stdout.decode("utf-8", "replace"))
        if m:  # "Rotate: 90" = turn the image 90 degrees clockwise
            k = {0: 0, 90: 3, 180: 2, 270: 1}.get(int(m.group(1)), 0)
            order = [k] + [x for x in order if x != k]
    except Exception:
        pass
    best = None
    for k in order:
        b = np.rot90(a, k) if k else a
        _png(b, png)
        words = tess(png, 6)
        n = _dates(words)
        if best is None or n > best[0]:
            best = (n, b, words)
        if n:  # the first direction in which dates can be read
            break
    return best[1], best[2]


def grid(a):
    """Rows and columns of the ruled table in an upright page image.
    -> list of (y0, y1, [x edges]) for each row band, top to bottom."""
    H, V = raster_rules(a)
    if not H or not V:
        return []
    ys = clus([h[0] for h in H], 12)
    hs = []
    for y in ys:
        seg = [h for h in H if abs(h[0] - y) <= 12]
        hs.append((y, min(h[1] for h in seg), max(h[2] for h in seg)))
    width = max(h[2] for h in hs) - min(h[1] for h in hs)
    hs = [h for h in hs if h[2] - h[1] >= 0.8 * width]
    xs = clus([v[0] for v in V], 12)
    vs = []
    for x in xs:
        seg = [v for v in V if abs(v[0] - x) <= 12]
        vs.append((x, seg))
    bands = []
    for (y0, _, _), (y1, _, _) in zip(hs, hs[1:]):
        if y1 - y0 < 25:
            continue
        mid = (y0 + y1) / 2
        edges = [x for x, seg in vs if any(s[1] - 15 <= mid <= s[2] + 15 for s in seg)]
        if len(edges) >= 2:
            bands.append((y0, y1, edges))
    return bands


def _cells_text(words, band):
    y0, y1, edges = band
    out = [[] for _ in edges[:-1]]
    for w in sorted(words, key=lambda w: (round(w[1] / 20), w[0])):
        xc, yc = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        if not y0 < yc < y1:
            continue
        for i, (x0, x1) in enumerate(zip(edges, edges[1:])):
            if x0 <= xc < x1 and x1 > x0:
                out[i].append(w[4])
                break
    return [" ".join(c) for c in out]


def reread(a, boxes, tmpdir, whitelist=None):
    """Second read: the cells (x0, y0, x1, y1) cut out, stacked one under the other, read in one tesseract call."""
    crops = []
    for x0, y0, x1, y1 in boxes:
        sub = a[int(y0) + 8:int(y1) - 8, int(x0) + 8:max(int(x0) + 8, int(x1) - 8)]
        ink = np.where(sub < 140) if sub.size else ([], [])
        crops.append(sub[ink[0].min():ink[0].max() + 1, ink[1].min():ink[1].max() + 1] if len(ink[0]) else None)
    got = [""] * len(crops)
    if not any(c is not None for c in crops):
        return got
    hmax = max(c.shape[0] for c in crops if c is not None)
    wmax = max(c.shape[1] for c in crops if c is not None)
    gap, m = max(40, int(hmax * 0.8)), 50
    canvas = np.full((2 * m + len(crops) * (hmax + gap), 2 * m + wmax), 255, np.uint8)
    for i, c in enumerate(crops):
        if c is not None:
            y = m + i * (hmax + gap)
            canvas[y:y + c.shape[0], m:m + c.shape[1]] = c
    png = os.path.join(tmpdir, "cells.png")
    _png(canvas, png)
    extra = ["-c", "tessedit_char_whitelist=" + whitelist] if whitelist else []
    ws = tess(png, 6, extra)
    for w in sorted(ws, key=lambda w: (round(w[1] / 15), w[0])):
        i = int(((w[1] + w[3]) / 2 - m + gap / 2) // (hmax + gap))
        if 0 <= i < len(crops):
            got[i] = (got[i] + " " + w[4]).strip()
    return got


def read_alone(a, boxes, tmpdir, whitelist=None):
    """Third read: each cell by itself, enlarged, as one line of text (a different cut and scale from reread())."""
    out = []
    png = os.path.join(tmpdir, "one.png")
    for x0, y0, x1, y1 in boxes:
        sub = a[int(y0) + 8:int(y1) - 8, int(x0) + 8:max(int(x0) + 8, int(x1) - 8)]
        ink = np.where(sub < 140) if sub.size else ([], [])
        if not len(ink[0]):
            out.append("")
            continue
        c = sub[ink[0].min():ink[0].max() + 1, ink[1].min():ink[1].max() + 1]
        c = np.kron(c, np.ones((2, 2), np.uint8))
        canvas = np.full((c.shape[0] + 80, c.shape[1] + 80), 255, np.uint8)
        canvas[40:40 + c.shape[0], 40:40 + c.shape[1]] = c
        _png(canvas, png)
        extra = ["-c", "tessedit_char_whitelist=" + whitelist] if whitelist else []
        out.append(" ".join(w[4] for w in tess(png, 7, extra)))
    return out


def norm_date(t):
    """'5-3-2015' -> '05-03-2015'; '' for an empty cell; None when it is not a date."""
    t = (t or "").strip()
    if EMPTY.fullmatch(t):
        return ""
    m = R_DATE.fullmatch(t.replace(" ", ""))
    if not m:
        return None
    d, mo, y = map(int, m.groups())
    try:
        datetime.date(y, mo, d)
    except ValueError:
        return None
    return "%02d-%02d-%04d" % (d, mo, y) if 2012 <= y <= datetime.date.today().year + 1 else None


def norm_price(t):
    m = R_PRICE.search((t or "").replace(" ", ""))
    return m.group(0).split(".")[0] if m else None


def norm_code(t):
    t = re.sub(r"[^A-Za-z0-9/&,]", "", t or "").upper()
    return t


def read_page(a, tmpdir):
    """-> (rows written, rows rejected, table seen): rows are lists of 9 or 11 cells."""
    a, words = upright(a, tmpdir)
    unplaced = 0
    bands = [b for b in grid(a) if len(b[2]) - 1 in (9, 10, 11)]
    # 10 columns: a form drawn without the parking-space column, when the two columns before the price hold
    # floors and units. The missing column is added empty, as an edge of no width, so the row has the 11 of the form.
    ten = [b for b in bands if len(b[2]) - 1 == 10]
    if ten:
        data = [b for b in ten if R_PRICE.search(_cells_text(words, b)[6])]
        cut = lambda i: reread(a, [(b[2][i], b[0], b[2][i + 1], b[1]) for b in data], tmpdir)
        fl, un = (cut(4), cut(5)) if data else ([], [])
        floorlike = sum(bool(re.fullmatch(r"[0-9]{1,2}(\s*[&,/]\s*[0-9]{1,2})*|G|LG|UG", t.strip())) for t in fl)
        unitlike = sum(bool(re.fullmatch(r"[A-Za-z0-9]{1,3}", t.strip())) for t in un)
        fits = bool(data) and floorlike >= 0.6 * len(data) and unitlike >= 0.6 * len(data)
        bands = [b for b in bands if len(b[2]) - 1 != 10] + ([(b[0], b[1], b[2][:7] + [b[2][6]] + b[2][7:]) for b in ten] if fits else [])
        bands.sort()
        if not fits:
            unplaced = len(data)  # rows with a price whose columns could not be told apart
    box = lambda b, i: (b[2][i], b[0], b[2][i + 1], b[1])
    cand = []
    for n in (11, 9):
        bn = [b for b in bands if len(b[2]) - 1 == n]
        if not bn:
            continue
        # a row of transactions: a date or a price where the form has them (cells read alone; the page read misses many)
        price_i = 7 if n == 11 else 5
        d0 = reread(a, [box(b, 0) for b in bn], tmpdir, "0123456789-/")
        d1 = reread(a, [box(b, 1) for b in bn], tmpdir, "0123456789-/")
        pr = reread(a, [box(b, price_i) for b in bn], tmpdir, "0123456789,.$HK")
        cand = [(b, _cells_text(words, b)) for b, x, y, z in zip(bn, d0, d1, pr)
                if R_DATE.search(x.replace(" ", "")) or R_DATE.search(y.replace(" ", "")) or R_PRICE.search(z.replace(" ", ""))]
        if cand:
            break
    if not cand:
        return [], unplaced, bool(bands)
    n = len(cand[0][1])
    price_i = 7 if n == 11 else 5
    code_cols = [3, 4, 5, 6] if n == 11 else [3, 4]
    second, third = {}, {}
    for i, wl in [(0, "0123456789-/"), (1, "0123456789-/"), (2, "0123456789-/"), (price_i, "0123456789,.$HK")] + [(i, None) for i in code_cols]:
        boxes = [box(b, i) for b, _ in cand]
        second[i] = reread(a, boxes, tmpdir, wl)
        third[i] = read_alone(a, boxes, tmpdir, wl)
    rows, rejected = [], unplaced
    for r, (b, cells) in enumerate(cand):
        out = list(cells)
        ok = True
        ds = []
        # a value stands when the two cell reads agree and the page read, where it read anything, says the same
        for i in (0, 1, 2):
            d1, d2, d3 = norm_date(cells[i]), norm_date(second[i][r]), norm_date(third[i][r])
            if d2 is None or d2 != d3 or (d1 != d2 and cells[i].strip()):
                ok = False
            ds.append(d2)
            out[i] = d2 or ""
        p1, p2, p3 = norm_price(cells[price_i]), norm_price(second[price_i][r]), norm_price(third[price_i][r])
        if not p2 or p2 != p3 or (p1 != p2 and cells[price_i].strip()) or len(p2.replace(",", "")) < 6:
            ok = False
        out[price_i] = "$" + (p2 or "")
        for i in code_cols:
            c1, c2, c3 = norm_code(cells[i]), norm_code(second[i][r]), norm_code(third[i][r])
            if c2 != c3 or (c1 and c1 != c2):
                ok = False
            out[i] = " ".join(second[i][r].split())
        if ok and not (ds[0] or ds[1]):
            ok = False
        if ok and ds[0] and ds[1]:
            f = lambda s: datetime.datetime.strptime(s, "%d-%m-%Y")
            if f(ds[1]) < f(ds[0]):
                ok = False
        for i in range(price_i + 1, n):  # (F), (G), (H): free text that no second read can vouch for
            out[i] = ""
        if ok:
            rows.append(out)
        else:
            rejected += 1
    return rows, rejected, True


def ocr_register(pdf_path, csv_path, pages, dpi=300, deadline=None):
    """
    Read the given pages (0-based) of a register by OCR and write the rows
    that pass the two-read check to csv_path (no file when there is none).

    Returns {"ocr_pages", "rows", "rejected", "skipped", "tables", "err", "sec"}.
    """
    t0 = time.time()
    log = {"ocr_pages": 0, "rows": 0, "rejected": 0, "skipped": 0, "tables": 0, "err": ""}
    rows = []
    tmpdir = tempfile.mkdtemp(prefix="rtreader_")
    try:
        with fitz.open(pdf_path) as doc:
            for pi in sorted(pages):
                if deadline is not None and time.time() > deadline:
                    log["skipped"] += 1
                    continue
                pix = doc[pi].get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
                a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
                got, rej, table = read_page(a, tmpdir)
                log["ocr_pages"] += 1
                log["tables"] += int(table)
                log["rejected"] += rej
                rows += got
    except Exception as exc:
        log["err"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        for f in os.listdir(tmpdir):
            os.remove(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)
    # Units of one register are of one kind. A lone digit among letters is a misread letter (B read as 8), and the
    # other way round; such a row is left out.
    ui = {11: 5}
    kind = lambda r: "".join("A" if c.isalpha() else "9" for c in norm_code(r[ui[len(r)]]))
    full = [r for r in rows if len(r) in ui and norm_code(r[ui[len(r)]])]
    if len(full) >= 3:
        top, cnt = collections.Counter(kind(r) for r in full).most_common(1)[0]
        if cnt >= 0.7 * len(full):
            odd = [r for r in full if kind(r) != top]
            log["rejected"] += len(odd)
            rows = [r for r in rows if not any(r is o for o in odd)]
        else:
            top = None
    else:
        top = None
    if top is None and full:  # too few rows to tell the kind: none of them can be vouched for
        log["rejected"] += len(full)
        rows = [r for r in rows if not any(r is o for o in full)]
    log["rows"] = len(rows)
    if rows and not log["err"]:
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(rows)
    log["sec"] = round(time.time() - t0, 1)
    return log
