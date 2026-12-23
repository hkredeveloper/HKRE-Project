"""Register of transactions, scanned pages -> CSV grid, by OCR.

Used by the weekly job for registers whose pages have no readable text
(src/converters/convert.py, method "register_ocr"). Entry point:
ocr_register().

A register is a ruled table. For each page the reader
  1. renders the page and turns it upright (scans are often sideways);
  2. finds the table rules in the image and from them the rows and columns;
  3. reads the page once with tesseract and puts each word in its cell;
  4. reads the date, price, block, floor and unit cells with two different
     recognisers, tesseract's newer one (five reads: cut out and stacked, the
     same smoothed, the same from a rendering at twice the resolution, each
     cell alone, the column as it stands) and its older one (four reads).
     Only the characters a column can hold are allowed.
It writes one CSV row per transaction in the column order of the form, the
layout Tabula gives for an ordinary register:
  11 columns  (A) PASP date, (B) ASP date, (C) termination date, block,
              floor, unit, parking space, (E) price, (F), (G), (H)
              (a form drawn without the parking column gets it empty)
   9 columns  the same for houses: one house column instead of block, floor
              and unit.

Nothing in a register row can be checked by arithmetic, and one recogniser can
be wrong the same way in every read (on a 200 dpi fax scan the newer one reads
a clear $18,000,000 as $28,000,000 nearly every time), so a value is written
only when the two recognisers agree on it (see agreed). A row is written when
that holds for each of its dates, price, block, floor and unit, the dates are
real dates, the agreement for sale is not dated before the preliminary one,
and its unit is of the kind (letters or digits) most units in the file are.
The older recogniser needs the full eng.traineddata of the tesseract-ocr
project in the folder HKRE_TESSDATA_LEGACY; without it no register is read.
Other rows are counted as rejected and never written. The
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


def _crop(a, box, pad=8):
    x0, y0, x1, y1 = [int(v) for v in box]
    sub = a[y0 + pad:y1 - pad, x0 + pad:max(x0 + pad, x1 - pad)]
    ink = np.where(sub < 140) if sub.size else ([], [])
    if not len(ink[0]):
        return None
    return sub[ink[0].min():ink[0].max() + 1, ink[1].min():ink[1].max() + 1]


def _smooth(c, k=2):
    """A crop blurred, enlarged k times and blurred again: the jagged edges of a 1-bit fax scan read better."""
    def blur(b):
        q = np.pad(b, 1, mode="edge")
        return (q[:-2, :-2] + q[:-2, 1:-1] + q[:-2, 2:] + q[1:-1, :-2] + 2 * q[1:-1, 1:-1] + q[1:-1, 2:]
                + q[2:, :-2] + q[2:, 1:-1] + q[2:, 2:]) / 10
    return blur(np.kron(blur(c.astype(np.float32)), np.ones((k, k), np.float32))).astype(np.uint8)


def _wl(whitelist):
    return ["-c", "tessedit_char_whitelist=" + whitelist] if whitelist else []


def legacy_dir():
    """
    Folder with an eng.traineddata that holds tesseract's older recogniser
    (the file of the tesseract-ocr/tessdata repository; the packaged "fast"
    data has only the newer one), from HKRE_TESSDATA_LEGACY, or None.
    """
    d = os.getenv("HKRE_TESSDATA_LEGACY", "").strip()
    return d if d and os.path.exists(os.path.join(d, "eng.traineddata")) else None


_LEGACY_OK = {}


def legacy_available():
    """True when the older recogniser can be run (data present and this tesseract build has the engine)."""
    d = legacy_dir()
    if not d:
        return False
    if d not in _LEGACY_OK:
        tmp = tempfile.mkdtemp(prefix="rtleg_")
        png = os.path.join(tmp, "t.png")
        try:
            _png(np.full((60, 200), 255, np.uint8), png)
            r = subprocess.run(["tesseract", png, "stdout", "--tessdata-dir", d, "--oem", "0", "--psm", "7"],
                               capture_output=True, env=ENV, timeout=60)
            _LEGACY_OK[d] = r.returncode == 0
        except Exception:
            _LEGACY_OK[d] = False
        finally:
            if os.path.exists(png):
                os.remove(png)
            os.rmdir(tmp)
    return _LEGACY_OK[d]


def words(png, psm, whitelist=None, legacy=False):
    """Words tesseract reads in an image, as (x0, y0, x1, y1, text): the newer recogniser, or the older one."""
    if not legacy:
        return tess(png, psm, _wl(whitelist))
    r = subprocess.run(["tesseract", png, "stdout", "--tessdata-dir", legacy_dir(), "--oem", "0", "--psm", str(psm)]
                       + _wl(whitelist) + ["-c", "tessedit_create_tsv=1"],
                       capture_output=True, env=ENV, timeout=page_timeout())
    out = []
    for ln in r.stdout.decode("utf-8", "replace").splitlines()[1:]:
        f = ln.split("\t")
        if len(f) >= 12 and f[11].strip():
            l, t, w, h = map(int, f[6:10])
            out.append((l, t, l + w, t + h, f[11].strip()))
    return out


def read_stack(crops, tmpdir, whitelist=None, legacy=False):
    """The crops one under the other in one picture, read in one tesseract call."""
    got = [""] * len(crops)
    cs = [c for c in crops if c is not None]
    if not cs:
        return got
    hmax, wmax = max(c.shape[0] for c in cs), max(c.shape[1] for c in cs)
    gap, m = max(40, int(hmax * 0.5)), 50
    canvas = np.full((2 * m + len(crops) * (hmax + gap), 2 * m + wmax), 255, np.uint8)
    for i, c in enumerate(crops):
        if c is not None:
            y = m + i * (hmax + gap)
            canvas[y:y + c.shape[0], m:m + c.shape[1]] = c
    png = os.path.join(tmpdir, "cells.png")
    _png(canvas, png)
    for w in sorted(words(png, 6, whitelist, legacy), key=lambda w: (round(w[1] / 15), w[0])):
        i = int(((w[1] + w[3]) / 2 - m + gap / 2) // (hmax + gap))
        if 0 <= i < len(crops):
            got[i] = (got[i] + " " + w[4]).strip()
    return got


def read_single(crops, tmpdir, whitelist=None, legacy=False):
    """Each crop by itself, as one line of text."""
    out = []
    png = os.path.join(tmpdir, "one.png")
    for c in crops:
        if c is None:
            out.append("")
            continue
        m = max(20, c.shape[0] // 2)
        canvas = np.full((c.shape[0] + 2 * m, c.shape[1] + 2 * m), 255, np.uint8)
        canvas[m:m + c.shape[0], m:m + c.shape[1]] = c
        _png(canvas, png)
        out.append(" ".join(w[4] for w in words(png, 7, whitelist, legacy)))
    return out


def read_strip(a, bands, col, tmpdir, whitelist=None):
    """The column as it stands on the page, row rules wiped out, read in one call; lines go to the row they lie in."""
    got = [""] * len(bands)
    x0, x1 = int(min(b[2][col] for b in bands)) + 8, int(max(b[2][col + 1] for b in bands)) - 8
    y0, y1 = int(bands[0][0]) + 8, int(bands[-1][1]) - 8
    if x1 - x0 < 10 or y1 - y0 < 10:
        return got
    strip = a[y0:y1, x0:x1].copy()
    for b in bands:
        for y in (b[0], b[1]):
            strip[max(0, int(y) - y0 - 8):max(0, int(y) - y0 + 8), :] = 255
    m = 40
    canvas = np.full((strip.shape[0] + 2 * m, strip.shape[1] + 2 * m), 255, np.uint8)
    canvas[m:-m, m:-m] = strip
    png = os.path.join(tmpdir, "strip.png")
    _png(canvas, png)
    for w in sorted(tess(png, 6, _wl(whitelist)), key=lambda w: (round(w[1] / 15), w[0])):
        yc = (w[1] + w[3]) / 2 - m + y0
        for i, b in enumerate(bands):
            if b[0] < yc < b[1]:
                got[i] = (got[i] + " " + w[4]).strip()
                break
    return got


NEED = 4  # of the five reads by the newer recogniser


def cell_reads(a, a2, bands, col, tmpdir, whitelist=None):
    """
    Reads of one column's cells by the two recognisers: ([per row][5 reads],
    [per row][4 reads], [per row] cell is empty). a2 is the page rendered at
    twice the resolution of a.
    """
    boxes = [(b[2][col], b[0], b[2][col + 1], b[1]) for b in bands]
    c1 = [_crop(a, bx) for bx in boxes]
    c2 = [_crop(a2, [2 * v for v in bx], 16) for bx in boxes]
    cs = [_smooth(c) if c is not None else None for c in c1]
    new = [read_stack(c1, tmpdir, whitelist),
           read_stack(cs, tmpdir, whitelist),
           read_stack(c2, tmpdir, whitelist),
           read_single(c1, tmpdir, whitelist),
           read_strip(a, bands, col, tmpdir, whitelist)]
    old = [read_stack(c1, tmpdir, whitelist, True),
           read_stack(cs, tmpdir, whitelist, True),
           read_single(c1, tmpdir, whitelist, True),
           read_single(cs, tmpdir, whitelist, True)]
    rows = range(len(bands))
    return [[r[i] for r in new] for i in rows], [[r[i] for r in old] for i in rows], [c is None for c in c1]


def agreed(new, old, short=False):
    """
    The value the two recognisers agree on, or None. new, old: one normalised
    value per read, None where a read is not valid. A value stands when
      - at least NEED reads by the newer recogniser give it, none of them
        gives another, and the older one gives it too (twice for a value of
        one or two characters, where a chance match is likely); or
      - at least two reads by the newer and three by the older give it, and
        no other value does.
    The newer recogniser alone is not enough: it can give the same wrong
    value in every read (a clear $18,000,000 as $28,000,000).
    """
    cn = collections.Counter(x for x in new if x is not None)
    co = collections.Counter(x for x in old if x is not None)
    if len(cn) == 1:
        v = next(iter(cn))
        if cn[v] >= NEED and co.get(v, 0) >= (2 if short else 1):
            return v
    both = [v for v in cn if cn[v] >= 2 and co.get(v, 0) >= 3]
    return both[0] if len(both) == 1 else None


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
    t = (t or "").replace(" ", "").replace("HK", "").replace("$", "")
    t = re.sub(r"\.00$", "", t)
    return t if re.fullmatch(r"\d{1,3}(,\d{3}){1,3}", t) and len(t) >= 7 else None


def norm_floor(t):
    """'12 & 13' -> '12 & 13', '5/F' -> '5', 'G/F' -> 'G'; None when it is not a floor."""
    parts = [re.sub(r"/?F$", "", x) for x in re.split(r"[&,]", (t or "").replace(" ", "").upper())]
    if not parts or not all(re.fullmatch(r"\d{1,2}|G|LG|UG", x) and x != "0" for x in parts):
        return None
    return " & ".join(parts)


def norm_code(t):
    return re.sub(r"[^A-Za-z0-9/&,]", "", t or "").upper()


def norm_unit(t):
    t = norm_code(t)
    return t if re.fullmatch(r"[A-Z0-9]{1,3}", t) else None


def norm_text(t):
    t = norm_code(t)
    return t or None


LETTERS, DIGITS = "ABCDEFGHJKLMNPQRSTUVWXYZ", "0123456789"


def read_page(a, a2, tmpdir):
    """-> (rows written, rows rejected, table seen): rows are lists of 9 or 11 cells."""
    a0 = a
    a, words = upright(a, tmpdir)
    k = next((k for k in range(4) if np.rot90(a0, k).shape == a.shape and np.array_equal(np.rot90(a0, k), a)), 0)
    a2 = np.rot90(a2, k)
    unplaced = 0
    bands = [b for b in grid(a) if len(b[2]) - 1 in (9, 10, 11)]
    # 10 columns: a form drawn without the parking-space column, when the two columns before the price hold
    # floors and units. The missing column is added empty, as an edge of no width, so the row has the 11 of the form.
    ten = [b for b in bands if len(b[2]) - 1 == 10]
    if ten:
        data = [b for b in ten if R_PRICE.search(_cells_text(words, b)[6])]
        cut = lambda i: read_stack([_crop(a, (b[2][i], b[0], b[2][i + 1], b[1])) for b in data], tmpdir)
        fl, un = (cut(4), cut(5)) if data else ([], [])
        floorlike = sum(bool(re.fullmatch(r"[0-9]{1,2}(\s*[&,/]\s*[0-9]{1,2})*|G|LG|UG", t.strip())) for t in fl)
        unitlike = sum(bool(re.fullmatch(r"[A-Za-z0-9]{1,3}", t.strip())) for t in un)
        fits = bool(data) and floorlike >= 0.6 * len(data) and unitlike >= 0.6 * len(data)
        bands = [b for b in bands if len(b[2]) - 1 != 10] + ([(b[0], b[1], b[2][:7] + [b[2][6]] + b[2][7:]) for b in ten] if fits else [])
        bands.sort()
        if not fits:
            unplaced = len(data)  # rows with a price whose columns could not be told apart
    cand = []
    for n in (11, 9):
        bn = [b for b in bands if len(b[2]) - 1 == n]
        if not bn:
            continue
        # a row of transactions: a date or a price where the form has them (cells read alone; the page read misses many)
        price_i = 7 if n == 11 else 5
        cut = lambda i, wl: read_stack([_crop(a, (b[2][i], b[0], b[2][i + 1], b[1])) for b in bn], tmpdir, wl)
        d0, d1, pr = cut(0, DIGITS + "-/"), cut(1, DIGITS + "-/"), cut(price_i, DIGITS + ",.$HK")
        cand = [b for b, x, y, z in zip(bn, d0, d1, pr)
                if R_DATE.search(x.replace(" ", "")) or R_DATE.search(y.replace(" ", "")) or R_PRICE.search(z.replace(" ", ""))]
        if cand:
            break
    if not cand:
        return [], unplaced, bool(bands)
    n = len(cand[0][2]) - 1
    price_i = 7 if n == 11 else 5
    # what each column holds: (index, characters allowed, normaliser)
    cols = [(0, DIGITS + "-/", norm_date), (1, DIGITS + "-/", norm_date), (2, DIGITS + "-/", norm_date),
            (price_i, DIGITS + ",.$HK", norm_price)]
    if n == 11:
        # units of a page are letters or digits: reading with only those characters allowed stops B being read as 8
        first = [norm_code(t) for t in read_stack([_crop(a, (b[2][5], b[0], b[2][6], b[1])) for b in cand], tmpdir)]
        first = [t for t in first if t]
        alpha = sum(t.isalpha() for t in first)
        digit = sum(t.isdigit() for t in first)
        unit_wl = LETTERS if first and alpha >= 0.6 * len(first) else DIGITS if first and digit >= 0.6 * len(first) else None
        cols += [(3, None, norm_text), (4, DIGITS + "&,/GLUF", norm_floor), (5, unit_wl, norm_unit), (6, None, norm_text)]
    else:
        cols += [(3, None, norm_text), (4, None, norm_text)]
    rows, rejected = [[""] * n for _ in cand], unplaced
    ok = [True] * len(cand)
    for i, wl, norm in cols:
        reads, reads_old, empty = cell_reads(a, a2, cand, i, tmpdir, wl)
        for r in range(len(cand)):
            if empty[r]:
                continue  # nothing printed in the cell
            vals, vals_old = [norm(x) for x in reads[r]], [norm(x) for x in reads_old[r]]
            if norm is norm_date and all(v == "" for v in vals if v is not None) and sum(v is not None for v in vals) >= NEED:
                continue  # a dash: no date
            v = agreed(vals, vals_old, short=norm in (norm_floor, norm_unit, norm_text))
            if v is None:
                ok[r] = False
            elif i == price_i:
                rows[r][i] = "$" + v
            elif norm is norm_text:
                rows[r][i] = " ".join(reads[r][0].split())
            else:
                rows[r][i] = v
    out = []
    for r, row in enumerate(rows):
        good = ok[r] and row[price_i] and (row[0] or row[1])
        if good and row[0] and row[1]:
            f = lambda t: datetime.datetime.strptime(t, "%d-%m-%Y")
            good = f(row[1]) >= f(row[0])
        if good:
            out.append(row)  # (F), (G), (H) stay empty: free text that no second read can vouch for
        else:
            rejected += 1
    return out, rejected, True


def ocr_register(pdf_path, csv_path, pages, dpi=300, deadline=None):
    """
    Read the given pages (0-based) of a register by OCR and write the rows
    that pass the two-read check to csv_path (no file when there is none).

    Returns {"ocr_pages", "rows", "rejected", "skipped", "tables", "err", "sec"}.
    """
    t0 = time.time()
    log = {"ocr_pages": 0, "rows": 0, "rejected": 0, "skipped": 0, "tables": 0, "err": ""}
    if not legacy_available():
        log["err"] = "the second recogniser is not installed (HKRE_TESSDATA_LEGACY)"
        log["sec"] = 0.0
        return log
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
                pix2 = doc[pi].get_pixmap(dpi=2 * dpi, colorspace=fitz.csGRAY)
                a2 = np.frombuffer(pix2.samples, dtype=np.uint8).reshape(pix2.height, pix2.width)
                got, rej, table = read_page(a, a2, tmpdir)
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
